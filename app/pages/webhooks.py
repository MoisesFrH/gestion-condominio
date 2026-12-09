"""Webhook de la API oficial de WhatsApp (Meta).

- GET  /webhooks/whatsapp → verificación al darlo de alta en Meta (hub.verify_token).
- POST /webhooks/whatsapp → mensajes y estados. Se comprueba la firma, se guarda el aviso (una
  sola vez aunque Meta lo repita) y se contesta 200 enseguida; el procesamiento sigue en segundo
  plano para no superar el tiempo de espera de Meta. Si el servidor se reinicia a mitad, los
  avisos pendientes se procesan al arrancar.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid

from fastapi import Request, Response
from nicegui import app
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.db.models import MessagingChannel, WebhookEvent
from app.db.session import platform_session, tenant_session
from app.lib import crypto
from app.modules.cases.service import now_utc
from app.modules.chatbot import cloud
from app.modules.chatbot import service as bot

log = logging.getLogger(__name__)
PROVIDER = "whatsapp"
_tasks: set[asyncio.Task] = set()  # referencias vivas a las tareas en segundo plano


def _secret(name: str) -> str:
    value = getattr(get_settings(), name)
    return value.get_secret_value() if value else ""


@app.get("/webhooks/whatsapp")
async def verify(request: Request) -> Response:
    q = request.query_params
    token = _secret("whatsapp_verify_token")
    if q.get("hub.mode") == "subscribe" and token and q.get("hub.verify_token") == token:
        return Response(q.get("hub.challenge", ""), media_type="text/plain")
    return Response("Token de verificación no válido.", status_code=403)


@app.post("/webhooks/whatsapp")
async def receive(request: Request) -> Response:
    raw = await request.body()
    secret = _secret("whatsapp_app_secret")
    if not secret:
        return Response("Webhook de WhatsApp no configurado (falta WHATSAPP_APP_SECRET).", status_code=503)
    if not cloud.valid_signature(raw, request.headers.get("x-hub-signature-256"), secret):
        return Response("Firma no válida.", status_code=401)
    try:
        payload = json.loads(raw)
    except ValueError:
        return Response("JSON no válido.", status_code=400)
    event_id = await store_event(raw, payload)
    if event_id is not None:
        task = asyncio.create_task(process_event(event_id))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    return Response("ok", media_type="text/plain")


async def store_event(raw: bytes, payload: dict) -> uuid.UUID | None:
    """Guarda el aviso. Devuelve None si ya se había recibido (Meta reintenta)."""
    try:
        async with platform_session() as s:
            event = WebhookEvent(provider=PROVIDER, external_id=hashlib.sha256(raw).hexdigest(), payload=payload)
            s.add(event)
            await s.flush()
            return event.id
    except IntegrityError:
        return None


async def process_event(event_id: uuid.UUID) -> None:
    async with platform_session() as s:
        event = await s.get(WebhookEvent, event_id)
        payload = event.payload if event and event.processed_at is None else None
    if payload is None:
        return
    error = None
    try:
        await handle_payload(payload)
    except Exception as e:  # noqa: BLE001 — se guarda el error y el aviso queda revisable
        log.exception("Error procesando el webhook de WhatsApp")
        error = str(e)[:1000]
    async with platform_session() as s:
        event = await s.get(WebhookEvent, event_id)
        event.processed_at, event.error = now_utc(), error


async def handle_payload(payload: dict) -> None:
    messages, statuses = cloud.parse_webhook(payload)
    for m in messages:
        resolved = await bot.resolve_channel(m.phone_number_id)
        if resolved is None:
            log.warning("Mensaje para un número no registrado: %s", m.phone_number_id)
            continue
        rid, channel_id = resolved
        async with tenant_session(rid) as s:
            token = crypto.decrypt((await s.get(MessagingChannel, channel_id)).access_token_enc)

        async def fetch(media_id: str, token: str = token) -> tuple[bytes, str]:
            return await cloud.download_media(media_id, token)

        pending = await bot.receive(residential_id=rid, channel_id=channel_id, wa_id=m.wa_id,
                                    profile_name=m.profile_name, inbound=m.inbound, provider_message_id=m.message_id,
                                    raw=m.raw, fetch_media=fetch)
        await bot.flush(rid, pending)
    for st in statuses:
        await bot.apply_status(st)


async def process_pending() -> None:
    """Al arrancar: procesa los avisos que quedaron a medias."""
    async with platform_session() as s:
        ids = (await s.scalars(select(WebhookEvent.id).where(WebhookEvent.provider == PROVIDER,
                                                             WebhookEvent.processed_at.is_(None)))).all()
    for event_id in ids:
        await process_event(event_id)


