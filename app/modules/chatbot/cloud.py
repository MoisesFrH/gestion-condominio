"""API oficial de WhatsApp (Cloud API de Meta): firma del webhook, lectura de mensajes y envío.

Las funciones de formato son puras (se prueban sin red). Las de red usan httpx y el token del
número del residencial, guardado cifrado en ``messaging_channels``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass

import httpx

from app.config import get_settings
from app.modules.chatbot.messages import Buttons, FlowForm, Inbound, MediaRef, Outbound, Text

GRAPH = "https://graph.facebook.com"


class CloudError(Exception):
    pass


# ─── webhook ────────────────────────────────────────────────────────────


def valid_signature(raw_body: bytes, header: str | None, app_secret: str) -> bool:
    """Comprueba la cabecera X-Hub-Signature-256 que Meta añade a cada aviso."""
    if not header or not header.startswith("sha256=") or not app_secret:
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


@dataclass
class IncomingMessage:
    phone_number_id: str
    wa_id: str
    profile_name: str | None
    message_id: str
    inbound: Inbound
    raw: dict


@dataclass
class StatusUpdate:
    phone_number_id: str
    message_id: str
    status: str  # sent | delivered | read | failed
    error: str | None


def parse_webhook(payload: dict) -> tuple[list[IncomingMessage], list[StatusUpdate]]:
    messages: list[IncomingMessage] = []
    statuses: list[StatusUpdate] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value") or {}
            phone_number_id = (value.get("metadata") or {}).get("phone_number_id", "")
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in value.get("contacts", [])}
            for m in value.get("messages", []):
                messages.append(IncomingMessage(phone_number_id, m.get("from", ""), names.get(m.get("from")),
                                                m.get("id", ""), _inbound(m), m))
            for st in value.get("statuses", []):
                err = None
                if st.get("errors"):
                    e = st["errors"][0]
                    err = f"{e.get('code')}: {e.get('title') or e.get('message')}"
                statuses.append(StatusUpdate(phone_number_id, st.get("id", ""), st.get("status", ""), err))
    return messages, statuses


def _inbound(m: dict) -> Inbound:
    kind = m.get("type")
    if kind == "text":
        return Inbound("text", text=(m.get("text") or {}).get("body", ""))
    if kind == "button":  # botón de una plantilla
        b = m.get("button") or {}
        return Inbound("button", text=b.get("text", ""), button_id=b.get("payload"))
    if kind == "interactive":
        it = m.get("interactive") or {}
        if it.get("type") == "button_reply":
            r = it.get("button_reply") or {}
            return Inbound("button", text=r.get("title", ""), button_id=r.get("id"))
        if it.get("type") == "list_reply":
            r = it.get("list_reply") or {}
            return Inbound("button", text=r.get("title", ""), button_id=r.get("id"))
        if it.get("type") == "nfm_reply":
            try:
                data = json.loads((it.get("nfm_reply") or {}).get("response_json") or "{}")
            except ValueError:
                data = {}
            refs = []
            for i, item in enumerate(data.get("fotos") or []):
                if isinstance(item, dict) and (item.get("id") or item.get("media_id")):
                    refs.append(MediaRef(item.get("id") or item.get("media_id"),
                                         item.get("file_name") or f"foto-{i + 1}.jpg", item.get("mime_type")))
            return Inbound("flow", flow_data=data, flow_token=data.get("flow_token"), media_refs=refs)
    if kind in ("image", "document"):
        media = m.get(kind) or {}
        ext = ".jpg" if kind == "image" else ""
        name = media.get("filename") or f"archivo{ext}"
        if kind == "image" and "." not in name:
            name += ".jpg"
        return Inbound("media", text=media.get("caption", ""),
                       media_refs=[MediaRef(media.get("id", ""), name, media.get("mime_type"))])
    return Inbound("other")


# ─── envío ──────────────────────────────────────────────────────────────


def message_payload(to: str, msg: Outbound, flow_id: str | None) -> dict:
    base = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to}
    if isinstance(msg, Text):
        return {**base, "type": "text", "text": {"body": msg.body[:4096], "preview_url": False}}
    if isinstance(msg, Buttons) and len(msg.buttons) > 3:  # WhatsApp: más de 3 opciones van en una lista
        return {**base, "type": "interactive", "interactive": {
            "type": "list",
            "body": {"text": msg.body[:4096]},
            "action": {"button": "Ver opciones", "sections": [{"title": "Opciones", "rows": [
                {"id": i, "title": t[:24]} for i, t in msg.buttons[:10]]}]},
        }}
    if isinstance(msg, Buttons):
        return {**base, "type": "interactive", "interactive": {
            "type": "button",
            "body": {"text": msg.body[:1024]},
            "action": {"buttons": [{"type": "reply", "reply": {"id": i, "title": t[:20]}}
                                   for i, t in msg.buttons[:3]]},
        }}
    if isinstance(msg, FlowForm):
        if not flow_id:
            raise CloudError("Falta el identificador del formulario de averías (Flow ID) en Configuración.")
        return {**base, "type": "interactive", "interactive": {
            "type": "flow",
            "body": {"text": msg.body[:1024]},
            "action": {"name": "flow", "parameters": {
                "flow_message_version": "3",
                "flow_token": msg.flow_token,
                "flow_id": flow_id,
                "flow_cta": msg.cta[:20],
                "flow_action": "navigate",
                "flow_action_payload": {"screen": msg.screen, "data": msg.data},
            }},
        }}
    raise CloudError(f"Tipo de mensaje no admitido: {type(msg).__name__}")


def _version() -> str:
    return get_settings().whatsapp_graph_api_version


async def send(phone_number_id: str, token: str, payload: dict, client: httpx.AsyncClient | None = None) -> str:
    """Envía un mensaje y devuelve su identificador (wamid)."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=20)
    try:
        r = await client.post(f"{GRAPH}/{_version()}/{phone_number_id}/messages", json=payload,
                              headers={"Authorization": f"Bearer {token}"})
    finally:
        if own:
            await client.aclose()
    if r.status_code >= 400:
        try:
            err = r.json().get("error", {})
            raise CloudError(f"{err.get('code')}: {err.get('message')}")
        except ValueError:
            raise CloudError(f"HTTP {r.status_code}") from None
    return r.json()["messages"][0]["id"]


async def download_media(media_id: str, token: str, client: httpx.AsyncClient | None = None) -> tuple[bytes, str]:
    """Descarga una foto o documento recibido. Devuelve (contenido, tipo MIME)."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=True)
    headers = {"Authorization": f"Bearer {token}"}
    try:
        meta = await client.get(f"{GRAPH}/{_version()}/{media_id}", headers=headers)
        if meta.status_code >= 400:
            raise CloudError(f"No se pudo consultar el archivo {media_id} (HTTP {meta.status_code}).")
        info = meta.json()
        data = await client.get(info["url"], headers=headers)
        if data.status_code >= 400:
            raise CloudError(f"No se pudo descargar el archivo {media_id} (HTTP {data.status_code}).")
        return data.content, info.get("mime_type", "")
    finally:
        if own:
            await client.aclose()


async def publish_flow(waba_id: str, token: str, name: str, flow_json: str,
                       client: httpx.AsyncClient | None = None) -> str:
    """Crea el formulario (Flow) en la cuenta de WhatsApp, lo publica y devuelve su Flow ID."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=30)
    headers = {"Authorization": f"Bearer {token}"}
    try:
        r = await client.post(f"{GRAPH}/{_version()}/{waba_id}/flows", headers=headers, data={
            "name": name, "categories": json.dumps(["CUSTOMER_SUPPORT"]), "flow_json": flow_json, "publish": "true"})
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code >= 400:
            err = body.get("error", {})
            detail = err.get("error_user_msg") or err.get("message") or f"HTTP {r.status_code}"
            raise CloudError(f"Meta no aceptó el formulario: {detail}")
        flow_id = str(body.get("id") or "")
        problems = [e.get("message") or e.get("error") or str(e) for e in body.get("validation_errors") or []]
        if not flow_id:
            raise CloudError("Meta no devolvió el identificador del formulario.")
        if problems:
            raise CloudError("Meta creó el formulario pero no lo publicó: " + "; ".join(problems[:3]))
        st = await client.get(f"{GRAPH}/{_version()}/{flow_id}", headers=headers, params={"fields": "status"})
        status = (st.json() if st.status_code < 400 else {}).get("status")
        if status and status != "PUBLISHED":
            raise CloudError(f"El formulario quedó en estado {status}, no publicado. Flow ID: {flow_id}.")
        return flow_id
    finally:
        if own:
            await client.aclose()

