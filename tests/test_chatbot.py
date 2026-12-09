"""Chatbot de WhatsApp: menú, reporte de averías con plazo, pagos, saldo, casos y API de Meta."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from app.auth.permissions import ensure_rbac
from app.auth.service import create_first_admin
from app.db.enums import ApartmentStatus, MessageDirection, TicketPriority, TicketStatus
from app.db.models import (
    Apartment,
    Building,
    Residential,
    SupportTicket,
    TicketEvent,
    WhatsAppMessage,
)
from app.db.session import platform_session, tenant_session
from app.modules.billing.service import generate_month
from app.modules.cases import service as cases
from app.modules.chatbot import cloud, flow
from app.modules.chatbot import service as bot
from app.modules.chatbot.messages import Inbound, MediaRef
from app.modules.property.service import FeeChange, set_monthly_fee
from app.modules.residents.service import LinkData, ResidentData, link_resident, save_resident

TODAY = date(2026, 11, 20)
NOW = datetime(2026, 11, 20, 14, 0, tzinfo=UTC)  # 10:00 a. m. en Santo Domingo
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


@pytest.fixture
async def w():
    async with platform_session() as s:
        await ensure_rbac(s)
        admin = await create_first_admin(s, name="Ana", email="ana@test.local",
                                         password="contrasena-segura", residential_name="Las Palmas")
        res = await s.scalar(select(Residential))
        res.payment_instructions = "Transferencia a la cuenta 123."
        res.contact_info = "Administración: 809-555-0100"
    rid, aid = res.id, admin.id
    async with tenant_session(rid) as s:
        b = Building(residential_id=rid, code="A", name="Torre A")
        s.add(b)
        await s.flush()
        a1 = Apartment(residential_id=rid, building_id=b.id, number="A-101", status=ApartmentStatus.OCCUPIED)
        a2 = Apartment(residential_id=rid, building_id=b.id, number="A-102", status=ApartmentStatus.OCCUPIED)
        s.add_all([a1, a2])
        await s.flush()

        async def person(name, phone, apts, link):
            r = await save_resident(s, residential_id=rid, actor_id=aid,
                                    data=ResidentData(full_name=name, phone=phone, whatsapp_opt_in=True))
            for apt in apts:
                await link_resident(s, residential_id=rid, actor_id=aid, apartment_id=apt.id, resident_id=r.id,
                                    data=link, today=TODAY)
            return r.id

        ids = {
            "maria": await person("María Gómez", "8095550101", [a1], LinkData("owner", True, True, True, True)),
            "pedro": await person("Pedro Ruiz", "8095550102", [a1, a2], LinkData("owner", True, True, True, True)),
            "hijo": await person("Pablo Gómez", "8095550103", [a1], LinkData("authorized_family")),
        }
        for apt in (a1, a2):
            await set_monthly_fee(s, residential_id=rid, actor_id=aid, apartment_id=apt.id,
                                  change=FeeChange(350000, 10, date(2026, 10, 1)))
        for m in (date(2026, 10, 1), date(2026, 11, 1), date(2026, 12, 1)):
            await generate_month(s, residential_id=rid, period=m, actor_user_id=aid)
        ch = await bot.simulator_channel(s, rid)
    return {"res": rid, "admin": aid, "a1": a1.id, "a2": a2.id, "ch": ch.id, **ids}


async def say(w, wa_id, inbound, msg_id=None, now=NOW):
    await bot.receive(residential_id=w["res"], channel_id=w["ch"], wa_id=wa_id, profile_name=None, inbound=inbound,
                      provider_message_id=msg_id, now=now)
    async with tenant_session(w["res"]) as s:
        msgs = (await s.scalars(select(WhatsAppMessage).where(WhatsAppMessage.direction == MessageDirection.OUTBOUND)
                                .order_by(WhatsAppMessage.created_at))).all()
    return msgs[-1] if msgs else None


async def test_menu_de_opciones_y_numero_desconocido(w):
    reply = await say(w, "18095550101", Inbound("text", text="Hola"))
    assert reply.body.startswith("Hola, María. Soy el asistente de Las Palmas")
    assert reply.payload["buttons"] == [["averia", "Reportar una avería"], ["pago", "Hacer un pago"],
                                        ["saldo", "Consultar mi saldo"], ["proyectos", "Obras y proyectos"]]
    assert all(len(t) <= 24 for _, t in reply.payload["buttons"])  # límite de WhatsApp en listas
    unknown = await say(w, "18095559999", Inbound("text", text="hola"))
    assert "No encuentro tu número" in unknown.body and "809-555-0100" in unknown.body


async def test_reportar_averia_abre_caso_con_numero_y_plazo(w):
    form = await say(w, "18095550101", Inbound("button", button_id="averia"))
    data = form.payload["flow"]["data"]
    assert form.payload["flow"]["screen"] == flow.SCREEN and data["varios_apartamentos"] is False
    assert {"id": "agua", "title": "Fuga de agua o inundación"} in data["tipos"]

    reply = await say(w, "18095550101", Inbound("flow", flow_data={
        "tipo": "agua", "lugar": "Baño principal", "descripcion": "Sale agua por debajo del lavamanos"},
        media=[cases.Photo("fuga.png", PNG)]), msg_id="wamid.flow1")
    assert "Número de caso: C-0001" in reply.body
    assert "severidad urgente" in reply.body and "Apartamento: A-101" in reply.body
    assert "hoy a las 2:00 p. m." in reply.body and "4 horas" in reply.body  # 10:00 + 4 h, hora de RD

    async with tenant_session(w["res"]) as s:
        case = await s.scalar(select(SupportTicket))
        assert case.number == 1 and case.priority == TicketPriority.URGENT and case.status == TicketStatus.OPEN
        assert case.apartment_id == w["a1"] and case.resident_id == w["maria"] and case.channel == "simulator"
        assert cases._aware(case.response_due_at) == NOW + timedelta(hours=4)
        assert len(case.photo_document_ids) == 1 and case.location == "Baño principal"

    # El mismo aviso de Meta repetido no abre otro caso.
    await say(w, "18095550101", Inbound("flow", flow_data={"tipo": "agua", "descripcion": "x"}), msg_id="wamid.flow1")
    async with tenant_session(w["res"]) as s:
        assert len((await s.scalars(select(SupportTicket))).all()) == 1


async def test_severidad_sale_del_tipo_y_los_plazos_se_configuran(w):
    async with tenant_session(w["res"]) as s:
        res = await s.get(Residential, w["res"])
        cfg = cases.case_config(res)
        cfg.sla_hours["low"] = 48
        await cases.save_case_config(s, residential_id=w["res"], actor_id=w["admin"], types=cfg.types,
                                     sla_hours=cfg.sla_hours)
    reply = await say(w, "18095550101", Inbound("flow", flow_data={"tipo": "ruido", "descripcion": "Música alta"}))
    assert "severidad baja" in reply.body and "2 días" in reply.body
    assert "el 22/11 a las 10:00 a. m." in reply.body


async def test_varios_apartamentos_elige_en_el_formulario(w):
    form = await say(w, "18095550102", Inbound("button", button_id="averia"))
    assert form.payload["flow"]["data"]["varios_apartamentos"] is True
    reply = await say(w, "18095550102", Inbound("flow", flow_data={
        "tipo": "electricidad", "apartamento": w["a2"].hex, "descripcion": "Se fue la luz"}))
    assert "Apartamento: A-102" in reply.body


async def test_saldo_respeta_permisos(w):
    reply = await say(w, "18095550101", Inbound("button", button_id="saldo"), now=NOW)
    assert "Apartamento A-101: pendiente RD$ 10,500.00. Vencido: RD$ 7,000.00 (2 cuotas)." in reply.body
    assert "Próximo vencimiento: RD$ 3,500.00 el 10/12/2026." in reply.body
    hijo = await say(w, "18095550103", Inbound("button", button_id="saldo"))
    assert "no tiene permiso para consultar sus finanzas" in hijo.body and "RD$" not in hijo.body


async def test_hacer_un_pago_y_enviar_comprobante_abre_caso(w):
    reply = await say(w, "18095550101", Inbound("button", button_id="pago"))
    assert "Transferencia a la cuenta 123." in reply.body and "«A-101» como referencia" in reply.body
    assert "Pendiente: RD$ 10,500.00 (vencido: RD$ 7,000.00)" in reply.body
    ok = await say(w, "18095550101", Inbound("media", media=[cases.Photo("comprobante.png", PNG)]),
                   now=NOW + timedelta(hours=1))
    assert "Recibimos tu comprobante (caso C-0001)" in ok.body
    async with tenant_session(w["res"]) as s:
        case = await s.scalar(select(SupportTicket))
        assert case.category == "comprobante" and case.apartment_id == w["a1"]
    # Una foto sin haber pulsado «Hacer un pago» no se toma como comprobante.
    other = await say(w, "18095550102", Inbound("media", media=[cases.Photo("x.png", PNG)]))
    assert "Si es un comprobante de pago" in other.body


async def test_mensajes_del_residente_se_anotan_en_su_caso(w):
    await say(w, "18095550101", Inbound("flow", flow_data={"tipo": "plomeria", "descripcion": "Gotea el grifo"}))
    reply = await say(w, "18095550101", Inbound("text", text="Estoy en casa toda la tarde"),
                      now=NOW + timedelta(minutes=5))
    assert "Anotamos tu mensaje en el caso C-0001" in reply.body
    async with tenant_session(w["res"]) as s:
        kinds = [e.kind for e in (await s.scalars(select(TicketEvent).order_by(TicketEvent.created_at))).all()]
    assert kinds == ["created", "resident"]


async def test_gestion_del_caso_plazo_respuesta_y_avisos(w):
    await say(w, "18095550101", Inbound("flow", flow_data={"tipo": "plomeria", "descripcion": "Gotea"}))
    async with tenant_session(w["res"]) as s:
        res = await s.get(Residential, w["res"])
        case = await s.scalar(select(SupportTicket))
        assert cases.sla_state(case, NOW + timedelta(hours=1), res.timezone).label == "Quedan 2 d 23 h"
        assert cases.sla_state(case, NOW + timedelta(days=4), res.timezone).kind == "overdue"
        # Subir la severidad recalcula el plazo desde la apertura.
        await cases.change_severity(s, residential=res, actor_id=w["admin"], case_id=case.id,
                                    severity=TicketPriority.HIGH)
        assert cases._aware(case.response_due_at) - cases._aware(case.created_at) == timedelta(hours=24)
        delivery = await bot.message_resident_about_case(s, residential=res, case=case, body="Mañana pasa el plomero.",
                                                         user_id=w["admin"], now=NOW + timedelta(hours=2))
        assert delivery.sent and not delivery.pending  # simulador: entregado sin red
        await cases.record_reply(s, residential_id=w["res"], actor_id=w["admin"], case_id=case.id,
                                 body="Mañana pasa el plomero.", delivered=True, now=NOW + timedelta(hours=2))
        assert cases.sla_state(case, NOW + timedelta(days=5), res.timezone).kind == "met"
        await cases.change_status(s, residential_id=w["res"], actor_id=w["admin"], case_id=case.id,
                                  status=TicketStatus.RESOLVED, now=NOW + timedelta(days=1))
        assert case.resolved_at is not None
        assert "quedó resuelto" in cases.status_notice(case, TicketStatus.RESOLVED)
        counts = await cases.case_counts(s, res, NOW + timedelta(days=1))
        assert counts.active == 0 and counts.resolved_month == 1
    async with tenant_session(w["res"]) as s:
        last = (await s.scalars(select(WhatsAppMessage).order_by(WhatsAppMessage.created_at.desc()))).first()
    assert last.body.startswith("Las Palmas · caso C-0001\nMañana pasa el plomero.")


async def test_caso_manual_sin_conversacion_ofrece_envio_asistido(w):
    async with tenant_session(w["res"]) as s:
        res = await s.get(Residential, w["res"])
        case = await cases.open_case(s, residential=res, category="ascensor", description="No baja del piso 3",
                                     resident_id=w["maria"], apartment_id=w["a1"], actor_user_id=w["admin"], now=NOW)
        assert cases.case_code(case.number) == "C-0001" and case.channel == "manual"
        delivery = await bot.message_resident_about_case(s, residential=res, case=case, body="Ya llamamos al técnico.",
                                                         user_id=w["admin"], now=NOW)
    assert not delivery.sent and "no ha escrito al chatbot" in delivery.reason
    assert delivery.assisted_url.startswith("https://web.whatsapp.com/send?phone=18095550101")


async def test_configuracion_de_tipos_valida(w):
    async with tenant_session(w["res"]) as s:
        res = await s.get(Residential, w["res"])
        types = cases.case_config(res).types
        with pytest.raises(cases.CaseError, match="30 caracteres"):
            await cases.save_case_config(s, residential_id=w["res"], actor_id=w["admin"],
                                         types=[*types, cases.CaseType("x", "Un nombre demasiado largo para whatsapp",
                                                                       "low")], sla_hours=cases.DEFAULT_SLA_HOURS)
        assert cases.new_type_key("Piscina / jacuzzi", {t.key for t in types}) == "piscina___jacuzzi"


# ─── API de Meta ────────────────────────────────────────────────────────


def test_firma_del_webhook():
    body = b'{"object":"whatsapp_business_account"}'
    sig = "sha256=" + hmac.new(b"secreto", body, hashlib.sha256).hexdigest()
    assert cloud.valid_signature(body, sig, "secreto")
    assert not cloud.valid_signature(body + b" ", sig, "secreto")
    assert not cloud.valid_signature(body, None, "secreto")


def test_lectura_de_avisos_de_meta():
    payload = {"entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "123"},
        "contacts": [{"wa_id": "18095550101", "profile": {"name": "María"}}],
        "messages": [
            {"from": "18095550101", "id": "w1", "type": "interactive",
             "interactive": {"type": "button_reply", "button_reply": {"id": "averia", "title": "Reportar una avería"}}},
            {"from": "18095550101", "id": "w2", "type": "interactive", "interactive": {
                "type": "nfm_reply", "nfm_reply": {"name": "flow", "body": "Sent", "response_json": json.dumps({
                    "flow_token": "abc", "tipo": "agua", "descripcion": "Fuga",
                    "fotos": [{"file_name": "a.jpg", "mime_type": "image/jpeg", "sha256": "x", "id": "media-1"}]})}}},
            {"from": "18095550101", "id": "w3", "type": "image", "image": {"id": "media-2", "mime_type": "image/jpeg"}},
        ],
        "statuses": [{"id": "w0", "status": "failed", "errors": [{"code": 131047, "title": "Re-engagement"}]}],
    }}]}]}
    msgs, statuses = cloud.parse_webhook(payload)
    assert [m.inbound.kind for m in msgs] == ["button", "flow", "media"]
    assert msgs[0].inbound.button_id == "averia" and msgs[0].profile_name == "María"
    assert msgs[1].inbound.flow_data["tipo"] == "agua" and msgs[1].inbound.media_refs[0].media_id == "media-1"
    assert msgs[2].inbound.media_refs[0].file_name.endswith(".jpg")
    assert statuses[0].status == "failed" and "131047" in statuses[0].error


def test_formato_de_envio_a_meta():
    from app.modules.chatbot.messages import Buttons, FlowForm, Text

    t = cloud.message_payload("18095550101", Text("Hola"), None)
    assert t["type"] == "text" and t["to"] == "18095550101"
    b = cloud.message_payload("1", Buttons("¿Qué necesitas?", [("averia", "Reportar una avería")]), None)
    assert b["interactive"]["action"]["buttons"][0]["reply"] == {"id": "averia", "title": "Reportar una avería"}
    from app.modules.chatbot.engine import MENU

    lst = cloud.message_payload("1", Buttons("¿Qué necesitas?", MENU), None)
    assert lst["interactive"]["type"] == "list" and lst["interactive"]["action"]["button"] == "Ver opciones"
    assert [r["id"] for r in lst["interactive"]["action"]["sections"][0]["rows"]] == [i for i, _ in MENU]
    f = cloud.message_payload("1", FlowForm("Cuéntanos", "Reportar avería", "tok", "AVERIA", {"tipos": []}), "999")
    params = f["interactive"]["action"]["parameters"]
    assert params["flow_id"] == "999" and params["flow_action"] == "navigate"
    assert params["flow_action_payload"] == {"screen": "AVERIA", "data": {"tipos": []}}
    with pytest.raises(cloud.CloudError, match="Flow ID"):
        cloud.message_payload("1", FlowForm("x", "y", "t", "AVERIA"), None)


def test_json_del_formulario_para_meta():
    spec = flow.flow_json()
    screen = spec["screens"][0]
    assert spec["version"] == "7.3" and screen["id"] == flow.SCREEN and screen["terminal"] is True
    names = [c.get("name") for c in screen["layout"]["children"] if c.get("name")]
    assert names == [f[0] for f in flow.FIELDS]
    footer = screen["layout"]["children"][-1]
    assert footer["type"] == "Footer" and footer["on-click-action"]["name"] == "complete"
    assert footer["on-click-action"]["payload"]["fotos"] == "${form.fotos}"  # nivel superior, como exige Meta


async def test_fotos_de_meta_se_descargan_antes_de_abrir_el_caso(w):
    async def fetch(media_id):
        assert media_id == "media-1"
        return PNG, "image/png"

    inbound = Inbound("flow", flow_data={"tipo": "agua", "descripcion": "Fuga"},
                      media_refs=[MediaRef("media-1", "foto", "image/png"), MediaRef("media-roto")])

    async def fetch_or_fail(media_id):
        if media_id == "media-roto":
            raise cloud.CloudError("no")
        return await fetch(media_id)

    await bot.receive(residential_id=w["res"], channel_id=w["ch"], wa_id="18095550101", profile_name=None,
                      inbound=inbound, provider_message_id="w9", now=NOW, fetch_media=fetch_or_fail)
    async with tenant_session(w["res"]) as s:
        case = await s.scalar(select(SupportTicket))
        reply = (await s.scalars(select(WhatsAppMessage).order_by(WhatsAppMessage.created_at.desc()))).first()
    assert len(case.photo_document_ids) == 1
    assert "No pudimos recibir alguna de las fotos" in reply.body


async def test_webhook_completo_con_canal_de_meta(w, monkeypatch):
    """Aviso firmado de Meta → caso abierto y respuesta enviada por la API (red simulada)."""
    from types import SimpleNamespace

    from app.db.enums import MessageStatus, MessagingProvider
    from app.db.models import MessagingChannel
    from app.lib import crypto
    from app.pages import webhooks

    async with tenant_session(w["res"]) as s:
        s.add(MessagingChannel(residential_id=w["res"], provider=MessagingProvider.WHATSAPP_CLOUD,
                               display_phone="+1 809-555-0000", phone_number_id="PNID-1",
                               business_account_id="WABA-1", access_token_enc=crypto.encrypt("token-secreto")))
        res = await s.get(Residential, w["res"])
        res.settings = {**(res.settings or {}), "whatsapp": {"flow_id": "FLOW-1"}}
    sent = []

    async def fake_send(phone_number_id, token, payload, client=None):
        assert token == "token-secreto" and phone_number_id == "PNID-1"
        sent.append(payload)
        return f"wamid.out{len(sent)}"

    async def fake_download(media_id, token, client=None):
        return PNG, "image/png"

    monkeypatch.setattr(cloud, "send", fake_send)
    monkeypatch.setattr(cloud, "download_media", fake_download)
    monkeypatch.setattr(webhooks, "get_settings", lambda: SimpleNamespace(
        whatsapp_app_secret=SimpleNamespace(get_secret_value=lambda: "secreto"),
        whatsapp_verify_token=SimpleNamespace(get_secret_value=lambda: "verifica")))

    def envelope(message):
        return {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": "PNID-1"},
            "contacts": [{"wa_id": "18095550101", "profile": {"name": "María"}}], "messages": [message]}}]}]}

    class FakeRequest:
        def __init__(self, body: bytes, sig: str | None, query=None):
            self._body, self.headers, self.query_params = body, {"x-hub-signature-256": sig} if sig else {}, query or {}

        async def body(self):
            return self._body

    def signed(payload):
        raw = json.dumps(payload).encode()
        return raw, "sha256=" + hmac.new(b"secreto", raw, hashlib.sha256).hexdigest()

    # Verificación inicial de Meta
    ok = await webhooks.verify(FakeRequest(b"", None, {"hub.mode": "subscribe", "hub.verify_token": "verifica",
                                                       "hub.challenge": "1234"}))
    assert ok.status_code == 200 and ok.body == b"1234"
    assert (await webhooks.verify(FakeRequest(b"", None, {"hub.mode": "subscribe", "hub.verify_token": "x"}))
            ).status_code == 403

    # Firma incorrecta → 401
    raw, _ = signed(envelope({"from": "18095550101", "id": "m1", "type": "text", "text": {"body": "hola"}}))
    assert (await webhooks.receive(FakeRequest(raw, "sha256=mala"))).status_code == 401

    # Botón «Reportar una avería» → formulario con el Flow ID configurado
    raw, sig = signed(envelope({"from": "18095550101", "id": "m2", "type": "interactive", "interactive": {
        "type": "button_reply", "button_reply": {"id": "averia", "title": "Reportar una avería"}}}))
    event_id = await webhooks.store_event(raw, json.loads(raw))
    assert await webhooks.store_event(raw, json.loads(raw)) is None  # repetido: se ignora
    await webhooks.process_event(event_id)
    assert sent[-1]["interactive"]["type"] == "flow"
    assert sent[-1]["interactive"]["action"]["parameters"]["flow_id"] == "FLOW-1"

    # Respuesta del formulario con una foto
    raw, sig = signed(envelope({"from": "18095550101", "id": "m3", "type": "interactive", "interactive": {
        "type": "nfm_reply", "nfm_reply": {"name": "flow", "body": "Sent", "response_json": json.dumps({
            "flow_token": "t", "tipo": "electricidad", "descripcion": "No hay luz en la cocina",
            "fotos": [{"file_name": "cocina.png", "mime_type": "image/png", "id": "media-9"}]})}}}))
    await webhooks.handle_payload(json.loads(raw))
    assert "Número de caso: C-0001" in sent[-1]["text"]["body"]
    async with tenant_session(w["res"]) as s:
        case = await s.scalar(select(SupportTicket))
        assert case.channel == "whatsapp" and len(case.photo_document_ids) == 1
        out = await s.scalar(select(WhatsAppMessage).where(WhatsAppMessage.provider_message_id == "wamid.out2"))
        assert out.status == MessageStatus.SENT

    # Estado «leído» de Meta
    await webhooks.handle_payload({"entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "PNID-1"}, "statuses": [{"id": "wamid.out2", "status": "read"}]}}]}]})
    async with tenant_session(w["res"]) as s:
        out = await s.scalar(select(WhatsAppMessage).where(WhatsAppMessage.provider_message_id == "wamid.out2"))
        assert out.status == MessageStatus.READ


async def test_publicar_formulario_en_meta(w):
    import httpx

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"id": "777", "success": True, "validation_errors": []})
        return httpx.Response(200, json={"status": "PUBLISHED", "id": "777"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    flow_id = await cloud.publish_flow("555", "tok", "Averías", flow.flow_json_text(), client=client)
    assert flow_id == "777"
    form = dict(x.split("=", 1) for x in calls[0].content.decode().split("&"))
    assert calls[0].url.path.endswith("/555/flows") and form["publish"] == "true"
    assert calls[0].headers["authorization"] == "Bearer tok"

    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "778", "success": True,
                                         "validation_errors": [{"message": "Falta la pantalla"}]})

    with pytest.raises(cloud.CloudError, match="no lo publicó: Falta la pantalla"):
        await cloud.publish_flow("555", "tok", "Averías", "{}",
                                 client=httpx.AsyncClient(transport=httpx.MockTransport(failing)))

    # Desde el sistema: usa el canal guardado y deja el Flow ID en la configuración
    async with platform_session() as s:
        res = await s.get(Residential, w["res"])
        await bot.save_channel(s, residential=res, actor_id=w["admin"], data=bot.ChannelSettings(
            "+1 555 0100", "111", "555", "tok-secreto", ""))

    async def fake_publish(waba, token, name, spec, client=None):
        assert (waba, token) == ("555", "tok-secreto") and name.startswith("Reporte de averías")
        return "999"

    import app.modules.chatbot.cloud as cloud_mod

    original = cloud_mod.publish_flow
    cloud_mod.publish_flow = fake_publish
    try:
        assert await bot.publish_flow(w["res"], w["admin"]) == "999"
    finally:
        cloud_mod.publish_flow = original
    async with platform_session() as s:
        res = await s.get(Residential, w["res"])
        assert res.settings["whatsapp"]["flow_id"] == "999"
