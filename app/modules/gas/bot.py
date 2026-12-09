"""Conversación del empleado que toma las lecturas del gas por WhatsApp.

Manda la foto del contador con el apartamento y la lectura escritos en el mensaje («B-302 1254.3»).
Si falta algo, el bot lo pregunta. «faltan» lista los apartamentos sin lectura este mes. Cada lectura
queda con el nombre del empleado que la envió.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Apartment, GasReading, Residential, WhatsAppContact, WhatsAppConversation
from app.lib.dates import first_of_month
from app.modules.chatbot.messages import Inbound, Outbound, Text
from app.modules.gas import service as gas
from app.modules.gas.service import GasError

APT = re.compile(r"(?<![A-Z0-9])([A-Z]{1,2}|\d{1,2})\s*[-/ ]?\s*(\d{3,4})(?![0-9])")
NUMBER = re.compile(r"\d[\d.,]*")
MISSING_WORDS = {"faltan", "pendientes", "falta", "que falta", "cuales faltan"}


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).upper()


def _key(number: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", _norm(number)).lstrip("0")


def parse_caption(text: str, numbers: dict[str, uuid.UUID]) -> tuple[uuid.UUID | None, str | None]:
    """Del texto «Apto B-302 lectura 1,254.3» saca el apartamento y la lectura (sin convertir)."""
    t = _norm(text)
    apt_id, rest = None, t
    for m in APT.finditer(t):
        key = _key(m.group(1) + m.group(2))
        if key in numbers:
            apt_id = numbers[key]
            rest = t[:m.start()] + " " + t[m.end():]
            break
    found = [n.rstrip(".,") for n in NUMBER.findall(rest)]
    return apt_id, (found[-1] if found else None)


async def _numbers(session: AsyncSession, residential_id: uuid.UUID) -> dict[str, uuid.UUID]:
    rows = (await session.execute(select(Apartment.number, Apartment.id).where(
        Apartment.residential_id == residential_id))).all()
    return {_key(n): i for n, i in rows}


async def _pending(session: AsyncSession, res: Residential, period) -> list[str]:
    rnd = await gas.get_round(session, res.id, period)
    done: set[uuid.UUID] = set()
    if rnd is not None:
        done = set((await session.scalars(select(GasReading.apartment_id).where(
            GasReading.round_id == rnd.id, GasReading.reading.is_not(None)))).all())
    rows = (await session.execute(select(Apartment.id, Apartment.number).where(
        Apartment.residential_id == res.id).order_by(Apartment.number))).all()
    return [n for i, n in rows if i not in done]


async def _saved(session: AsyncSession, res: Residential, r: GasReading, number: str, period) -> str:
    rnd = await gas.get_round(session, res.id, period)
    unit = rnd.unit if rnd else gas.gas_config(res).unit
    qty = gas.consumption(r)
    text = f"Listo: {number}, lectura {gas.fmt_qty(r.reading)} {unit}."
    if qty is not None:
        text += f" Consumo {gas.fmt_qty(qty)} (anterior {gas.fmt_qty(r.previous_reading)})."
        if qty < 0:
            text += "\nOjo: es menor que la lectura anterior. Revisa la foto y, si te equivocaste, vuelve a enviarla."
    else:
        text += " Es la primera lectura de este apartamento."
    left = len(await _pending(session, res, period))
    text += f"\nFaltan {left} apartamento{'s' if left != 1 else ''}." if left else "\nYa están todas las lecturas del mes."
    return text


def _help(res: Residential, period, reader: gas.Reader | None = None) -> Text:
    hello = f"Hola, {reader.name.split()[0]}." if reader and reader.name else "Hola."
    return Text(
        f"{hello} Este número está registrado para tomar las lecturas del gas de {res.name}.\n\n"
        "Envía la foto del contador y escribe en el mismo mensaje el apartamento y la lectura, por ejemplo "
        "«B-302 1254.3».\n\nEscribe «faltan» para ver los apartamentos sin lectura de "
        f"{gas.month_name(period)}.")


async def handle(session: AsyncSession, *, residential: Residential, conversation: WhatsAppConversation,
                 contact: WhatsAppContact, inbound: Inbound, now: datetime,
                 reader: gas.Reader | None = None) -> list[Outbound]:
    res = residential
    period = first_of_month(now.astimezone(ZoneInfo(res.timezone)).date())
    state = dict(conversation.bot_state or {})
    reader = reader or gas.reader_for(res, contact.wa_id)
    who = reader.name if reader and reader.name else f"+{contact.wa_id}"
    numbers = await _numbers(session, res.id)
    names = dict((await session.execute(select(Apartment.id, Apartment.number).where(
        Apartment.residential_id == res.id))).all())

    async def save(apt_id: uuid.UUID, raw_reading: str | None, photo=None, photo_doc: str | None = None
                   ) -> list[Outbound]:
        try:
            reading = gas.parse_quantity(raw_reading) if raw_reading else None
            r = await gas.record_reading(
                session, res=res, period=period, apartment_id=apt_id, reading=reading, photo=photo,
                photo_document_id=uuid.UUID(photo_doc) if photo_doc else None, source="whatsapp", reported_by=who)
        except GasError as e:
            return [Text(str(e))]
        if r.reading is None:
            conversation.bot_state = {"gas_reading_apt": apt_id.hex}
            return [Text(f"Guardé la foto de {names[apt_id]}. ¿Qué número marca el contador?")]
        conversation.bot_state = None
        return [Text(await _saved(session, res, r, names[apt_id], period))]

    if inbound.kind == "media":
        if not inbound.media:
            return [Text("No pude descargar la foto. Vuelve a enviarla, por favor.")]
        p = inbound.media[0]
        apt_id, raw = parse_caption(inbound.text, numbers)
        photo = gas.Photo(p.file_name, p.content)
        if apt_id is None:
            try:
                doc = await gas.store_photo(session, res.id, photo, None)
            except GasError as e:
                return [Text(str(e))]
            conversation.bot_state = {"gas_photo": doc.hex}
            return [Text("¿De qué apartamento es esta foto? Escribe el número y la lectura, por ejemplo «B-302 1254.3».")]
        return await save(apt_id, raw, photo=photo)

    text = (inbound.text or "").strip()
    if inbound.kind == "text" and _norm(text).lower() in MISSING_WORDS:
        left = await _pending(session, res, period)
        if not left:
            return [Text(f"Ya están todas las lecturas de {gas.month_name(period)}.")]
        shown = ", ".join(left[:60]) + (f" y {len(left) - 60} más" if len(left) > 60 else "")
        return [Text(f"Faltan {len(left)} apartamentos en {gas.month_name(period)}: {shown}.")]

    if inbound.kind == "text" and text:
        apt_id, raw = parse_caption(text, numbers)
        if state.get("gas_photo"):
            if apt_id is None:
                return [Text("No reconozco ese apartamento. Escríbelo como aparece en el sistema, por ejemplo «B-302».")]
            return await save(apt_id, raw, photo_doc=state["gas_photo"])
        if state.get("gas_reading_apt") and apt_id is None and raw:
            return await save(uuid.UUID(state["gas_reading_apt"]), raw)
        if apt_id is not None and raw:
            return await save(apt_id, raw)
        if apt_id is not None:
            conversation.bot_state = {"gas_reading_apt": apt_id.hex}
            return [Text(f"¿Qué número marca el contador de {names[apt_id]}? Si puedes, manda también la foto.")]
    return [_help(res, period, reader)]
