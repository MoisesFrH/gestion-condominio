"""Conversaciones del chatbot: contactos, mensajes guardados y entrega por el canal que toque.

El mismo recorrido sirve para la API de WhatsApp (webhook) y para el simulador:
``receive()`` guarda el mensaje entrante, llama al bot y deja en cola las respuestas; después de
confirmar la transacción, ``flush()`` las envía a Meta (en el simulador ya quedan entregadas).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.enums import (
    ConversationStatus,
    MessageDirection,
    MessageSender,
    MessageStatus,
    MessagingProvider,
    RecordStatus,
)
from app.db.models import (
    MessagingChannel,
    Resident,
    Residential,
    SupportTicket,
    WhatsAppContact,
    WhatsAppConversation,
    WhatsAppMessage,
)
from app.db.session import platform_session, tenant_session
from app.lib import crypto
from app.modules.cases import service as cases
from app.modules.cases.service import Photo, now_utc
from app.modules.chatbot import cloud, engine
from app.modules.chatbot.messages import FlowForm, Inbound, Outbound, Text, kind, summary

log = logging.getLogger(__name__)
SERVICE_WINDOW = timedelta(hours=24)  # WhatsApp solo deja escribir libremente 24 h tras el último mensaje


# ─── canales ────────────────────────────────────────────────────────────


async def resolve_channel(phone_number_id: str) -> tuple[uuid.UUID, uuid.UUID] | None:
    """phone_number_id de Meta → (residencial, canal). En PostgreSQL pasa por la función de RLS."""
    async with platform_session() as s:
        if s.bind.dialect.name == "postgresql":
            row = (await s.execute(text("SELECT residential_id, channel_id FROM app_resolve_channel(:p)"),
                                   {"p": phone_number_id})).first()
        else:
            row = (await s.execute(select(MessagingChannel.residential_id, MessagingChannel.id).where(
                MessagingChannel.phone_number_id == phone_number_id, MessagingChannel.is_active.is_(True)))).first()
    return (row[0], row[1]) if row else None


def simulator_phone_id(residential_id: uuid.UUID) -> str:
    return f"sim-{residential_id.hex}"


async def simulator_channel(session: AsyncSession, residential_id: uuid.UUID) -> MessagingChannel:
    ch = await session.scalar(select(MessagingChannel).where(
        MessagingChannel.residential_id == residential_id, MessagingChannel.provider == MessagingProvider.SIMULATOR))
    if ch is None:
        ch = MessagingChannel(residential_id=residential_id, provider=MessagingProvider.SIMULATOR,
                              display_phone="Simulador", phone_number_id=simulator_phone_id(residential_id),
                              business_account_id="-", access_token_enc="", is_active=True)
        session.add(ch)
        await session.flush()
    return ch


PURPOSES = ("residents", "staff")  # número de los residentes · número del personal (lecturas del gas)


async def cloud_channel(session: AsyncSession, residential_id: uuid.UUID,
                        purpose: str = "residents") -> MessagingChannel | None:
    return await session.scalar(select(MessagingChannel).where(
        MessagingChannel.residential_id == residential_id, MessagingChannel.provider == MessagingProvider.WHATSAPP_CLOUD,
        MessagingChannel.purpose == purpose, MessagingChannel.is_active.is_(True)))


async def _any_cloud_channel(session: AsyncSession, residential_id: uuid.UUID,
                             purpose: str) -> MessagingChannel | None:
    """El canal de ese propósito aunque esté desactivado."""
    return await session.scalar(select(MessagingChannel).where(
        MessagingChannel.residential_id == residential_id, MessagingChannel.provider == MessagingProvider.WHATSAPP_CLOUD,
        MessagingChannel.purpose == purpose))


def channel_kind(ch: MessagingChannel) -> str:
    return "simulator" if ch.provider == MessagingProvider.SIMULATOR else "whatsapp"


# ─── contactos y conversaciones ─────────────────────────────────────────


async def find_resident(session: AsyncSession, residential_id: uuid.UUID, wa_id: str) -> Resident | None:
    e164 = "+" + "".join(c for c in wa_id if c.isdigit())
    return await session.scalar(
        select(Resident).where(Resident.residential_id == residential_id, Resident.status == RecordStatus.ACTIVE,
                               or_(Resident.whatsapp_phone == e164, Resident.phone == e164))
        .order_by(Resident.whatsapp_phone.is_(None)).limit(1)
    )


async def ensure_contact(session: AsyncSession, residential_id: uuid.UUID, wa_id: str,
                         profile_name: str | None) -> WhatsAppContact:
    contact = await session.scalar(select(WhatsAppContact).where(
        WhatsAppContact.residential_id == residential_id, WhatsAppContact.wa_id == wa_id))
    resident = await find_resident(session, residential_id, wa_id)
    if contact is None:
        contact = WhatsAppContact(residential_id=residential_id, wa_id=wa_id, profile_name=profile_name)
        session.add(contact)
    contact.resident_id = resident.id if resident else None  # por si lo registraron después
    if profile_name:
        contact.profile_name = profile_name
    await session.flush()
    return contact


async def ensure_conversation(session: AsyncSession, residential_id: uuid.UUID, channel_id: uuid.UUID,
                              contact: WhatsAppContact) -> WhatsAppConversation:
    conv = await session.scalar(
        select(WhatsAppConversation).where(
            WhatsAppConversation.residential_id == residential_id, WhatsAppConversation.channel_id == channel_id,
            WhatsAppConversation.contact_id == contact.id, WhatsAppConversation.status != ConversationStatus.CLOSED)
        .order_by(WhatsAppConversation.last_message_at.desc()).limit(1))
    if conv is None:
        conv = WhatsAppConversation(residential_id=residential_id, channel_id=channel_id, contact_id=contact.id)
        session.add(conv)
        await session.flush()
    return conv


# ─── entrada ────────────────────────────────────────────────────────────


@dataclass
class PendingSend:
    message_id: uuid.UUID
    phone_number_id: str
    token: str
    payload: dict


MediaFetcher = Callable[[str], Awaitable[tuple[bytes, str]]]


async def receive(
    *, residential_id: uuid.UUID, channel_id: uuid.UUID, wa_id: str, profile_name: str | None, inbound: Inbound,
    provider_message_id: str | None, raw: dict | None = None, now: datetime | None = None,
    fetch_media: MediaFetcher | None = None,
) -> list[PendingSend]:
    """Procesa un mensaje entrante completo en una transacción. Devuelve lo que falta enviar a Meta."""
    now = now or now_utc()
    async with tenant_session(residential_id) as s:
        if provider_message_id and await s.scalar(select(WhatsAppMessage.id).where(
                WhatsAppMessage.provider_message_id == provider_message_id)):
            return []  # Meta reenvía avisos: cada mensaje se procesa una sola vez
        residential = await s.get(Residential, residential_id)
        channel = await s.get(MessagingChannel, channel_id)
        contact = await ensure_contact(s, residential_id, wa_id, profile_name)
        contact.last_inbound_at = now
        conv = await ensure_conversation(s, residential_id, channel_id, contact)
        conv.last_message_at = now

        if inbound.media_refs and fetch_media is not None:
            for ref in inbound.media_refs:
                try:
                    content, mime = await fetch_media(ref.media_id)
                    inbound.media.append(Photo(_file_name(ref.file_name, mime), content))
                except Exception as e:  # noqa: BLE001 — la foto no debe impedir abrir el caso
                    log.warning("No se pudo descargar el archivo %s: %s", ref.media_id, e)
                    inbound.media_failed = True

        s.add(WhatsAppMessage(
            created_at=now_utc(), residential_id=residential_id, conversation_id=conv.id, direction=MessageDirection.INBOUND,
            sender=MessageSender.RESIDENT, provider_message_id=provider_message_id, type=inbound.kind,
            body=inbound.describe(), payload=_safe_payload(inbound, raw), status=MessageStatus.RECEIVED))
        resident = await s.get(Resident, contact.resident_id) if contact.resident_id else None
        outs = await engine.handle(s, residential=residential, conversation=conv, contact=contact, resident=resident,
                                   inbound=inbound, now=now, channel_kind=channel_kind(channel),
                                   channel_purpose=channel.purpose or "residents")
        return await queue(s, residential, conv, contact, channel, outs, sender=MessageSender.BOT, now=now)


def _file_name(name: str | None, mime: str) -> str:
    name = name or "archivo"
    if "." not in name:
        name += {"image/png": ".png", "image/webp": ".webp", "application/pdf": ".pdf"}.get(mime, ".jpg")
    return name


def _safe_payload(inbound: Inbound, raw: dict | None) -> dict | None:
    if inbound.kind == "flow":
        data = {k: v for k, v in (inbound.flow_data or {}).items() if k != "fotos"}
        return {"flow": data, "photos": len(inbound.media)}
    if inbound.kind == "button":
        return {"button": inbound.button_id}
    return None


# ─── salida ─────────────────────────────────────────────────────────────


async def queue(session: AsyncSession, residential: Residential, conv: WhatsAppConversation,
                contact: WhatsAppContact, channel: MessagingChannel, outs: list[Outbound], *,
                sender: MessageSender, user_id: uuid.UUID | None = None,
                now: datetime | None = None) -> list[PendingSend]:
    now = now or now_utc()
    simulated = channel.provider == MessagingProvider.SIMULATOR
    flow_id = ((residential.settings or {}).get("whatsapp") or {}).get("flow_id")
    pending: list[PendingSend] = []
    for out in outs:
        error = None
        payload = None
        if not simulated:
            if isinstance(out, FlowForm) and not flow_id:
                error = "Falta el Flow ID del formulario de averías en Configuración."
                out = Text("Ahora mismo no puedo abrir el formulario de averías. Por favor, escribe tu reporte "
                           "a la administración" + (f": {residential.contact_info}" if residential.contact_info
                                                     else "."))
            payload = cloud.message_payload(contact.wa_id, out, flow_id)
        msg = WhatsAppMessage(
            created_at=now_utc(), residential_id=residential.id, conversation_id=conv.id, direction=MessageDirection.OUTBOUND,
            sender=sender, type=kind(out), body=summary(out), sent_by_id=user_id,
            payload=_outbound_payload(out), status=MessageStatus.DELIVERED if simulated else MessageStatus.QUEUED,
            error_message=error, status_updated_at=now)
        session.add(msg)
        await session.flush()
        if payload is not None:
            pending.append(PendingSend(msg.id, channel.phone_number_id, crypto.decrypt(channel.access_token_enc),
                                       payload))
    conv.last_message_at = now
    return pending


def _outbound_payload(out: Outbound) -> dict | None:
    """Lo necesario para que el simulador dibuje botones y formularios (sin secretos)."""
    from app.modules.chatbot.messages import Buttons

    if isinstance(out, Buttons):
        return {"buttons": [list(b) for b in out.buttons]}
    if isinstance(out, FlowForm):
        return {"flow": {"cta": out.cta, "screen": out.screen, "data": out.data, "token": out.flow_token}}
    return None


async def flush(residential_id: uuid.UUID, pending: list[PendingSend]) -> None:
    """Envía a Meta lo que quedó en cola. Cada resultado se guarda en el mensaje."""
    if not pending:
        return
    import httpx

    async with httpx.AsyncClient(timeout=20) as client:
        results = []
        for p in pending:
            try:
                wamid = await cloud.send(p.phone_number_id, p.token, p.payload, client)
                results.append((p.message_id, MessageStatus.SENT, wamid, None))
            except Exception as e:  # noqa: BLE001
                log.warning("Fallo al enviar a WhatsApp: %s", e)
                results.append((p.message_id, MessageStatus.FAILED, None, str(e)[:500]))
    async with tenant_session(residential_id) as s:
        for msg_id, status, wamid, err in results:
            msg = await s.get(WhatsAppMessage, msg_id)
            msg.status, msg.provider_message_id, msg.status_updated_at = status, wamid, now_utc()
            if err:
                msg.error_message = err


async def apply_status(update: cloud.StatusUpdate) -> None:
    resolved = await resolve_channel(update.phone_number_id)
    if not resolved:
        return
    mapping = {"sent": MessageStatus.SENT, "delivered": MessageStatus.DELIVERED, "read": MessageStatus.READ,
               "failed": MessageStatus.FAILED}
    if update.status not in mapping:
        return
    async with tenant_session(resolved[0]) as s:
        msg = await s.scalar(select(WhatsAppMessage).where(WhatsAppMessage.provider_message_id == update.message_id))
        if msg is not None:
            msg.status, msg.status_updated_at = mapping[update.status], now_utc()
            if update.error:
                msg.error_message = update.error


# ─── mensajes de la administración al residente ─────────────────────────


@dataclass
class Delivery:
    sent: bool  # quedó en cola o entregado por el canal
    pending: list[PendingSend]
    reason: str | None = None  # por qué no se pudo
    assisted_url: str | None = None  # alternativa: WhatsApp Web con el texto escrito


async def message_resident_about_case(session: AsyncSession, *, residential: Residential, case: SupportTicket,
                                      body: str, user_id: uuid.UUID | None,
                                      now: datetime | None = None) -> Delivery:
    """Envía un mensaje al residente por la conversación del caso, si WhatsApp lo permite."""
    from app.modules.communications.service import whatsapp_web_url

    now = now or now_utc()
    text_ = f"{residential.name} · caso {cases.case_code(case.number)}\n{body.strip()}"
    resident = await session.get(Resident, case.resident_id) if case.resident_id else None
    phone = resident.whatsapp_phone or resident.phone if resident else None
    assisted = whatsapp_web_url(phone, text_) if phone else None

    conv = await session.get(WhatsAppConversation, case.conversation_id) if case.conversation_id else None
    contact = channel = None
    if conv is not None:
        contact = await session.get(WhatsAppContact, conv.contact_id)
        channel = await session.get(MessagingChannel, conv.channel_id)
    elif resident is not None and phone:
        channel = await cloud_channel(session, residential.id)
        if channel is not None:
            contact = await session.scalar(select(WhatsAppContact).where(
                WhatsAppContact.residential_id == residential.id, WhatsAppContact.resident_id == resident.id))
            if contact is not None:
                conv = await ensure_conversation(session, residential.id, channel.id, contact)
    if conv is None or contact is None or channel is None:
        return Delivery(False, [], "Este residente no ha escrito al chatbot, así que WhatsApp no permite "
                                   "escribirle desde el sistema.", assisted)
    if channel.provider != MessagingProvider.SIMULATOR:
        last = cases._aware(contact.last_inbound_at)
        if last is None or now - last > SERVICE_WINDOW:
            return Delivery(False, [], "Han pasado más de 24 horas desde el último mensaje del residente: "
                                       "WhatsApp solo permite escribirle con una plantilla aprobada.", assisted)
    pending = await queue(session, residential, conv, contact, channel, [Text(text_)], sender=MessageSender.USER,
                          user_id=user_id, now=now)
    return Delivery(True, pending)


async def conversation_messages(session: AsyncSession, residential_id: uuid.UUID,
                                conversation_id: uuid.UUID) -> list[WhatsAppMessage]:
    return list((await session.scalars(
        select(WhatsAppMessage).where(WhatsAppMessage.residential_id == residential_id,
                                      WhatsAppMessage.conversation_id == conversation_id)
        .order_by(WhatsAppMessage.created_at, WhatsAppMessage.id))).all())


# ─── configuración del canal de Meta ────────────────────────────────────


class ChannelError(Exception):
    pass


@dataclass
class ChannelSettings:
    display_phone: str = ""
    phone_number_id: str = ""
    business_account_id: str = ""
    access_token: str = ""  # vacío al editar → se conserva el actual
    flow_id: str = ""
    active: bool = True


async def channel_settings(session: AsyncSession, residential: Residential,
                           purpose: str = "residents") -> tuple[ChannelSettings, bool]:
    """Datos actuales (sin el token) y si ya hay token guardado."""
    ch = await _any_cloud_channel(session, residential.id, purpose)
    flow_id = ((residential.settings or {}).get("whatsapp") or {}).get("flow_id", "") if purpose == "residents" else ""
    if ch is None:
        if purpose == "staff":  # lo normal es que el número del personal esté en la misma cuenta de Meta
            main = await _any_cloud_channel(session, residential.id, "residents")
            return ChannelSettings(business_account_id=main.business_account_id if main else ""), False
        return ChannelSettings(flow_id=flow_id), False
    return ChannelSettings(ch.display_phone, ch.phone_number_id, ch.business_account_id, "", flow_id,
                           ch.is_active), bool(ch.access_token_enc)


async def save_channel(session: AsyncSession, *, residential: Residential, actor_id: uuid.UUID,
                       data: ChannelSettings, purpose: str = "residents") -> None:
    from sqlalchemy.exc import IntegrityError

    from app.audit import audit

    if purpose not in PURPOSES:
        raise ValueError(purpose)
    pnid, waba = data.phone_number_id.strip(), data.business_account_id.strip()
    if not pnid.isdigit() or not waba.isdigit():
        raise ChannelError("El Phone number ID y el WhatsApp Business Account ID son números que da Meta.")
    if purpose == "residents" and data.flow_id.strip() and not data.flow_id.strip().isdigit():
        raise ChannelError("El Flow ID es un número que da Meta al publicar el formulario.")
    other = await _any_cloud_channel(session, residential.id, "staff" if purpose == "residents" else "residents")
    if other is not None and other.phone_number_id == pnid:
        raise ChannelError("El número del personal tiene que ser distinto del de los residentes.")
    ch = await _any_cloud_channel(session, residential.id, purpose)
    token = data.access_token.strip()
    if ch is None:
        if not token and purpose == "staff" and other is not None and other.access_token_enc:
            token_enc = other.access_token_enc  # mismo token que el número de los residentes
        elif not token:
            raise ChannelError("Falta el token de acceso.")
        else:
            token_enc = ""
        ch = MessagingChannel(residential_id=residential.id, provider=MessagingProvider.WHATSAPP_CLOUD,
                              phone_number_id=pnid, business_account_id=waba, display_phone="",
                              access_token_enc=token_enc, purpose=purpose)
        session.add(ch)
    ch.phone_number_id, ch.business_account_id = pnid, waba
    ch.display_phone = data.display_phone.strip()[:20]
    ch.is_active = data.active
    if token:
        shared = other is not None and ch.access_token_enc and other.access_token_enc == ch.access_token_enc
        ch.access_token_enc = crypto.encrypt(token)
        if shared:  # el otro número usaba el mismo token: se cambia en los dos
            other.access_token_enc = ch.access_token_enc
    if purpose == "residents":
        settings = dict(residential.settings or {})
        settings["whatsapp"] = {**(settings.get("whatsapp") or {}), "flow_id": data.flow_id.strip()}
        residential.settings = settings
    try:
        async with session.begin_nested():
            await session.flush()
    except IntegrityError:
        raise ChannelError("Ese Phone number ID ya está conectado a otro residencial.") from None
    after = {"purpose": purpose, "phone_number_id": pnid, "display_phone": ch.display_phone,
             "active": ch.is_active, "token_changed": bool(token)}
    if purpose == "residents":
        after["flow_id"] = data.flow_id.strip()
    await audit(session, action="whatsapp.channel", entity_type="messaging_channel", entity_id=ch.id,
                residential_id=residential.id, actor_user_id=actor_id, after=after)


async def publish_flow(residential_id: uuid.UUID, actor_id: uuid.UUID, now: datetime | None = None) -> str:
    """Publica el formulario de averías en la cuenta de WhatsApp conectada y guarda su Flow ID."""
    import httpx
    from sqlalchemy.orm.attributes import flag_modified

    from app.audit import audit
    from app.modules.chatbot import flow as flow_spec

    now = now or now_utc()
    async with tenant_session(residential_id) as s:
        ch = await cloud_channel(s, residential_id)
        if ch is None or not ch.access_token_enc or not ch.business_account_id:
            raise ChannelError("Primero guarda el WhatsApp Business Account ID y el token.")
        waba, token = ch.business_account_id, crypto.decrypt(ch.access_token_enc)
    try:
        flow_id = await cloud.publish_flow(waba, token, f"Reporte de averías {now:%Y-%m-%d %H.%M}",
                                           flow_spec.flow_json_text())
    except (cloud.CloudError, httpx.HTTPError) as e:
        raise ChannelError(str(e) or "No se pudo conectar con Meta.") from e
    async with tenant_session(residential_id) as s:
        res = await s.get(Residential, residential_id)
        settings = dict(res.settings or {})
        settings["whatsapp"] = {**(settings.get("whatsapp") or {}), "flow_id": flow_id}
        res.settings = settings
        flag_modified(res, "settings")
        await audit(s, action="whatsapp.flow_publish", entity_type="residential", entity_id=res.id,
                    residential_id=res.id, actor_user_id=actor_id, after={"flow_id": flow_id})
    return flow_id

