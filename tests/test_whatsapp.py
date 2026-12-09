"""Envío asistido por WhatsApp Web: destinatarios, consentimientos, privacidad y registro."""

from __future__ import annotations

from datetime import date
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from app.auth.permissions import ensure_rbac
from app.auth.service import create_first_admin
from app.db.enums import ApartmentStatus, CampaignStatus, RecipientStatus
from app.db.models import Apartment, Building, Campaign, Residential
from app.db.session import platform_session, tenant_session
from app.modules.billing.service import generate_month
from app.modules.communications.service import (
    Audience,
    CommunicationError,
    cancel_send,
    create_send,
    list_templates,
    mark_opened,
    mark_result,
    messages_for_resident,
    preview_audience,
    save_group,
    save_post,
    save_template,
    send_queue,
)
from app.modules.property.service import FeeChange, set_monthly_fee
from app.modules.residents.service import LinkData, ResidentData, link_resident, save_resident

TODAY = date(2026, 11, 20)


@pytest.fixture
async def w():
    async with platform_session() as s:
        await ensure_rbac(s)
        admin = await create_first_admin(s, name="Ana", email="ana@test.local",
                                         password="contrasena-segura", residential_name="Las Palmas")
        res = await s.scalar(select(Residential))
        res.payment_instructions = "Transferencia a la cuenta 123."
    rid, aid = res.id, admin.id
    async with tenant_session(rid) as s:
        b = Building(residential_id=rid, code="A", name="Torre A")
        s.add(b)
        await s.flush()
        a1 = Apartment(residential_id=rid, building_id=b.id, number="A-101", status=ApartmentStatus.OCCUPIED)
        a2 = Apartment(residential_id=rid, building_id=b.id, number="A-102", status=ApartmentStatus.OCCUPIED)
        s.add_all([a1, a2])
        await s.flush()

        async def person(name, phone, apt, **kw):
            link = kw.pop("link", LinkData("owner", True, True, True, True))
            r = await save_resident(s, residential_id=rid, actor_id=aid,
                                    data=ResidentData(full_name=name, phone=phone, whatsapp_opt_in=True, **kw))
            await link_resident(s, residential_id=rid, actor_id=aid, apartment_id=apt.id, resident_id=r.id,
                                data=link, today=TODAY)
            return r.id

        ids = {
            "ana": await person("Ana Pérez", "8095550101", a1),  # dueña de A-101, debe
            "luis": await person("Luis Díaz", "8095550102", a2, marketing_opt_in=True),  # al día
            "hijo": await person("Pablo Pérez", "8095550103", a1,
                                 link=LinkData("authorized_family", receives_communications=True)),  # sin finanzas
        }
        sin = await save_resident(s, residential_id=rid, actor_id=aid,
                                  data=ResidentData(full_name="Sin Permiso", phone="8095550104"))
        await link_resident(s, residential_id=rid, actor_id=aid, apartment_id=a2.id, resident_id=sin.id,
                            data=LinkData("tenant"), today=TODAY)
        for apt in (a1, a2):
            await set_monthly_fee(s, residential_id=rid, actor_id=aid, apartment_id=apt.id,
                                  change=FeeChange(350000, 10, date(2026, 10, 1)))
        for m in (date(2026, 10, 1), date(2026, 11, 1)):
            await generate_month(s, residential_id=rid, period=m, actor_user_id=aid)
        from app.db.models import PaymentMethod
        from app.modules.payments.service import PaymentRequest, record_payment
        pm = await s.scalar(select(PaymentMethod.id))
        await record_payment(s, PaymentRequest(rid, a2.id, 700000, TODAY, pm, "luis"), actor_user_id=aid, today=TODAY)
    return {"res": rid, "admin": aid, "a1": a1.id, "a2": a2.id, "b": b.id, **ids}


VENCIDO = "Hola, {nombre}. {apartamento} debe {vencido} ({cuotas_vencidas} cuotas). {como_pagar}"


async def _preview(w, audience, body=VENCIDO, purpose="billing"):
    async with tenant_session(w["res"]) as s:
        return await preview_audience(s, w["res"], audience, body, purpose, TODAY)


async def test_plantillas_por_defecto_y_variables_validas():
    async with platform_session() as s:
        await ensure_rbac(s)
        admin = await create_first_admin(s, name="A", email="a@t.local", password="contrasena-segura",
                                         residential_name="R")
        res = await s.scalar(select(Residential))
    async with tenant_session(res.id) as s:
        names = [t.name for t in await list_templates(s, res.id)]
        assert "Aviso de cuotas vencidas" in names and "Aviso general" in names
        with pytest.raises(CommunicationError, match=r"\{deuda\}"):
            await save_template(s, residential_id=res.id, actor_id=admin.id, name="Mala",
                                body="Debes {deuda}", purpose="billing")


async def test_morosos_reciben_su_mensaje_con_datos_reales(w):
    p = await _preview(w, Audience("overdue"))
    assert [r.name for r in p.recipients] == ["Ana Pérez"]
    assert p.recipients[0].body == ("Hola, Ana. A-101 debe RD$ 7,000.00 (2 cuotas). Transferencia a la cuenta 123.")
    # El familiar sin permiso financiero queda fuera con su motivo
    assert [(e.name, e.reason) for e in p.excluded] == [("Pablo Pérez", "Sin permiso para ver las finanzas de A-101")]


async def test_consentimiento_y_avisos_generales(w):
    p = await _preview(w, Audience("all"), "Aviso para {residencial}", "general")
    assert [r.name for r in p.recipients] == ["Luis Díaz"]  # el único con consentimiento de avisos generales
    reasons = {e.name: e.reason for e in p.excluded}
    assert reasons["Ana Pérez"] == "No autoriza avisos generales"
    assert reasons["Sin Permiso"] == "No autoriza mensajes de WhatsApp"


async def test_datos_financieros_solo_para_quien_puede_verlos(w):
    p = await _preview(w, Audience("apartment", apartment_id=w["a1"].hex), "Saldo: {saldo}")
    assert [r.name for r in p.recipients] == ["Ana Pérez"]
    p2 = await _preview(w, Audience("apartment", apartment_id=w["a1"].hex), "Mañana cortan el agua, {nombre}.")
    assert sorted(r.name for r in p2.recipients) == ["Ana Pérez", "Pablo Pérez"]


async def test_proximo_vencimiento(w):
    p = await _preview(w, Audience("resident", resident_id=w["luis"].hex),
                       "Próxima: {proximo_vencimiento} por {importe_proximo}")
    assert p.recipients[0].body == "Próxima: sin cuotas pendientes por RD$ 0.00"


async def test_envio_asistido_completo(w):
    async with tenant_session(w["res"]) as s:
        c = await create_send(s, residential_id=w["res"], actor_id=w["admin"], name="Morosos noviembre",
                              audience=Audience("overdue"), body=VENCIDO, purpose="billing", today=TODAY)
        cid = c.id
        assert (c.total_recipients, c.skipped_count, c.status) == (1, 1, CampaignStatus.SENDING)
        _, items = await send_queue(s, w["res"], cid)
        url = await mark_opened(s, residential_id=w["res"], recipient_id=items[0].id)
    q = parse_qs(urlparse(url).query)
    assert url.startswith("https://web.whatsapp.com/send?") and q["phone"] == ["18095550101"]
    assert q["text"][0].startswith("Hola, Ana. A-101 debe RD$ 7,000.00")
    async with tenant_session(w["res"]) as s:
        await mark_result(s, residential_id=w["res"], actor_id=w["admin"], recipient_id=items[0].id, sent=True)
        c = await s.get(Campaign, cid)
        assert (c.status, c.sent_count) == (CampaignStatus.COMPLETED, 1)
        msgs = await messages_for_resident(s, w["res"], w["ana"])
    assert len(msgs) == 1 and msgs[0].campaign == "Morosos noviembre" and msgs[0].sent_by == "Ana"


async def test_un_residente_no_se_duplica_y_cancelar(w):
    async with tenant_session(w["res"]) as s:
        c = await create_send(s, residential_id=w["res"], actor_id=w["admin"], name="",
                              audience=Audience("owners"), body="Hola {nombre}", purpose="billing", today=TODAY)
        _, items = await send_queue(s, w["res"], c.id)
        assert sorted(i.name for i in items) == ["Ana Pérez", "Luis Díaz"]
        await cancel_send(s, residential_id=w["res"], actor_id=w["admin"], campaign_id=c.id)
        _, items = await send_queue(s, w["res"], c.id)
        assert {i.status for i in items} == {RecipientStatus.SKIPPED}
        assert (await s.get(Campaign, c.id)).status == CampaignStatus.CANCELLED


async def test_sin_destinatarios_no_se_crea_envio(w):
    with pytest.raises(CommunicationError, match="Nadie recibiría"):
        async with tenant_session(w["res"]) as s:
            # Aviso general a A-101: Ana y Pablo no autorizan avisos generales
            await create_send(s, residential_id=w["res"], actor_id=w["admin"], name="x",
                              audience=Audience("apartment", apartment_id=w["a1"].hex), body="Aviso",
                              purpose="general", today=TODAY)


async def test_grupos_sin_datos_personales(w):
    async with tenant_session(w["res"]) as s:
        with pytest.raises(CommunicationError, match="chat.whatsapp.com"):
            await save_group(s, residential_id=w["res"], actor_id=w["admin"], name="Vecinos",
                             description=None, invite_link="https://example.com", audience_note=None)
        g = await save_group(s, residential_id=w["res"], actor_id=w["admin"], name="Vecinos", description=None,
                             invite_link="https://chat.whatsapp.com/AbC123", audience_note="Todos")
        post = await save_post(s, residential_id=w["res"], actor_id=w["admin"], group_id=g.id,
                               body="Aviso de {residencial}: corte de agua el sábado.")
        assert post.body == "Aviso de Las Palmas: corte de agua el sábado."
        with pytest.raises(CommunicationError, match="datos personales"):
            await save_post(s, residential_id=w["res"], actor_id=w["admin"], group_id=g.id,
                            body="{nombre} debe {saldo}")
