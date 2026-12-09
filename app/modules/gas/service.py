"""Lectura mensual del gas.

1. Cada mes se abre una «ronda» de lecturas con su precio por unidad.
2. Un empleado fotografía el contador de cada apartamento. Manda la foto por WhatsApp con el
   apartamento y la lectura (o la sube desde el celular). Queda en el apartamento con su foto.
3. El sistema calcula el consumo (lectura actual − anterior) y avisa de lo raro: una lectura menor
   que la anterior, un consumo muy por encima de lo normal de ese apartamento, o una foto sin número.
4. La administración revisa y «cobra»: se crea el cargo del gas en la cuenta de cada apartamento.
5. Cada residente recibe su lectura, consumo, monto y saldo; también lo consulta en el chatbot.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.audit import audit
from app.db.enums import DocumentKind
from app.db.models import (
    Apartment,
    ApartmentResident,
    Campaign,
    Document,
    GasReading,
    GasRound,
    Invoice,
    Resident,
    Residential,
)
from app.lib import storage
from app.lib.dates import MONTHS_ES, first_of_month, format_date
from app.lib.money import format_money
from app.modules.billing.service import add_charge
from app.modules.communications.service import Audience, CommunicationError, create_send

ALERT_FACTOR = 3  # consumo «muy alto»: más de 3 veces lo normal de ese apartamento


class GasError(Exception):
    """Error mostrado tal cual al usuario."""


# ─── configuración ──────────────────────────────────────────────────────


@dataclass
class GasConfig:
    enabled: bool
    unit: str  # «galones», «m³»…
    price_cents: int  # precio por unidad que se propone al abrir cada mes
    due_days: int  # días para pagar el cargo
    # Quienes toman las lecturas por WhatsApp. Al guardar se aceptan también líneas de texto
    # «Nombre, +1 809 555 0150»; al leer siempre son Reader.
    readers: list[Reader] | list[str]


@dataclass
class Reader:
    """Empleado que manda las lecturas por WhatsApp. Su nombre queda en cada lectura que envía."""

    name: str
    phone: str  # solo dígitos, con el código del país

    @property
    def label(self) -> str:
        return self.name or f"+{self.phone}"

    def line(self) -> str:
        return f"{self.name}, +{self.phone}" if self.name else f"+{self.phone}"


def digits(phone: str | None) -> str:
    return re.sub(r"\D", "", phone or "")


def _reader(raw) -> Reader | None:
    if isinstance(raw, dict):
        d = digits(raw.get("phone"))
        return Reader((raw.get("name") or "").strip(), d) if d else None
    d = digits(raw)  # configuraciones antiguas: solo el teléfono
    return Reader("", d) if d else None


def gas_config(res: Residential) -> GasConfig:
    raw = (res.settings or {}).get("gas") or {}
    return GasConfig(enabled=bool(raw.get("enabled", False)), unit=raw.get("unit") or "galones",
                     price_cents=int(raw.get("price_cents") or 0), due_days=int(raw.get("due_days") or 10),
                     readers=[r for r in (_reader(x) for x in raw.get("readers") or []) if r])


READER_LINE = re.compile(r"^(?P<name>.*?)[\s,;:–—-]*(?P<phone>\+?[\d][\d\s().-]{6,})\s*$")


def parse_reader(item: Reader | str) -> Reader | None:
    """«Ramón Pérez, +1 809 555 0150» → Reader. Un número dominicano de 10 cifras recibe el 1 delante."""
    if isinstance(item, Reader):
        name, phone = item.name, item.phone
    else:
        line = (item or "").strip()
        if not line:
            return None
        m = READER_LINE.match(line)
        if m is None:
            raise GasError(f"En «{line}» falta el teléfono. Escribe el nombre y el WhatsApp, por ejemplo "
                           "«Ramón Pérez, +1 809 555 0150».")
        name, phone = m.group("name"), m.group("phone")
    name = re.sub(r"\s+", " ", (name or "").strip(" ,;:-–—"))[:60]
    d = digits(phone)
    if len(d) == 10:  # número dominicano sin el 1 delante
        d = "1" + d
    if len(d) < 10:
        raise GasError(f"El teléfono «{phone}» no es válido.")
    if not name:
        raise GasError(f"Escribe el nombre de quien usa el +{d}, por ejemplo «Ramón Pérez, +{d}». "
                       "Es el nombre que queda en cada lectura que envíe.")
    return Reader(name, d)


async def save_gas_config(session: AsyncSession, *, residential: Residential, actor_id: uuid.UUID,
                          cfg: GasConfig) -> None:
    unit = (cfg.unit or "").strip()[:20]
    if not unit:
        raise GasError("Indica la unidad de medida (por ejemplo, galones).")
    if cfg.price_cents < 0:
        raise GasError("El precio no puede ser negativo.")
    if not 0 <= cfg.due_days <= 60:
        raise GasError("Los días para pagar deben estar entre 0 y 60.")
    readers: list[Reader] = []
    for item in cfg.readers:
        r = parse_reader(item)
        if r and r.phone not in {x.phone for x in readers}:
            readers.append(r)
    res = await session.get(Residential, residential.id)
    settings = dict(res.settings or {})
    settings["gas"] = {"enabled": bool(cfg.enabled), "unit": unit, "price_cents": cfg.price_cents,
                       "due_days": cfg.due_days, "readers": [{"name": r.name, "phone": r.phone} for r in readers]}
    res.settings = settings
    flag_modified(res, "settings")
    residential.settings = settings
    await audit(session, action="gas.config", entity_type="residential", entity_id=res.id, residential_id=res.id,
                actor_user_id=actor_id, after=settings["gas"])


def reader_for(res: Residential, wa_id: str) -> Reader | None:
    """El empleado registrado con ese WhatsApp (esté o no activado el gas)."""
    d = digits(wa_id)
    return next((r for r in gas_config(res).readers if r.phone == d), None)


def is_reader(res: Residential, wa_id: str) -> bool:
    return gas_config(res).enabled and reader_for(res, wa_id) is not None


def month_name(d: date) -> str:
    return f"{MONTHS_ES[d.month - 1]} {d.year}"


def fmt_qty(value: Decimal | None) -> str:
    if value is None:
        return "—"
    return f"{Decimal(value).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,f}"


# ─── rondas ─────────────────────────────────────────────────────────────


async def get_round(session: AsyncSession, residential_id: uuid.UUID, period: date) -> GasRound | None:
    return await session.scalar(select(GasRound).where(GasRound.residential_id == residential_id,
                                                       GasRound.period == first_of_month(period)))


async def open_round(session: AsyncSession, res: Residential, period: date,
                     actor_id: uuid.UUID | None = None) -> GasRound:
    period = first_of_month(period)
    rnd = await get_round(session, res.id, period)
    if rnd is None:
        cfg = gas_config(res)
        rnd = GasRound(residential_id=res.id, period=period, unit=cfg.unit, price_cents=cfg.price_cents,
                       created_by_id=actor_id)
        session.add(rnd)
        await session.flush()
    return rnd


async def set_price(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, round_id: uuid.UUID,
                    price_cents: int) -> GasRound:
    rnd = await session.get(GasRound, round_id)
    if rnd is None or rnd.residential_id != residential_id:
        raise GasError("Mes no encontrado.")
    if price_cents <= 0:
        raise GasError("El precio debe ser mayor que cero.")
    billed = await session.scalar(select(GasReading.id).where(GasReading.round_id == rnd.id,
                                                              GasReading.invoice_id.is_not(None)).limit(1))
    if billed is not None:
        raise GasError("Ya hay lecturas cobradas este mes con el precio anterior.")
    rnd.price_cents = price_cents
    await audit(session, action="gas.price", entity_type="gas_round", entity_id=rnd.id,
                residential_id=residential_id, actor_user_id=actor_id, after={"price_cents": price_cents})
    return rnd


# ─── lecturas ───────────────────────────────────────────────────────────


def parse_quantity(text: str | None) -> Decimal | None:
    """«1,254.3», «1254,3», «1.254,30» → Decimal. Vacío → None."""
    t = (text or "").strip().replace(" ", "")
    if not t:
        return None
    if "," in t and "." in t:  # el último separador es el decimal
        t = t.replace(",", "") if t.rfind(".") > t.rfind(",") else t.replace(".", "").replace(",", ".")
    elif "," in t:
        parts = t.split(",")
        t = t.replace(",", "") if len(parts[-1]) == 3 and len(parts) > 1 and len(parts[0]) <= 3 else t.replace(",", ".")
    try:
        value = Decimal(t)
    except InvalidOperation:
        raise GasError(f"«{text}» no es una lectura válida.") from None
    if value < 0:
        raise GasError("La lectura no puede ser negativa.")
    return value


async def previous_reading(session: AsyncSession, residential_id: uuid.UUID, apartment_id: uuid.UUID,
                           period: date) -> Decimal | None:
    row = (await session.execute(
        select(GasReading.reading).join(GasRound, GasRound.id == GasReading.round_id)
        .where(GasReading.residential_id == residential_id, GasReading.apartment_id == apartment_id,
               GasReading.reading.is_not(None), GasRound.period < first_of_month(period))
        .order_by(GasRound.period.desc()).limit(1))).first()
    return Decimal(row[0]) if row else None


@dataclass
class Photo:
    file_name: str
    content: bytes


async def store_photo(session: AsyncSession, residential_id: uuid.UUID, photo: Photo,
                      actor_id: uuid.UUID | None) -> uuid.UUID:
    try:
        stored = storage.save(residential_id, photo.file_name, photo.content)
    except storage.StorageError as e:
        raise GasError(str(e)) from None
    doc = Document(residential_id=residential_id, kind=DocumentKind.OTHER, storage_key=stored.key,
                   file_name=photo.file_name[:255], mime_type=stored.mime, size_bytes=stored.size,
                   sha256=stored.sha256, uploaded_by_id=actor_id)
    session.add(doc)
    await session.flush()
    return doc.id


async def record_reading(
    session: AsyncSession, *, res: Residential, period: date, apartment_id: uuid.UUID,
    reading: Decimal | None = None, photo: Photo | None = None, photo_document_id: uuid.UUID | None = None,
    previous: Decimal | None = None, source: str = "web", reported_by: str | None = None,
    actor_id: uuid.UUID | None = None,
) -> GasReading:
    """Guarda (o corrige) la lectura de un apartamento en el mes. La foto y el número pueden llegar por separado."""
    apt = await session.get(Apartment, apartment_id)
    if apt is None or apt.residential_id != res.id:
        raise GasError("Apartamento no encontrado.")
    rnd = await open_round(session, res, period, actor_id)
    r = await session.scalar(select(GasReading).where(GasReading.round_id == rnd.id,
                                                      GasReading.apartment_id == apt.id))
    if r is not None and r.invoice_id is not None and (reading is not None and reading != r.reading):
        raise GasError(f"La lectura de {apt.number} ya se cobró. Anula su cargo antes de corregirla.")
    if r is None:
        r = GasReading(residential_id=res.id, round_id=rnd.id, apartment_id=apt.id, source=source)
        r.previous_reading = await previous_reading(session, res.id, apt.id, rnd.period)
        session.add(r)
    if previous is not None:
        r.previous_reading = previous
    if reading is not None:
        r.reading = reading
    if photo is not None:
        photo_document_id = await store_photo(session, res.id, photo, actor_id)
    if photo_document_id is not None:
        r.photo_document_id = photo_document_id
    r.source = source
    if reported_by:
        r.reported_by = reported_by[:120]
    r.updated_at = datetime.now(UTC)
    await session.flush()
    await audit(session, action="gas.reading", entity_type="gas_reading", entity_id=r.id, residential_id=res.id,
                actor_user_id=actor_id, after={"apartment": apt.number, "reading": str(r.reading),
                                               "photo": bool(r.photo_document_id), "source": source})
    return r


def consumption(r: GasReading) -> Decimal | None:
    if r.reading is None or r.previous_reading is None:
        return None
    return Decimal(r.reading) - Decimal(r.previous_reading)


def amount_for(qty: Decimal | None, price_cents: int) -> int | None:
    if qty is None or qty <= 0 or price_cents <= 0:
        return None
    return int((qty * price_cents).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


# ─── vista del mes ──────────────────────────────────────────────────────


@dataclass
class Row:
    apartment_id: uuid.UUID
    number: str
    holder: str | None
    reading: GasReading | None
    previous: Decimal | None
    consumption: Decimal | None
    amount_cents: int | None
    alerts: list[str] = field(default_factory=list)  # impiden cobrar hasta revisarla

    @property
    def notes(self) -> list[str]:
        """Avisos que no impiden cobrar."""
        return ["Sin foto"] if self.reading is not None and self.reading.photo_document_id is None else []

    @property
    def state(self) -> str:
        """pending | no_number | alert | first | ready | billed"""
        r = self.reading
        if r is None:
            return "pending"
        if r.invoice_id:
            return "billed"
        if r.reading is None:
            return "no_number"
        if self.alerts:
            return "alert"
        if self.previous is None:
            return "first"
        return "ready"


@dataclass
class RoundView:
    round: GasRound
    rows: list[Row]

    def count(self, *states: str) -> int:
        return sum(1 for r in self.rows if r.state in states)

    @property
    def to_bill(self) -> list[Row]:
        return [r for r in self.rows if r.state == "ready" and r.amount_cents]

    @property
    def total_consumption(self) -> Decimal:
        return sum((r.consumption for r in self.rows if r.consumption and r.consumption > 0), Decimal(0))


async def _history(session: AsyncSession, residential_id: uuid.UUID, before: date) -> dict[uuid.UUID, list[Decimal]]:
    """Consumos de meses anteriores por apartamento, para saber qué es «normal» en cada uno."""
    rows = (await session.execute(
        select(GasReading.apartment_id, GasReading.reading, GasReading.previous_reading)
        .join(GasRound, GasRound.id == GasReading.round_id)
        .where(GasReading.residential_id == residential_id, GasRound.period < before,
               GasReading.reading.is_not(None), GasReading.previous_reading.is_not(None))
        .order_by(GasRound.period.desc()))).all()
    out: dict[uuid.UUID, list[Decimal]] = {}
    for apt, cur, prev in rows:
        c = Decimal(cur) - Decimal(prev)
        if c > 0 and len(out.setdefault(apt, [])) < 6:
            out[apt].append(c)
    return out


def _alerts(row: Row, normal: Decimal | None, unit: str) -> list[str]:
    out = []
    r = row.reading
    if r is None:
        return out
    if r.reading is None:
        out.append("Falta el número de la lectura")
    if row.consumption is not None and row.consumption < 0:
        out.append(f"La lectura es menor que la anterior ({fmt_qty(row.previous)})")
    elif row.consumption is not None and normal and row.consumption > normal * ALERT_FACTOR:
        out.append(f"Consumo muy alto: {fmt_qty(row.consumption)} {unit}, lo normal son unos {fmt_qty(normal)}")
    return out


async def round_view(session: AsyncSession, res: Residential, rnd: GasRound) -> RoundView:
    apts = (await session.execute(
        select(Apartment.id, Apartment.number).where(Apartment.residential_id == res.id)
        .order_by(Apartment.number))).all()
    holders = dict((await session.execute(
        select(ApartmentResident.apartment_id, Resident.full_name)
        .join(Resident, Resident.id == ApartmentResident.resident_id)
        .where(ApartmentResident.residential_id == res.id, ApartmentResident.end_date.is_(None),
               ApartmentResident.is_billing_responsible.is_(True)))).all())
    readings = {r.apartment_id: r for r in (await session.scalars(select(GasReading).where(
        GasReading.round_id == rnd.id))).all()}
    history = await _history(session, res.id, rnd.period)
    # La lectura anterior de los que aún no tienen lectura este mes, en una sola consulta.
    last: dict[uuid.UUID, Decimal] = {}
    for apt_id, value in (await session.execute(
            select(GasReading.apartment_id, GasReading.reading).join(GasRound, GasRound.id == GasReading.round_id)
            .where(GasReading.residential_id == res.id, GasRound.period < rnd.period,
                   GasReading.reading.is_not(None)).order_by(GasRound.period))).all():
        last[apt_id] = Decimal(value)

    rows = []
    for apt_id, number in apts:
        r = readings.get(apt_id)
        prev = Decimal(r.previous_reading) if r is not None and r.previous_reading is not None else (
            None if r is not None else last.get(apt_id))
        qty = consumption(r) if r is not None else None
        amount = r.amount_cents if r is not None and r.invoice_id else amount_for(qty, rnd.price_cents)
        row = Row(apt_id, number, holders.get(apt_id), r, prev, qty, amount)
        hist = history.get(apt_id) or []
        normal = sum(hist, Decimal(0)) / len(hist) if hist else None
        row.alerts = _alerts(row, normal, rnd.unit)
        rows.append(row)
    return RoundView(rnd, rows)


# ─── cobrar y avisar ────────────────────────────────────────────────────


@dataclass
class BillResult:
    billed: int = 0
    total_cents: int = 0
    skipped: list[str] = field(default_factory=list)


async def bill_round(session: AsyncSession, *, res: Residential, actor_id: uuid.UUID, round_id: uuid.UUID,
                     today: date) -> BillResult:
    """Crea el cargo del gas de cada lectura lista. Las que tienen alertas o les falta algo esperan."""
    rnd = await session.get(GasRound, round_id)
    if rnd is None or rnd.residential_id != res.id:
        raise GasError("Mes no encontrado.")
    if rnd.price_cents <= 0:
        raise GasError("Pon el precio por unidad antes de cobrar.")
    view = await round_view(session, res, rnd)
    cfg = gas_config(res)
    out = BillResult()
    due = today + timedelta(days=cfg.due_days)
    for row in view.rows:
        if row.state == "ready" and row.amount_cents:
            inv = await add_charge(
                session, residential_id=res.id, actor_id=actor_id, apartment_id=row.apartment_id,
                concept=f"Gas {month_name(rnd.period)}: {fmt_qty(row.consumption)} {rnd.unit}",
                amount_cents=row.amount_cents, due_date=due, today=today, dedupe_key=f"gas:{row.reading.id}")
            row.reading.invoice_id, row.reading.amount_cents = inv.id, row.amount_cents
            out.billed += 1
            out.total_cents += row.amount_cents
        elif row.state in ("alert", "no_number"):
            out.skipped.append(f"{row.number}: {row.alerts[0]}")
    if out.billed:
        rnd.status, rnd.billed_at = "billed", datetime.now(UTC)
    await session.flush()
    await audit(session, action="gas.bill", entity_type="gas_round", entity_id=rnd.id, residential_id=res.id,
                actor_user_id=actor_id, after={"billed": out.billed, "total_cents": out.total_cents})
    return out


NOTICE_TEXT = (
    "Hola, {nombre}. Esta es la lectura del gas de {gas_mes} del apartamento {apartamento}:\n\n"
    "Lectura anterior: {gas_anterior}\n"
    "Lectura actual: {gas_lectura}\n"
    "Consumo: {gas_consumo}\n"
    "Monto: {gas_monto}, vence el {gas_vence}\n\n"
    "Tu saldo pendiente total es {saldo}.\n{como_pagar}"
)


async def notice_values(session: AsyncSession, res: Residential, rnd: GasRound) -> dict[uuid.UUID, dict[str, str]]:
    out = {}
    for r in (await session.scalars(select(GasReading).where(GasReading.round_id == rnd.id,
                                                             GasReading.invoice_id.is_not(None)))).all():
        inv = await session.get(Invoice, r.invoice_id)
        out[r.apartment_id] = {
            "gas_mes": month_name(rnd.period),
            "gas_anterior": f"{fmt_qty(r.previous_reading)} {rnd.unit}",
            "gas_lectura": f"{fmt_qty(r.reading)} {rnd.unit}",
            "gas_consumo": f"{fmt_qty(consumption(r))} {rnd.unit}",
            "gas_monto": format_money(r.amount_cents or 0, res.currency),
            "gas_vence": format_date(inv.due_date) if inv else "—",
        }
    return out


async def send_notice(session: AsyncSession, *, res: Residential, actor_id: uuid.UUID, round_id: uuid.UUID,
                      body: str, today: date) -> Campaign:
    rnd = await session.get(GasRound, round_id)
    if rnd is None or rnd.residential_id != res.id:
        raise GasError("Mes no encontrado.")
    extra = await notice_values(session, res, rnd)
    if not extra:
        raise GasError("Todavía no hay lecturas cobradas este mes.")
    try:
        camp = await create_send(session, residential_id=res.id, actor_id=actor_id,
                                 name=f"Gas {month_name(rnd.period)}",
                                 audience=Audience("apartments", apartment_ids=[a.hex for a in extra]),
                                 body=body, purpose="billing", today=today, extra=extra)
    except CommunicationError as e:
        raise GasError(str(e)) from e
    rnd.notice_campaign_id = camp.id
    await session.flush()
    return camp


# ─── consultas por apartamento ──────────────────────────────────────────


@dataclass
class HistoryItem:
    period: date
    unit: str
    reading: GasReading
    consumption: Decimal | None
    amount_cents: int | None


async def apartment_history(session: AsyncSession, residential_id: uuid.UUID, apartment_id: uuid.UUID,
                            limit: int = 12) -> list[HistoryItem]:
    rows = (await session.execute(
        select(GasReading, GasRound).join(GasRound, GasRound.id == GasReading.round_id)
        .where(GasReading.residential_id == residential_id, GasReading.apartment_id == apartment_id)
        .order_by(GasRound.period.desc()).limit(limit))).all()
    out = []
    for r, rnd in rows:
        qty = consumption(r)
        out.append(HistoryItem(rnd.period, rnd.unit, r, qty,
                               r.amount_cents if r.invoice_id else amount_for(qty, rnd.price_cents)))
    return out


async def photo_of(session: AsyncSession, residential_id: uuid.UUID, document_id: uuid.UUID) -> Document:
    """La foto solo se sirve si es la de una lectura de este residencial."""
    doc = await session.get(Document, document_id)
    used = await session.scalar(select(GasReading.id).where(GasReading.residential_id == residential_id,
                                                            GasReading.photo_document_id == document_id).limit(1))
    if doc is None or doc.residential_id != residential_id or used is None:
        raise GasError("Foto no encontrada.")
    return doc


async def resident_summary(session: AsyncSession, res: Residential, apartment_ids: list[uuid.UUID]) -> str:
    """Texto para el chatbot: la última lectura de cada apartamento del residente."""
    parts = []
    for apt_id in apartment_ids:
        apt = await session.get(Apartment, apt_id)
        hist = await apartment_history(session, res.id, apt_id, limit=1)
        if not hist:
            continue
        h = hist[0]
        lines = [f"*Gas de {apt.number}, {month_name(h.period)}*"]
        if h.reading.reading is None:
            lines.append("La lectura de este mes aún se está revisando.")
        else:
            lines.append(f"Lectura: {fmt_qty(h.reading.reading)} {h.unit}"
                         + (f" (anterior {fmt_qty(h.reading.previous_reading)})"
                            if h.reading.previous_reading is not None else ""))
            if h.consumption is not None:
                lines.append(f"Consumo: {fmt_qty(h.consumption)} {h.unit}")
            if h.reading.invoice_id and h.amount_cents:
                lines.append(f"Monto: {format_money(h.amount_cents, res.currency)}")
            elif h.amount_cents:
                lines.append(f"Monto estimado: {format_money(h.amount_cents, res.currency)} (aún no cobrado)")
        parts.append("\n".join(lines))
    if not parts:
        return "Todavía no hay lecturas de gas de tu apartamento."
    return "\n\n".join(parts)
