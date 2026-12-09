"""Gastos y caja chica, tareas internas, informe mensual y lectura del gas."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from nicegui.testing import User
from sqlalchemy import func, select

from app.db.models import (
    CampaignRecipient,
    GasReading,
    Invoice,
    MonthlyReport,
    PaymentMethod,
    Residential,
    ResidentialProject,
)
from app.db.session import platform_session, tenant_session
from app.modules.cases import service as cases
from app.modules.chatbot.messages import Inbound
from app.modules.communications.service import Audience
from app.modules.expenses import service as exp
from app.modules.expenses.service import ExpenseData, ExpenseError, Receipt
from app.modules.gas import service as gas
from app.modules.gas.service import GasConfig, GasError
from app.modules.monthly_report import service as mr
from tests.test_chatbot import NOW, TODAY, say
from tests.test_chatbot import w as w  # noqa: F401  (fixture)
from tests.test_interfaz import _setup

OCT, NOV = date(2026, 10, 1), date(2026, 11, 1)
JPG = b"\xff\xd8\xff\xe0" + b"0" * 200


async def _res(w) -> Residential:
    async with platform_session() as s:
        return await s.get(Residential, w["res"])


async def _expense(w, **kw):
    res = await _res(w)
    data = {"spent_on": TODAY, "description": "Pintura", "category": "Materiales e insumos",
            "amount_cents": 1_000_00, "source": "bank"} | kw
    async with tenant_session(w["res"]) as s:
        e = await exp.create_expense(s, residential=res, actor_id=w["admin"], data=ExpenseData(**data), today=TODAY)
        return e.id


# ─── gastos y caja chica ────────────────────────────────────────────────


async def test_gastos_y_caja_chica(w):
    rid, admin = w["res"], w["admin"]
    with pytest.raises(ExpenseError, match="La caja chica solo tiene RD\\$ 0.00"):
        await _expense(w, source="petty_cash")
    async with tenant_session(rid) as s:
        await exp.replenish(s, residential_id=rid, actor_id=admin, amount_cents=5_000_00, day=NOV)
    cash = await _expense(w, description="Bombillos", amount_cents=1_200_00, source="petty_cash",
                          spent_on=TODAY - timedelta(days=3))
    await _expense(w, description="Nómina", category="Personal", amount_cents=30_000_00)
    with pytest.raises(ExpenseError, match="futura"):
        await _expense(w, spent_on=TODAY + timedelta(days=1))
    async with tenant_session(rid) as s:
        assert await exp.petty_cash_balance(s, rid) == 3_800_00
        t = await exp.month_totals(s, rid, NOV)
        assert t.total_cents == 31_200_00 and t.by_category[0] == ("Personal", 30_000_00)
        assert t.by_source == {"petty_cash": 1_200_00, "bank": 30_000_00}

        await exp.void_expense(s, residential_id=rid, actor_id=admin, expense_id=cash, reason="Duplicado",
                               today=TODAY)
        assert await exp.petty_cash_balance(s, rid) == 5_000_00  # el dinero vuelve a la caja
        assert (await exp.month_totals(s, rid, NOV)).total_cents == 30_000_00
        with pytest.raises(ExpenseError, match="ya está anulado"):
            await exp.void_expense(s, residential_id=rid, actor_id=admin, expense_id=cash, reason="x", today=TODAY)

        diff = await exp.count_cash(s, residential_id=rid, actor_id=admin, counted_cents=4_900_00, day=TODAY)
        assert diff == -100_00 and await exp.petty_cash_balance(s, rid) == 4_900_00
        hist = await exp.petty_cash_history(s, rid)
        assert hist[0].movement.description == "Arqueo: faltante" and hist[0].balance_after == 4_900_00


async def test_gasto_con_comprobante_ligado_a_tarea_interna_y_proyecto(w):
    res = await _res(w)
    async with tenant_session(w["res"]) as s:
        task = await cases.open_case(s, residential=res, category=cases.INTERNAL_TYPE[0], channel="internal",
                                     description="Comprar bombillos LED", actor_user_id=w["admin"])
        p = ResidentialProject(residential_id=w["res"], name="Pintura", budget_cents=50_000_00)
        s.add(p)
        await s.flush()
        e = await exp.create_expense(s, residential=res, actor_id=w["admin"], today=TODAY,
                                     receipt=Receipt("factura.jpg", JPG), data=ExpenseData(
                                         TODAY, "Pintura y bombillos", "Materiales e insumos", 7_500_00,
                                         ticket_id=task.id, project_id=p.id))
        assert await exp.linked_total(s, w["res"], ticket_id=task.id) == 7_500_00
        assert await exp.linked_total(s, w["res"], project_id=p.id) == 7_500_00
        assert (await exp.receipt_of(s, w["res"], e.receipt_document_id)).file_name == "factura.jpg"
        internal = await cases.list_cases(s, res, cases.CaseFilters(origin="internal"), NOW)
        others = await cases.list_cases(s, res, cases.CaseFilters(origin="residents"), NOW)
    assert [r.case.id for r in internal] == [task.id] and task.id not in [r.case.id for r in others]
    assert task.category_name == "Tarea interna" and task.resident_id is None


async def test_configurar_categorias(w):
    res = await _res(w)
    async with tenant_session(w["res"]) as s:
        await exp.save_expense_config(s, residential=res, actor_id=w["admin"],
                                      categories=["Limpieza", " limpieza ", "", "Ascensores"], fund_cents=10_000_00)
        with pytest.raises(ExpenseError, match="al menos una"):
            await exp.save_expense_config(s, residential=res, actor_id=w["admin"], categories=[""], fund_cents=0)
    cfg = exp.expense_config(await _res(w))
    assert cfg.categories == ["Limpieza", "Ascensores"] and cfg.petty_cash_fund_cents == 10_000_00


# ─── informe mensual ────────────────────────────────────────────────────


async def test_informe_mensual(w):
    rid = w["res"]
    async with tenant_session(rid) as s:
        method = await s.scalar(select(PaymentMethod).limit(1))
        from app.modules.payments.service import PaymentRequest, record_payment

        # Paga octubre y noviembre: lo cobrado incluye la cuota atrasada
        await record_payment(s, PaymentRequest(rid, w["a1"], 7_000_00, NOV + timedelta(days=5), method.id, "p1"),
                             actor_user_id=w["admin"], today=TODAY)
        s.add(ResidentialProject(residential_id=rid, name="Parque infantil", status="in_progress", progress=35))
    await _expense(w, description="Nómina", category="Personal", amount_cents=4_000_00)
    await _expense(w, description="Jardín", category="Jardinería", amount_cents=1_000_00)
    res = await _res(w)
    async with tenant_session(rid) as s:
        d = await mr.build(s, res, NOV)
    assert d.collected_cents == 7_000_00 and d.billed_cents == 7_000_00 and d.collection_rate == 50
    assert d.expenses.total_cents == 5_000_00 and d.expenses.by_category[0] == ("Personal", 4_000_00)
    assert [p.name for p in d.projects] == ["Parque infantil"]
    text = mr.whatsapp_text(d)
    assert "*noviembre 2026*" in text and "*Cobrado:* RD$ 7,000.00 (50 % de las cuotas del mes)" in text
    assert "• Personal: RD$ 4,000.00" in text and "• Parque infantil: 35 %" in text
    assert "debe" not in text.lower()  # solo totales, nunca quién debe
    assert mr.to_pdf(d)[:5] == b"%PDF-"

    async with tenant_session(rid) as s:
        assert await mr.is_due(s, res, date(2026, 12, 9)) is None  # antes del día 10
        assert await mr.is_due(s, res, date(2026, 12, 10)) == NOV
        from app.db.models import Resident

        for r in (await s.scalars(select(Resident))).all():
            r.marketing_opt_in = True
        camp = await mr.prepare_send(s, residential=res, actor_id=w["admin"], period=NOV, body=text,
                                     audience=Audience("all"), today=TODAY)
        assert camp.purpose == "general" and camp.total_recipients == 3
        assert await s.scalar(select(MonthlyReport.campaign_id)) == camp.id
        assert await mr.is_due(s, res, date(2026, 12, 10)) is None  # ya preparado


# ─── gas ────────────────────────────────────────────────────────────────


async def _gas_on(w, readers=("Ramón Almonte, 8095550150",)):
    res = await _res(w)
    async with tenant_session(w["res"]) as s:
        await gas.save_gas_config(s, residential=res, actor_id=w["admin"], cfg=GasConfig(
            True, "galones", 14280, 10, list(readers)))
    return await _res(w)


async def _read(w, period, apt, value=None, photo=False, previous=None):
    res = await _res(w)
    async with tenant_session(w["res"]) as s:
        return await gas.record_reading(
            s, res=res, period=period, apartment_id=apt, reading=Decimal(value) if value is not None else None,
            previous=Decimal(previous) if previous is not None else None,
            photo=gas.Photo("contador.jpg", JPG) if photo else None, actor_id=w["admin"])


def test_leer_cantidades():
    assert gas.parse_quantity("1,254.3") == Decimal("1254.3")
    assert gas.parse_quantity("1254,3") == Decimal("1254.3")
    assert gas.parse_quantity("1.254,30") == Decimal("1254.30")
    assert gas.parse_quantity("") is None
    with pytest.raises(GasError):
        gas.parse_quantity("doce")
    assert gas.fmt_qty(Decimal("1254.3")) == "1,254.30"


async def test_lecturas_alertas_cobro_y_aviso(w):
    rid, a1, a2 = w["res"], w["a1"], w["a2"]
    res = await _gas_on(w)
    # Octubre: primera lectura con la anterior escrita a mano; noviembre: consumo normal en A-101
    await _read(w, OCT, a1, "1000", photo=True, previous="990")
    await _read(w, OCT, a2, "500", photo=True, previous="490")
    first = await _read(w, NOV, a1, "1012.5", photo=True)
    assert first.previous_reading == Decimal("1000")
    await _read(w, NOV, a2, "480", photo=True)  # menor que la anterior
    async with tenant_session(rid) as s:
        rnd = await gas.get_round(s, rid, NOV)
        view = await gas.round_view(s, res, rnd)
    by = {r.number: r for r in view.rows}
    assert by["A-101"].state == "ready" and by["A-101"].consumption == Decimal("12.5")
    assert by["A-101"].amount_cents == 1785_00  # 12.5 × 142.80
    assert by["A-102"].state == "alert" and "menor que la anterior" in by["A-102"].alerts[0]

    # Consumo muy alto respecto a lo normal del apartamento
    await _read(w, NOV, a2, "560", photo=True)  # 60 galones cuando lo normal son 10
    async with tenant_session(rid) as s:
        view = await gas.round_view(s, res, rnd)
    assert "Consumo muy alto" in {r.number: r for r in view.rows}["A-102"].alerts[0]

    async with tenant_session(rid) as s:
        result = await gas.bill_round(s, res=res, actor_id=w["admin"], round_id=rnd.id, today=TODAY)
        again = await gas.bill_round(s, res=res, actor_id=w["admin"], round_id=rnd.id, today=TODAY)
        inv = await s.scalar(select(Invoice).where(Invoice.concept.like("Gas%")))
    assert result.billed == 1 and result.total_cents == 1785_00 and result.skipped[0].startswith("A-102")
    assert again.billed == 0  # no se cobra dos veces
    assert inv.concept == "Gas noviembre 2026: 12.50 galones" and inv.due_date == TODAY + timedelta(days=10)
    with pytest.raises(GasError, match="ya se cobró"):
        await _read(w, NOV, a1, "1013")

    async with tenant_session(rid) as s:
        camp = await gas.send_notice(s, res=res, actor_id=w["admin"], round_id=rnd.id, body=gas.NOTICE_TEXT,
                                     today=TODAY)
        recs = (await s.scalars(select(CampaignRecipient).where(CampaignRecipient.campaign_id == camp.id))).all()
    assert camp.purpose == "billing" and len(recs) == 2  # María y Pedro (A-101); Pablo no ve las finanzas
    body = recs[0].body
    assert "Lectura anterior: 1,000.00 galones" in body and "Lectura actual: 1,012.50 galones" in body
    assert "Consumo: 12.50 galones" in body and "Monto: RD$ 1,785.00" in body

    # El residente lo consulta en el chatbot
    reply = await say(w, "18095550101", Inbound("button", button_id="gas"))
    assert "*Gas de A-101, noviembre 2026*" in reply.body and "Monto: RD$ 1,785.00" in reply.body
    menu = await say(w, "18095550101", Inbound("text", text="Hola"))
    assert ["gas", "Mi lectura de gas"] in menu.payload["buttons"]


async def test_lector_por_whatsapp(w):
    await _gas_on(w)
    await _read(w, OCT, w["a1"], "1000", previous="990")
    reader = "18095550150"
    hello = await say(w, reader, Inbound("text", text="hola"))
    assert hello.body.startswith("Hola, Ramón. Este número está registrado para tomar las lecturas")
    reply = await say(w, reader, Inbound("media", text="Apto A-101 lectura 1,020.5",
                                         media=[cases.Photo("foto.jpg", JPG)]))
    assert reply.body.startswith("Listo: A-101, lectura 1,020.50 galones. Consumo 20.50 (anterior 1,000.00).")
    assert "Faltan 1 apartamento." in reply.body

    # Foto sin texto: pregunta el apartamento y luego la lectura
    reply = await say(w, reader, Inbound("media", media=[cases.Photo("foto.jpg", JPG)]))
    assert reply.body.startswith("¿De qué apartamento es esta foto?")
    reply = await say(w, reader, Inbound("text", text="A-102"))
    assert reply.body == "Guardé la foto de A-102. ¿Qué número marca el contador?"
    reply = await say(w, reader, Inbound("text", text="734,2"))
    assert reply.body.startswith("Listo: A-102, lectura 734.20 galones. Es la primera lectura")
    assert "Ya están todas las lecturas del mes." in reply.body

    async with tenant_session(w["res"]) as s:
        rows = (await s.scalars(select(GasReading).join(gas.GasRound).where(gas.GasRound.period == NOV))).all()
    assert {r.source for r in rows} == {"whatsapp"} and all(r.photo_document_id for r in rows)
    assert all(r.reported_by == "Ramón Almonte" for r in rows)  # cada lectura con el nombre del empleado

    reply = await say(w, reader, Inbound("text", text="faltan"))
    assert reply.body == "Ya están todas las lecturas de noviembre 2026."
    # Un residente que escribe «gas» no entra en el modo del lector
    reply = await say(w, "18095550101", Inbound("text", text="gas"))
    assert reply.body.startswith("*Gas de A-101, noviembre 2026*")


async def test_gas_desactivado_no_cambia_el_bot(w):
    reply = await say(w, "18095550150", Inbound("text", text="A-101 1000"))
    assert reply.body.startswith("Hola. Este es el WhatsApp de Las Palmas. No encuentro tu número")
    menu = await say(w, "18095550101", Inbound("text", text="Hola"))
    assert ["gas", "Mi lectura de gas"] not in menu.payload["buttons"]


# ─── interfaz ───────────────────────────────────────────────────────────


async def test_interfaz_gastos_gas_e_informe(user: User) -> None:
    from tests.test_interfaz_cuotas_whatsapp import _apartment_with_fee

    await _setup(user)
    res_id, apt_id, _ = await _apartment_with_fee()

    await user.open("/gastos")
    await user.should_see("No hay gastos con estos filtros.")
    user.find(marker="new-expense").click()
    await user.should_see(marker="ex-description")
    user.find(marker="ex-description").type("Pintura para el lobby")
    user.find(marker="ex-amount").type("4,500")
    user.find(marker="ex-category").click()
    user.find("Materiales e insumos").click()
    user.find(marker="ex-save").click()
    await user.should_see("Gasto registrado.")
    await user.should_see("Pintura para el lobby")
    await user.should_see("RD$ 4,500.00")

    # Toma de una lectura desde el celular y su cobro
    async with platform_session() as s:
        res = await s.get(Residential, res_id)
        from app.db.models import User as DbUser

        admin = await s.scalar(select(DbUser))
    async with tenant_session(res_id) as s:
        await gas.save_gas_config(s, residential=res, actor_id=admin.id,
                                  cfg=GasConfig(True, "galones", 14280, 10, []))
        await gas.record_reading(s, res=res, period=date.today() - timedelta(days=40), apartment_id=apt_id,
                                 reading=Decimal("100"), previous=Decimal("90"))
    await user.open("/gas/tomar")
    await user.should_see("Faltan 1 de 1")
    user.find(marker="take-reading").type("110.5")
    user.find(marker="take-save").click()
    await user.should_see("Guardado A-101: 110.50 · consumo 10.50")
    await user.should_see("Faltan 0 de 1")

    await user.open("/gas")
    await user.should_see("1 de 1")
    user.find(marker="gas-bill").click()
    await user.should_see(marker="bill-summary")
    user.find(marker="bill-go").click()
    await user.should_see("1 cargos de gas creados por RD$ 1,499.40.")
    async with tenant_session(res_id) as s:
        assert await s.scalar(select(func.count()).select_from(Invoice).where(Invoice.concept.like("Gas%"))) == 1

    await user.open("/informe-mensual")
    await user.should_see(marker="mr-preview")
    await user.should_see("Solo lleva totales del residencial: nunca dice quién debe.")



def test_empleados_del_gas_con_nombre():
    r = gas.parse_reader("Ramón Pérez, +1 809 555 0150")
    assert (r.name, r.phone) == ("Ramón Pérez", "18095550150")
    assert gas.parse_reader("Carla Núñez - 809-555-0151").phone == "18095550151"  # el 1 de RD delante
    assert gas.parse_reader("Juan +44 7700 900123").phone == "447700900123"
    with pytest.raises(GasError, match="Escribe el nombre"):
        gas.parse_reader("+1 809 555 0150")
    with pytest.raises(GasError, match="falta el teléfono"):
        gas.parse_reader("Ramón")
    # Configuraciones antiguas guardaban solo el teléfono: se siguen leyendo
    old = Residential(name="x", settings={"gas": {"enabled": True, "readers": ["18095550150"]}})
    assert gas.gas_config(old).readers[0].phone == "18095550150" and gas.is_reader(old, "18095550150")


async def _wa(w, channel_id, wa_id, inbound):
    from app.db.enums import MessageDirection
    from app.db.models import WhatsAppMessage
    from app.modules.chatbot import service as bot

    await bot.receive(residential_id=w["res"], channel_id=channel_id, wa_id=wa_id, profile_name=None,
                      inbound=inbound, provider_message_id=None, now=NOW)
    async with tenant_session(w["res"]) as s:
        msgs = (await s.scalars(select(WhatsAppMessage).where(WhatsAppMessage.direction == MessageDirection.OUTBOUND)
                                .order_by(WhatsAppMessage.created_at))).all()
    return msgs[-1]


async def test_numero_del_personal(w):
    from app.db.models import MessagingChannel
    from app.modules.chatbot import service as bot

    await _gas_on(w)
    await _read(w, OCT, w["a1"], "1000", previous="990")
    async with tenant_session(w["res"]) as s:
        res = await s.get(Residential, w["res"])
        await bot.save_channel(s, residential=res, actor_id=w["admin"], data=bot.ChannelSettings(
            "+1 849-468-6632", "111", "999", "token-residentes"))
        with pytest.raises(bot.ChannelError, match="distinto"):
            await bot.save_channel(s, residential=res, actor_id=w["admin"], purpose="staff",
                                   data=bot.ChannelSettings("+1 849-000-0000", "111", "999"))
        # Sin token: usa el del número de los residentes (misma cuenta de Meta)
        data, _ = await bot.channel_settings(s, res, purpose="staff")
        assert data.business_account_id == "999"
        await bot.save_channel(s, residential=res, actor_id=w["admin"], purpose="staff",
                               data=bot.ChannelSettings("+1 849-000-0000", "222", "999"))
    async with tenant_session(w["res"]) as s:
        chans = {c.purpose: c for c in (await s.scalars(select(MessagingChannel).where(
            MessagingChannel.provider == bot.MessagingProvider.WHATSAPP_CLOUD))).all()}
        assert bot.crypto.decrypt(chans["staff"].access_token_enc) == "token-residentes"
        assert (await bot.cloud_channel(s, w["res"])).phone_number_id == "111"  # los avisos salen por el de residentes
    assert await bot.resolve_channel("222") == (w["res"], chans["staff"].id)

    staff, main = chans["staff"].id, chans["residents"].id
    reply = await _wa(w, staff, "18095550150", Inbound("media", text="A-101 1020.5",
                                                         media=[cases.Photo("foto.jpg", JPG)]))
    assert reply.body.startswith("Listo: A-101, lectura 1,020.50 galones.")
    async with tenant_session(w["res"]) as s:
        r = await s.scalar(select(GasReading).join(gas.GasRound).where(gas.GasRound.period == NOV))
    assert r.reported_by == "Ramón Almonte" and r.source == "whatsapp"

    # Un residente que escribe al número del personal
    reply = await _wa(w, staff, "18095550101", Inbound("text", text="Hola"))
    assert "solo para el personal" in reply.body and "+1 849-468-6632" in reply.body
    # El empleado que escribe al número de los residentes: se le indica el del personal
    reply = await _wa(w, main, "18095550150", Inbound("text", text="A-102 700"))
    assert "se envían al número del personal: +1 849-000-0000" in reply.body
    # Los residentes siguen igual en su número
    reply = await _wa(w, main, "18095550101", Inbound("text", text="Hola"))
    assert reply.body.startswith("Hola, María.")
