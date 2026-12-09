"""Conciliación bancaria: leer el estado de cuenta, reconocer los depósitos y registrarlos como pagos."""

from __future__ import annotations

from datetime import date

import pytest
from nicegui.testing import User
from sqlalchemy import func, select

from app.db.enums import ApartmentStatus
from app.db.models import Apartment, Building, Payment, Residential
from app.db.session import platform_session, tenant_session
from app.modules.bank import service as bank
from app.modules.bank.service import Movement, StatementError
from app.modules.billing.service import generate_month
from app.modules.ledger.service import account_states
from app.modules.property.service import FeeChange, set_monthly_fee
from app.modules.residents.service import LinkData, ResidentData, link_resident, save_resident
from tests.test_chatbot import TODAY
from tests.test_chatbot import w as w  # noqa: F401  (fixture)
from tests.test_interfaz import _setup

TEXT = """
                         Banco de prueba
 Estado de cuenta
 Balance anterior                                                         100,000.00
 19/11/2026  TRANSF RECIBIDA MARIA GOMEZ APTO A-101 REF 40841022    10,500.00        110,500.00
 20/11/2026  PAGO NOMINA CONSERJERIA                                45,000.00         65,500.00
 21/11/2026  DEP EFECTIVO PEDRO RUIZ                                  3,500.00         69,000.00
 22/11/2026  DEPOSITO EN SUCURSAL                                     1,234.00         70,234.00
"""


def test_leer_texto_del_estado_de_cuenta():
    mv = bank.parse_text(TEXT)
    assert [(m.day, m.amount_cents) for m in mv] == [
        (date(2026, 11, 19), 10_500_00), (date(2026, 11, 20), -45_000_00),
        (date(2026, 11, 21), 3_500_00), (date(2026, 11, 22), 1_234_00)]
    assert mv[0].reference == "40841022" and mv[0].description.startswith("TRANSF RECIBIDA MARIA GOMEZ")
    assert mv[1].balance_cents == 65_500_00
    # Sin balance anterior: con columnas débito / crédito vacías se usa la palabra clave
    alt = bank.parse_text(" 01/12/2026  DEP TRANSFERENCIA JUAN  500.00  9,500.00\n"
                          " 02/12/2026  CARGO COMISION        25.00  9,475.00\n")
    assert [m.amount_cents for m in alt] == [500_00, -25_00]


def test_leer_csv_y_errores():
    csv = "Fecha;Descripción;Referencia;Débito;Crédito\n19/11/2026;TRANSF MARIA GOMEZ;123456;;10,500.00\n" \
          "20/11/2026;NOMINA;;45,000.00;\n"
    mv = bank.parse_statement(csv.encode(), "banco.csv")
    assert [(m.amount_cents, m.reference) for m in mv] == [(10_500_00, "123456"), (-45_000_00, None)]
    with pytest.raises(StatementError, match="PDF o CSV"):
        bank.parse_statement(b"hola", "foto.jpg")
    with pytest.raises(StatementError, match="No pude leer el PDF"):
        bank.parse_statement(b"%PDF-1.4 roto", "estado.pdf")


async def _match(w, movements):
    async with tenant_session(w["res"]) as s:
        return await bank.match_deposits(s, w["res"], movements, TODAY)


async def test_reconocer_depositos(w):
    rec = await _match(w, bank.parse_text(TEXT))
    assert len(rec.matches) == 3 and rec.debits == 1
    maria, pedro, unknown = rec.matches
    assert (maria.apartment_id, maria.resident_id, maria.confidence) == (w["a1"], w["maria"], "high")
    # Pedro paga A-101 y A-102: no se adivina, se pide elegir
    assert pedro.apartment_id is None and pedro.resident_id == w["pedro"] and "varios apartamentos" in pedro.reason
    assert unknown.confidence == "none"

    by_apt = [Movement(TODAY, "PAGO MANTENIMIENTO APTO A102", 10_500_00)]
    m = (await _match(w, by_apt)).matches[0]
    assert (m.apartment_id, m.confidence, m.reason) == (w["a2"], "high", "Apartamento y monto de su deuda")

    similar = [Movement(TODAY, "TRANSF RECIBIDA MARIA A GOMEZ PERALTA", 3_500_00)]
    m = (await _match(w, similar)).matches[0]
    assert m.apartment_id == w["a1"] and m.confidence == "medium"  # «María Gómez» completo


async def test_registrar_y_no_duplicar(w):
    movements = bank.parse_text(TEXT)
    rec = await _match(w, movements)
    maria = rec.matches[0]
    async with tenant_session(w["res"]) as s:
        before = (await account_states(s, w["res"], TODAY))[w["a1"]].balance_cents
        r = await bank.apply_deposits(s, residential_id=w["res"], actor_id=w["admin"], filename="nov.pdf",
                                      items=[(maria.movement, w["a1"], w["maria"])], today=TODAY)
        after = (await account_states(s, w["res"], TODAY))[w["a1"]].balance_cents
        p = await s.scalar(select(Payment))
    assert r.created == 1 and before - after == 10_500_00
    assert p.reference == "40841022" and p.paid_at == date(2026, 11, 19) and "nov.pdf" in p.notes

    again = await _match(w, bank.parse_text(TEXT))
    assert again.matches[0].confidence == "done"
    async with tenant_session(w["res"]) as s:
        r = await bank.apply_deposits(s, residential_id=w["res"], actor_id=w["admin"], filename="nov.pdf",
                                      items=[(maria.movement, w["a1"], w["maria"])], today=TODAY)
        assert r.created == 0 and r.skipped == 1
        assert await s.scalar(select(func.count()).select_from(Payment)) == 1


async def test_estado_de_cuenta_de_prueba_se_lee_y_se_reconoce(w):
    async with platform_session() as s:
        res = await s.get(Residential, w["res"])
    async with tenant_session(w["res"]) as s:
        with pytest.raises(StatementError, match="al menos 4"):
            await bank.demo_statement_pdf(s, res, TODAY)
        b = await s.scalar(select(Building))
        names = ["Lucía Gómez Ramírez", "Héctor Pérez Núñez", "Ana Batista Gómez", "Daniela Jiménez Reyes",
                 "Yolanda Almonte Reyes", "Fernando Mejía Ramírez"]
        for i, name in enumerate(names):
            apt = Apartment(residential_id=w["res"], building_id=b.id, number=f"A-2{i:02d}",
                            status=ApartmentStatus.OCCUPIED)
            s.add(apt)
            await s.flush()
            r = await save_resident(s, residential_id=w["res"], actor_id=w["admin"],
                                    data=ResidentData(full_name=name, phone=f"80955502{i:02d}"))
            await link_resident(s, residential_id=w["res"], actor_id=w["admin"], apartment_id=apt.id,
                                resident_id=r.id, data=LinkData("owner", True, True, True, True), today=TODAY)
            await set_monthly_fee(s, residential_id=w["res"], actor_id=w["admin"], apartment_id=apt.id,
                                  change=FeeChange(200000 + 50000 * i, 10, date(2026, 10, 1)))
        for m in (date(2026, 10, 1), date(2026, 11, 1)):
            await generate_month(s, residential_id=w["res"], period=m, actor_user_id=w["admin"])
        pdf = await bank.demo_statement_pdf(s, res, TODAY)
    movements = bank.parse_statement(pdf, "estado.pdf")
    assert sum(1 for m in movements if m.amount_cents < 0) == 3
    rec = await _match(w, movements)
    sure = [m for m in rec.matches if m.confidence in ("high", "medium")]
    assert len(sure) >= 5
    for m in sure:  # cada sugerencia apunta al apartamento o a la persona que dice el banco
        cand = rec.apartments[m.apartment_id]
        text = bank._norm(m.movement.description)
        assert cand.number.replace("-", "") in text.replace("-", "") or \
            bank._norm(cand.holder).split()[0] in text
    assert any(m.reason == "Sin identificar" for m in rec.matches)  # el depósito de un desconocido


async def test_conciliar_desde_la_pantalla(user: User) -> None:
    from nicegui.elements.upload_files import SmallFileUpload
    from nicegui.events import UploadEventArguments

    from tests.test_interfaz_cuotas_whatsapp import _apartment_with_fee

    await _setup(user)
    res_id, apt_id, _ = await _apartment_with_fee()
    async with platform_session() as s:
        from app.db.models import User as DbUser

        admin = await s.scalar(select(DbUser))
    async with tenant_session(res_id) as s:
        await generate_month(s, residential_id=res_id, period=date.today().replace(day=1), actor_user_id=admin.id)

    await user.open("/cuotas")
    user.find(marker="bank-open").click()
    await user.should_see("Conciliación bancaria")
    csv = (f"Fecha,Descripción,Crédito\n{date.today():%d/%m/%Y},TRANSF RECIBIDA ROSA ALMONTE APTO A-101,"
           "3500.00\n").encode()
    upload = user.find(marker="bank-upload").elements.pop()
    for handler in upload._upload_handlers:
        await handler(UploadEventArguments(sender=upload, client=upload.client,
                                           file=SmallFileUpload("banco.csv", "text/csv", csv)))
    await user.should_see("1 seguro")
    await user.should_see("Apartamento y nombre del residente")
    user.find(marker="bank-apply").click()
    await user.should_see(marker="bank-result")
    await user.should_see("1 pago registrado por RD$ 3,500.00")
    async with tenant_session(res_id) as s:
        assert (await account_states(s, res_id, date.today()))[apt_id].balance_cents == 0
