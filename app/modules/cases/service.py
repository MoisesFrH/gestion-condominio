"""Casos: averías e incidencias reportadas por los residentes (por WhatsApp o a mano).

Cada caso tiene un número correlativo por residencial (C-0042), un tipo, una severidad y un
plazo de respuesta. El plazo sale de la severidad, y la severidad del tipo de avería (configurable
por residencial). El conteo empieza al abrir el caso y se detiene con la primera respuesta al
residente o al pasar el caso a «En proceso».
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.db.enums import ActorType, DocumentKind, TicketPriority, TicketStatus
from app.db.models import (
    Apartment,
    Building,
    Document,
    Resident,
    Residential,
    SupportTicket,
    TicketEvent,
    User,
)
from app.lib import storage


class CaseError(Exception):
    pass


SEVERITY_LABELS = {
    TicketPriority.URGENT: "Urgente",
    TicketPriority.HIGH: "Alta",
    TicketPriority.NORMAL: "Media",
    TicketPriority.LOW: "Baja",
}
SEVERITY_ORDER = [TicketPriority.URGENT, TicketPriority.HIGH, TicketPriority.NORMAL, TicketPriority.LOW]
DEFAULT_SLA_HOURS = {"urgent": 4, "high": 24, "normal": 72, "low": 168}

STATUS_LABELS = {
    TicketStatus.OPEN: "Abierto",
    TicketStatus.IN_PROGRESS: "En proceso",
    TicketStatus.RESOLVED: "Resuelto",
    TicketStatus.CLOSED: "Cerrado",
}
ACTIVE = (TicketStatus.OPEN, TicketStatus.IN_PROGRESS)

# Tipos de avería por defecto: (clave, nombre que ve el residente, severidad). El nombre cabe en
# el desplegable de WhatsApp (máx. 30 caracteres).
DEFAULT_TYPES: list[tuple[str, str, str]] = [
    ("agua", "Fuga de agua o inundación", "urgent"),
    ("electricidad", "Sin luz o falla eléctrica", "urgent"),
    ("seguridad", "Seguridad, portón o acceso", "high"),
    ("ascensor", "Ascensor", "high"),
    ("plomeria", "Plomería, desagüe o baño", "normal"),
    ("areas_comunes", "Áreas comunes o parqueo", "normal"),
    ("limpieza", "Limpieza o basura", "low"),
    ("ruido", "Ruido o convivencia", "low"),
    ("otro", "Otro", "normal"),
]
# Tipo interno para los comprobantes que el residente envía desde «Hacer un pago».
RECEIPT_TYPE = ("comprobante", "Comprobante de pago", "normal")
# Tareas internas de la administración (comprar materiales, contratar un suplidor…): no vienen de un residente.
INTERNAL_TYPE = ("interna", "Tarea interna", "normal")

CHANNEL_LABELS = {"whatsapp": "WhatsApp", "simulator": "Simulador", "manual": "Registrado por la administración",
                  "internal": "Tarea interna de la administración"}


def case_code(number: int) -> str:
    return f"C-{number:04d}"


# ─── configuración ──────────────────────────────────────────────────────


@dataclass
class CaseType:
    key: str
    name: str
    severity: str  # urgent | high | normal | low
    active: bool = True


@dataclass
class CaseConfig:
    types: list[CaseType]
    sla_hours: dict[str, int]

    def type(self, key: str | None) -> CaseType | None:
        if key == RECEIPT_TYPE[0]:
            return CaseType(*RECEIPT_TYPE)
        if key == INTERNAL_TYPE[0]:
            return CaseType(*INTERNAL_TYPE)
        return next((t for t in self.types if t.key == key), None)

    @property
    def active_types(self) -> list[CaseType]:
        return [t for t in self.types if t.active]


def case_config(res: Residential) -> CaseConfig:
    raw = (res.settings or {}).get("cases") or {}
    types = [CaseType(t["key"], t["name"], t["severity"], t.get("active", True)) for t in raw.get("types", [])]
    if not types:
        types = [CaseType(k, n, s) for k, n, s in DEFAULT_TYPES]
    sla = {**DEFAULT_SLA_HOURS, **{k: int(v) for k, v in (raw.get("sla_hours") or {}).items()}}
    return CaseConfig(types, sla)


async def save_case_config(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                           types: list[CaseType], sla_hours: dict[str, int]) -> None:
    res = await session.get(Residential, residential_id)
    names = [t.name.strip() for t in types if t.name.strip()]
    if len(set(n.lower() for n in names)) != len(names):
        raise CaseError("Hay dos tipos de avería con el mismo nombre.")
    if any(len(n) > 30 for n in names):
        raise CaseError("El nombre de un tipo no puede pasar de 30 caracteres (límite de WhatsApp).")
    if not any(t.active for t in types):
        raise CaseError("Deja al menos un tipo de avería activo.")
    for key, hours in sla_hours.items():
        if key not in DEFAULT_SLA_HOURS or not 1 <= int(hours) <= 24 * 60:
            raise CaseError("Los plazos deben estar entre 1 hora y 60 días.")
    before = (res.settings or {}).get("cases")
    settings = dict(res.settings or {})
    settings["cases"] = {
        "types": [{"key": t.key, "name": t.name.strip(), "severity": t.severity, "active": t.active}
                  for t in types if t.name.strip()],
        "sla_hours": {k: int(v) for k, v in sla_hours.items()},
    }
    res.settings = settings  # reasignar: JSON no detecta cambios internos
    await audit(session, action="cases.config", entity_type="residential", entity_id=res.id,
                residential_id=res.id, actor_user_id=actor_id, before=before, after=settings["cases"])


def new_type_key(name: str, existing: set[str]) -> str:
    import unicodedata

    base = unicodedata.normalize("NFKD", name.lower()).encode("ascii", "ignore").decode()
    base = "".join(c if c.isalnum() else "_" for c in base).strip("_")[:30] or "tipo"
    key, n = base, 2
    while key in existing or key in (RECEIPT_TYPE[0], INTERNAL_TYPE[0]):
        key, n = f"{base}_{n}", n + 1
    return key


# ─── plazos ─────────────────────────────────────────────────────────────


def now_utc() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime | None) -> datetime | None:
    """SQLite devuelve fechas sin zona: se interpretan como UTC."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _duration(delta: timedelta) -> str:
    minutes = max(0, int(delta.total_seconds() // 60))
    days, rem = divmod(minutes, 24 * 60)
    hours, mins = divmod(rem, 60)
    if days:
        return f"{days} d {hours} h" if hours else f"{days} d"
    if hours:
        return f"{hours} h {mins} min" if mins and hours < 10 else f"{hours} h"
    return f"{mins} min"


def format_when(dt: datetime, tz: str, now: datetime) -> str:
    """«hoy a las 3:30 p. m.», «mañana a las 9:00 a. m.», «el 28/11 a las 10:00 a. m.»."""
    local, today = _aware(dt).astimezone(ZoneInfo(tz)), _aware(now).astimezone(ZoneInfo(tz)).date()
    hour = local.hour % 12 or 12
    clock = f"{hour}:{local.minute:02d} {'a. m.' if local.hour < 12 else 'p. m.'}"
    if local.date() == today:
        return f"hoy a las {clock}"
    if local.date() == today + timedelta(days=1):
        return f"mañana a las {clock}"
    return f"el {local.day:02d}/{local.month:02d} a las {clock}"


def _sentence(text: str) -> str:
    """Cierra la frase con punto sin duplicarlo («… 3:30 p. m.»)."""
    return text if text.endswith(".") else text + "."


@dataclass
class SlaState:
    kind: str  # pending | overdue | met | late | none
    label: str  # texto corto para listas
    detail: str  # texto largo para la ficha


def sla_state(case: SupportTicket, now: datetime, tz: str) -> SlaState:
    due, answered = _aware(case.response_due_at), _aware(case.first_response_at)
    if due is None:
        return SlaState("none", "Sin plazo", "Este caso no tiene plazo de respuesta.")
    if answered is not None:
        if answered <= due:
            return SlaState("met", "Respondido a tiempo", f"Se respondió {format_when(answered, tz, now)}, "
                                                          "dentro del plazo.")
        return SlaState("late", "Respondido tarde", f"Se respondió {format_when(answered, tz, now)}, "
                                                    f"{_duration(answered - due)} después del plazo.")
    if case.status not in ACTIVE:
        return SlaState("met", "Cerrado", "El caso se cerró sin respuesta registrada.")
    now = _aware(now)
    if now <= due:
        return SlaState("pending", f"Quedan {_duration(due - now)}",
                        _sentence(f"Hay que responder antes de {format_when(due, tz, now)}"))
    return SlaState("overdue", f"Vencido hace {_duration(now - due)}",
                    _sentence(f"El plazo venció {format_when(due, tz, now)}"))


# ─── apertura ───────────────────────────────────────────────────────────


@dataclass
class Photo:
    file_name: str
    content: bytes


async def open_case(
    session: AsyncSession, *, residential: Residential, category: str, description: str | None,
    location: str | None = None, resident_id: uuid.UUID | None = None, apartment_id: uuid.UUID | None = None,
    photos: list[Photo] | None = None, channel: str = "manual", conversation_id: uuid.UUID | None = None,
    actor_user_id: uuid.UUID | None = None, now: datetime | None = None,
) -> SupportTicket:
    cfg = case_config(residential)
    ctype = cfg.type(category)
    if ctype is None:
        raise CaseError("Tipo de avería no válido.")
    description = (description or "").strip()
    if not description and category != RECEIPT_TYPE[0]:
        raise CaseError("Describe brevemente el problema.")
    now = now or now_utc()
    severity = TicketPriority(ctype.severity)
    rid = residential.id

    photo_ids: list[str] = []
    for p in photos or []:
        try:
            stored = storage.save(rid, p.file_name, p.content)
        except storage.StorageError as e:
            raise CaseError(str(e)) from None
        doc = Document(residential_id=rid, kind=DocumentKind.OTHER, storage_key=stored.key,
                       file_name=p.file_name[:255], mime_type=stored.mime, size_bytes=stored.size,
                       sha256=stored.sha256, uploaded_by_id=actor_user_id)
        session.add(doc)
        await session.flush()
        photo_ids.append(str(doc.id))

    subject = ctype.name + (f" · {location.strip()}" if location and location.strip() else "")
    for attempt in range(3):  # el número correlativo puede chocar si dos casos llegan a la vez
        number = int(await session.scalar(
            select(func.coalesce(func.max(SupportTicket.number), 0)).where(SupportTicket.residential_id == rid)
        )) + 1
        case = SupportTicket(
            residential_id=rid, number=number, subject=subject[:200], description=description or None,
            category=ctype.key, category_name=ctype.name, location=(location or "").strip()[:200] or None,
            channel=channel, priority=severity, status=TicketStatus.OPEN, resident_id=resident_id,
            apartment_id=apartment_id, conversation_id=conversation_id, photo_document_ids=photo_ids or None,
            response_due_at=now + timedelta(hours=cfg.sla_hours[severity.value]),
        )
        try:
            async with session.begin_nested():
                session.add(case)
                await session.flush()
            break
        except IntegrityError:
            if attempt == 2:
                raise
    session.add(TicketEvent(created_at=now_utc(), residential_id=rid, ticket_id=case.id, kind="created", actor_user_id=actor_user_id,
                            body=description or None,
                            data={"channel": channel, "severity": severity.value, "photos": len(photo_ids)}))
    await audit(session, action="case.create", entity_type="case", entity_id=case.id, residential_id=rid,
                actor_user_id=actor_user_id, actor_type=ActorType.USER if actor_user_id else ActorType.BOT,
                after={"number": case_code(number), "type": ctype.name, "severity": severity.value,
                       "channel": channel})
    return case


# ─── consulta ───────────────────────────────────────────────────────────


@dataclass
class CaseFilters:
    view: str = "active"  # active | all | done
    severity: str | None = None
    category: str | None = None
    search: str = ""
    origin: str | None = None  # residents | internal


@dataclass
class CaseRow:
    case: SupportTicket
    apartment: str | None
    resident: str | None
    sla: SlaState


async def list_cases(session: AsyncSession, res: Residential, f: CaseFilters, now: datetime) -> list[CaseRow]:
    q = (
        select(SupportTicket, Apartment.number, Resident.full_name)
        .outerjoin(Apartment, (Apartment.id == SupportTicket.apartment_id))
        .outerjoin(Resident, (Resident.id == SupportTicket.resident_id))
        .where(SupportTicket.residential_id == res.id, SupportTicket.number > 0)
    )
    if f.view == "active":
        q = q.where(SupportTicket.status.in_(ACTIVE))
    elif f.view == "done":
        q = q.where(SupportTicket.status.not_in(ACTIVE))
    if f.severity:
        q = q.where(SupportTicket.priority == TicketPriority(f.severity))
    if f.category:
        q = q.where(SupportTicket.category == f.category)
    if f.origin == "internal":
        q = q.where(SupportTicket.channel == "internal")
    elif f.origin == "residents":
        q = q.where(SupportTicket.channel != "internal")
    term = f.search.strip()
    if term:
        like = f"%{term}%"
        digits = "".join(c for c in term if c.isdigit())
        conds = [Apartment.number.ilike(like), Resident.full_name.ilike(like), SupportTicket.subject.ilike(like)]
        if digits:
            conds.append(SupportTicket.number == int(digits))
        q = q.where(or_(*conds))
    rows = [CaseRow(c, apt, name, sla_state(c, now, res.timezone)) for c, apt, name in (await session.execute(q))]
    # Primero lo que hay que atender: vencidos, luego por plazo; los cerrados al final, más recientes antes.
    rank = {"overdue": 0, "pending": 1}

    def key(r: CaseRow):
        if r.case.status in ACTIVE and r.sla.kind in rank:
            return (rank[r.sla.kind], _aware(r.case.response_due_at).timestamp())
        return (2, -_aware(r.case.created_at).timestamp() if r.case.created_at else 0)

    return sorted(rows, key=key)


@dataclass
class CaseCounts:
    active: int = 0
    unanswered: int = 0
    overdue: int = 0
    resolved_month: int = 0


async def case_counts(session: AsyncSession, res: Residential, now: datetime) -> CaseCounts:
    out = CaseCounts()
    month_start = _aware(now).astimezone(ZoneInfo(res.timezone)).replace(day=1, hour=0, minute=0, second=0,
                                                                          microsecond=0)
    for c in (await session.scalars(select(SupportTicket).where(
            SupportTicket.residential_id == res.id, SupportTicket.number > 0))).all():
        if c.status in ACTIVE:
            out.active += 1
            if c.first_response_at is None:
                out.unanswered += 1
                if c.response_due_at and _aware(c.response_due_at) < _aware(now):
                    out.overdue += 1
        elif c.resolved_at and _aware(c.resolved_at) >= month_start:
            out.resolved_month += 1
    return out


@dataclass
class CaseDetail:
    case: SupportTicket
    apartment: Apartment | None
    building: Building | None
    resident: Resident | None
    assigned_name: str | None
    events: list[tuple[TicketEvent, str | None]] = field(default_factory=list)  # (evento, autor)
    photos: list[Document] = field(default_factory=list)


async def get_case(session: AsyncSession, residential_id: uuid.UUID, case_id: uuid.UUID) -> CaseDetail:
    case = await session.get(SupportTicket, case_id)
    if case is None or case.residential_id != residential_id or not case.number:
        raise CaseError("Caso no encontrado.")
    apt = await session.get(Apartment, case.apartment_id) if case.apartment_id else None
    building = await session.get(Building, apt.building_id) if apt else None
    resident = await session.get(Resident, case.resident_id) if case.resident_id else None
    assigned = await session.get(User, case.assigned_to_id) if case.assigned_to_id else None
    events = [
        (e, name) for e, name in (await session.execute(
            select(TicketEvent, User.name).outerjoin(User, User.id == TicketEvent.actor_user_id)
            .where(TicketEvent.residential_id == residential_id, TicketEvent.ticket_id == case.id)
            .order_by(TicketEvent.created_at, TicketEvent.id)
        )).all()
    ]
    photos = []
    for doc_id in case.photo_document_ids or []:
        doc = await session.get(Document, uuid.UUID(doc_id))
        if doc and doc.residential_id == residential_id:
            photos.append(doc)
    return CaseDetail(case, apt, building, resident, assigned.name if assigned else None, events, photos)


async def read_photo(session: AsyncSession, residential_id: uuid.UUID, document_id: uuid.UUID) -> Document:
    doc = await session.get(Document, document_id)
    if doc is None or doc.residential_id != residential_id:
        raise CaseError("Foto no encontrada.")
    return doc


# ─── cambios ────────────────────────────────────────────────────────────


async def _load_active(session: AsyncSession, residential_id: uuid.UUID, case_id: uuid.UUID) -> SupportTicket:
    case = await session.get(SupportTicket, case_id)
    if case is None or case.residential_id != residential_id or not case.number:
        raise CaseError("Caso no encontrado.")
    return case


def _mark_responded(case: SupportTicket, now: datetime) -> None:
    if case.first_response_at is None:
        case.first_response_at = now


async def change_status(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                        case_id: uuid.UUID, status: TicketStatus, now: datetime | None = None) -> SupportTicket:
    now = now or now_utc()
    case = await _load_active(session, residential_id, case_id)
    if case.status == status:
        return case
    before = case.status
    case.status = status
    if status != TicketStatus.OPEN:
        _mark_responded(case, now)  # empezar a atenderlo cuenta como respuesta
    if status in (TicketStatus.RESOLVED, TicketStatus.CLOSED):
        case.resolved_at = case.resolved_at or now
    else:
        case.resolved_at = None
    session.add(TicketEvent(created_at=now_utc(), residential_id=residential_id, ticket_id=case.id, kind="status", actor_user_id=actor_id,
                            data={"from": before.value, "to": status.value}))
    await audit(session, action="case.status", entity_type="case", entity_id=case.id, residential_id=residential_id,
                actor_user_id=actor_id, before={"status": before.value}, after={"status": status.value})
    return case


async def change_severity(session: AsyncSession, *, residential: Residential, actor_id: uuid.UUID,
                          case_id: uuid.UUID, severity: TicketPriority) -> SupportTicket:
    case = await _load_active(session, residential.id, case_id)
    if case.priority == severity:
        return case
    before = case.priority
    case.priority = severity
    if case.first_response_at is None:  # el plazo se recalcula desde la apertura
        hours = case_config(residential).sla_hours[severity.value]
        case.response_due_at = _aware(case.created_at) + timedelta(hours=hours)
    session.add(TicketEvent(created_at=now_utc(), residential_id=residential.id, ticket_id=case.id, kind="priority",
                            actor_user_id=actor_id, data={"from": before.value, "to": severity.value}))
    await audit(session, action="case.severity", entity_type="case", entity_id=case.id,
                residential_id=residential.id, actor_user_id=actor_id,
                before={"severity": before.value}, after={"severity": severity.value})
    return case


async def assign(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, case_id: uuid.UUID,
                 user_id: uuid.UUID | None) -> SupportTicket:
    case = await _load_active(session, residential_id, case_id)
    if case.assigned_to_id == user_id:
        return case
    case.assigned_to_id = user_id
    name = (await session.get(User, user_id)).name if user_id else None
    session.add(TicketEvent(created_at=now_utc(), residential_id=residential_id, ticket_id=case.id, kind="assigned", actor_user_id=actor_id,
                            data={"to": name}))
    await audit(session, action="case.assign", entity_type="case", entity_id=case.id, residential_id=residential_id,
                actor_user_id=actor_id, after={"assigned_to": name})
    return case


async def add_note(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, case_id: uuid.UUID,
                   body: str) -> TicketEvent:
    body = body.strip()
    if not body:
        raise CaseError("Escribe la nota.")
    case = await _load_active(session, residential_id, case_id)
    event = TicketEvent(created_at=now_utc(), residential_id=residential_id, ticket_id=case.id, kind="note", actor_user_id=actor_id,
                        body=body)
    session.add(event)
    return event


async def record_reply(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID | None,
                       case_id: uuid.UUID, body: str, delivered: bool, now: datetime | None = None,
                       kind: str = "reply") -> TicketEvent:
    """Anota un mensaje enviado al residente (respuesta o aviso de cambio). Cuenta como respuesta."""
    now = now or now_utc()
    case = await _load_active(session, residential_id, case_id)
    _mark_responded(case, now)
    event = TicketEvent(created_at=now_utc(), residential_id=residential_id, ticket_id=case.id, kind=kind, actor_user_id=actor_id,
                        body=body, data={"delivered": delivered})
    session.add(event)
    await audit(session, action="case.reply", entity_type="case", entity_id=case.id, residential_id=residential_id,
                actor_user_id=actor_id, after={"delivered": delivered})
    return event


async def record_resident_message(session: AsyncSession, *, residential_id: uuid.UUID, case_id: uuid.UUID,
                                  body: str) -> None:
    session.add(TicketEvent(created_at=now_utc(), residential_id=residential_id, ticket_id=case_id, kind="resident", body=body))


def status_notice(case: SupportTicket, status: TicketStatus) -> str | None:
    """Aviso al residente cuando su caso cambia de estado."""
    code = case_code(case.number)
    return {
        TicketStatus.IN_PROGRESS: f"Tu caso {code} ({case.category_name}) ya está en proceso. "
                                  "Te avisaremos cuando quede resuelto.",
        TicketStatus.RESOLVED: f"Tu caso {code} ({case.category_name}) quedó resuelto. "
                               "Si el problema sigue, escríbenos y lo revisamos de nuevo.",
        TicketStatus.CLOSED: f"Cerramos tu caso {code} ({case.category_name}). Gracias por avisarnos.",
    }.get(status)
