"""Residentes y su vínculo con los apartamentos.

Un residente puede estar en varios apartamentos y un apartamento puede tener
varios residentes. Cada vínculo guarda la relación (propietario, inquilino,
familiar autorizado) y tres permisos que decide el administrador:

- ``is_billing_responsible``: responsable del pago (uno por apartamento).
- ``can_view_financials``: puede consultar saldos y cuotas (chatbot y portal).
- ``receives_communications``: recibe avisos y recordatorios.

Al mudarse alguien no se borra el vínculo: se cierra con ``end_date`` y queda
en el historial.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

import phonenumbers
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit, snapshot
from app.db.enums import ApartmentStatus, RecordStatus, ResidentRelation
from app.db.models import (
    Apartment,
    ApartmentResident,
    Building,
    Resident,
    Residential,
    WhatsAppContact,
    WhatsAppConversation,
    WhatsAppMessage,
)
from app.lib import crypto


class ResidentError(Exception):
    """Error de validación mostrado tal cual al usuario."""


RELATION_LABELS = {
    ResidentRelation.OWNER: "Propietario",
    ResidentRelation.TENANT: "Inquilino",
    ResidentRelation.AUTHORIZED_FAMILY: "Familiar autorizado",
}

RESIDENT_FIELDS = [
    "full_name", "phone", "whatsapp_phone", "email", "status", "whatsapp_opt_in",
    "email_opt_in", "marketing_opt_in", "notes",
]
LINK_FIELDS = [
    "relation", "is_primary_contact", "is_billing_responsible", "can_view_financials",
    "receives_communications", "start_date", "end_date",
]
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def normalize_phone(raw: str | None, country: str) -> str | None:
    """'809 555 0100' → '+18095550100'. Acepta también números internacionales con +."""
    raw = _clean(raw)
    if raw is None:
        return None
    try:
        number = phonenumbers.parse(raw, country or "DO")
    except phonenumbers.NumberParseException:
        raise ResidentError(f"El teléfono «{raw}» no es válido.") from None
    if not phonenumbers.is_valid_number(number):
        raise ResidentError(f"El teléfono «{raw}» no es válido. Revisa los dígitos.")
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


def display_phone(e164: str | None) -> str:
    if not e164:
        return "—"
    try:
        n = phonenumbers.parse(e164, None)
        fmt = phonenumbers.PhoneNumberFormat.NATIONAL if n.country_code == 1 else \
            phonenumbers.PhoneNumberFormat.INTERNATIONAL
        return phonenumbers.format_number(n, fmt)
    except phonenumbers.NumberParseException:
        return e164


def mask_document(resident: Resident) -> str | None:
    if not resident.document_id_enc:
        return None
    value = crypto.decrypt(resident.document_id_enc)
    return ("•" * max(len(value) - 4, 0)) + value[-4:]


# ─── residentes ─────────────────────────────────────────────────────────


@dataclass
class ResidentData:
    full_name: str = ""
    document_id: str | None = None  # None = no cambiar; "" = borrar
    phone: str | None = None
    whatsapp_phone: str | None = None
    email: str | None = None
    whatsapp_opt_in: bool = False
    email_opt_in: bool = False
    marketing_opt_in: bool = False
    notes: str | None = None
    same_whatsapp: bool = True  # el WhatsApp es el mismo número que el teléfono


async def save_resident(
    session: AsyncSession,
    *,
    residential_id: uuid.UUID,
    actor_id: uuid.UUID,
    data: ResidentData,
    resident_id: uuid.UUID | None = None,
    opt_in_source: str = "panel",
) -> Resident:
    residential = await session.get(Residential, residential_id)
    name = _clean(data.full_name)
    if not name:
        raise ResidentError("El nombre completo es obligatorio.")
    phone = normalize_phone(data.phone, residential.country)
    whatsapp = phone if data.same_whatsapp else normalize_phone(data.whatsapp_phone, residential.country)
    email = _clean(data.email)
    if email:
        email = email.lower()
        if not _EMAIL_RE.match(email):
            raise ResidentError("El email no es válido.")
    if data.whatsapp_opt_in and not whatsapp:
        raise ResidentError("Para autorizar mensajes de WhatsApp hace falta un número de WhatsApp.")
    if data.email_opt_in and not email:
        raise ResidentError("Para autorizar emails hace falta un email.")
    if whatsapp:
        clash = await session.scalar(
            select(Resident.full_name).where(
                Resident.residential_id == residential_id,
                Resident.whatsapp_phone == whatsapp,
                Resident.id != (resident_id or uuid.uuid4()),
            )
        )
        if clash:
            raise ResidentError(
                f"El WhatsApp {display_phone(whatsapp)} ya está registrado para {clash}. "
                "Cada número de WhatsApp identifica a una sola persona ante el chatbot."
            )

    if resident_id is None:
        r = Resident(residential_id=residential_id, full_name=name)
        session.add(r)
        before = None
    else:
        r = await get_resident(session, residential_id, resident_id)
        before = snapshot(r, RESIDENT_FIELDS)

    r.full_name, r.phone, r.whatsapp_phone, r.email = name, phone, whatsapp, email
    r.notes = _clean(data.notes)
    r.email_opt_in = bool(data.email_opt_in)
    r.marketing_opt_in = bool(data.marketing_opt_in)
    if data.whatsapp_opt_in and not r.whatsapp_opt_in:
        r.whatsapp_opt_in_at = datetime.now(UTC)
        r.whatsapp_opt_in_source = opt_in_source
    r.whatsapp_opt_in = bool(data.whatsapp_opt_in)
    if data.document_id is not None:
        doc = _clean(data.document_id)
        doc_normalized = re.sub(r"[\s\-.]", "", doc).upper() if doc else None
        r.document_id_enc = crypto.encrypt(doc_normalized) if doc_normalized else None
        r.document_id_hash = crypto.keyed_hash(doc_normalized) if doc_normalized else None
    await session.flush()

    after = snapshot(r, RESIDENT_FIELDS)
    if before is None:
        await audit(session, action="resident.create", entity_type="resident", entity_id=r.id,
                    residential_id=residential_id, actor_user_id=actor_id, after=after)
    elif before != after or data.document_id is not None:
        await audit(session, action="resident.update", entity_type="resident", entity_id=r.id,
                    residential_id=residential_id, actor_user_id=actor_id, before=before, after=after)
    return r


async def get_resident(session: AsyncSession, residential_id: uuid.UUID, resident_id: uuid.UUID) -> Resident:
    r = await session.get(Resident, resident_id)
    if r is None or r.residential_id != residential_id:
        raise ResidentError("Residente no encontrado.")
    return r


async def set_resident_status(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
    resident_id: uuid.UUID, active: bool, today: date,
) -> None:
    """Desactivar cierra también sus vínculos con apartamentos (se conserva el historial)."""
    r = await get_resident(session, residential_id, resident_id)
    new = RecordStatus.ACTIVE if active else RecordStatus.INACTIVE
    if r.status == new:
        return
    r.status = new
    if not active:
        for link in await _active_links(session, resident_id=r.id):
            await _close_link(session, link, today)
    await audit(session, action="resident.activate" if active else "resident.deactivate",
                entity_type="resident", entity_id=r.id, residential_id=residential_id,
                actor_user_id=actor_id)


# ─── vínculos con apartamentos ──────────────────────────────────────────


@dataclass
class LinkData:
    relation: str = ResidentRelation.OWNER.value
    is_primary_contact: bool = False
    is_billing_responsible: bool = False
    can_view_financials: bool = False
    receives_communications: bool = True
    start_date: date | None = None


async def _active_links(session, *, apartment_id=None, resident_id=None) -> list[ApartmentResident]:
    q = select(ApartmentResident).where(ApartmentResident.end_date.is_(None))
    if apartment_id:
        q = q.where(ApartmentResident.apartment_id == apartment_id)
    if resident_id:
        q = q.where(ApartmentResident.resident_id == resident_id)
    return list((await session.scalars(q)).all())


async def _close_link(session, link: ApartmentResident, today: date) -> None:
    link.end_date = max(today, link.start_date)
    link.is_billing_responsible = False
    link.is_primary_contact = False


async def link_resident(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
    apartment_id: uuid.UUID, resident_id: uuid.UUID, data: LinkData, today: date,
) -> ApartmentResident:
    apt = await session.get(Apartment, apartment_id)
    if apt is None or apt.residential_id != residential_id:
        raise ResidentError("Apartamento no encontrado.")
    r = await get_resident(session, residential_id, resident_id)
    if r.status != RecordStatus.ACTIVE:
        raise ResidentError("El residente está inactivo. Actívalo antes de vincularlo.")
    try:
        relation = ResidentRelation(data.relation)
    except ValueError:
        raise ResidentError("Relación no válida.") from None

    link = await session.scalar(
        select(ApartmentResident).where(
            ApartmentResident.apartment_id == apt.id, ApartmentResident.resident_id == r.id
        )
    )
    if link is not None and link.end_date is None:
        raise ResidentError(f"{r.full_name} ya está vinculado a {apt.number}.")
    if link is None:
        link = ApartmentResident(residential_id=residential_id, apartment_id=apt.id,
                                 resident_id=r.id, relation=relation)
        session.add(link)
    # Un vínculo anterior cerrado se reabre (la tabla admite un vínculo por pareja).
    link.relation = relation
    link.start_date = data.start_date or today
    link.end_date = None
    current = [x for x in await _active_links(session, apartment_id=apt.id) if x is not link]
    await _apply_flags(link, data, current)
    if apt.status == ApartmentStatus.AVAILABLE:
        apt.status = ApartmentStatus.OCCUPIED
    await session.flush()
    await audit(session, action="apartment_resident.link", entity_type="apartment", entity_id=apt.id,
                residential_id=residential_id, actor_user_id=actor_id,
                after={"resident_id": r.id, "resident": r.full_name, **snapshot(link, LINK_FIELDS)})
    return link


async def update_link(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
    link_id: uuid.UUID, data: LinkData,
) -> ApartmentResident:
    link = await session.get(ApartmentResident, link_id)
    if link is None or link.residential_id != residential_id or link.end_date is not None:
        raise ResidentError("Vínculo no encontrado.")
    before = snapshot(link, LINK_FIELDS)
    try:
        link.relation = ResidentRelation(data.relation)
    except ValueError:
        raise ResidentError("Relación no válida.") from None
    current = [x for x in await _active_links(session, apartment_id=link.apartment_id) if x is not link]
    await _apply_flags(link, data, current)
    after = snapshot(link, LINK_FIELDS)
    if before != after:
        await audit(session, action="apartment_resident.update", entity_type="apartment",
                    entity_id=link.apartment_id, residential_id=residential_id,
                    actor_user_id=actor_id, before=before, after=after)
    return link


async def _apply_flags(link: ApartmentResident, data: LinkData, others: list[ApartmentResident]) -> None:
    link.can_view_financials = bool(data.can_view_financials or data.is_billing_responsible)
    link.receives_communications = bool(data.receives_communications)
    link.is_billing_responsible = bool(data.is_billing_responsible)
    link.is_primary_contact = bool(data.is_primary_contact)
    # Solo un responsable de pago y un contacto principal por apartamento.
    for other in others:
        if link.is_billing_responsible:
            other.is_billing_responsible = False
        if link.is_primary_contact:
            other.is_primary_contact = False


async def end_link(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
    link_id: uuid.UUID, today: date,
) -> None:
    link = await session.get(ApartmentResident, link_id)
    if link is None or link.residential_id != residential_id or link.end_date is not None:
        raise ResidentError("Vínculo no encontrado.")
    before = snapshot(link, LINK_FIELDS)
    await _close_link(session, link, today)
    await audit(session, action="apartment_resident.end", entity_type="apartment",
                entity_id=link.apartment_id, residential_id=residential_id, actor_user_id=actor_id,
                before=before, after=snapshot(link, LINK_FIELDS))


# ─── consultas para las pantallas ───────────────────────────────────────


@dataclass
class LinkView:
    id: uuid.UUID
    apartment_id: uuid.UUID
    apartment: str
    building: str
    building_id: uuid.UUID
    resident_id: uuid.UUID
    resident: str
    phone: str | None
    relation: ResidentRelation
    is_primary_contact: bool
    is_billing_responsible: bool
    can_view_financials: bool
    receives_communications: bool
    start_date: date
    end_date: date | None


async def links(
    session: AsyncSession, residential_id: uuid.UUID, *, apartment_id: uuid.UUID | None = None,
    resident_id: uuid.UUID | None = None, include_past: bool = True,
) -> list[LinkView]:
    q = (
        select(ApartmentResident, Apartment.number, Building.code, Building.id, Resident.full_name,
               Resident.whatsapp_phone, Resident.phone)
        .join(Apartment, Apartment.id == ApartmentResident.apartment_id)
        .join(Building, Building.id == Apartment.building_id)
        .join(Resident, Resident.id == ApartmentResident.resident_id)
        .where(ApartmentResident.residential_id == residential_id)
        .order_by(ApartmentResident.end_date.is_not(None), ApartmentResident.is_primary_contact.desc(),
                  Resident.full_name)
    )
    if apartment_id:
        q = q.where(ApartmentResident.apartment_id == apartment_id)
    if resident_id:
        q = q.where(ApartmentResident.resident_id == resident_id)
    if not include_past:
        q = q.where(ApartmentResident.end_date.is_(None))
    return [
        LinkView(link.id, link.apartment_id, number, code, building_id, link.resident_id, name,
                 wa or phone,
                 link.relation, link.is_primary_contact, link.is_billing_responsible,
                 link.can_view_financials, link.receives_communications, link.start_date, link.end_date)
        for link, number, code, building_id, name, wa, phone in (await session.execute(q)).all()
    ]


@dataclass
class ResidentFilters:
    search: str = ""
    relation: str | None = None
    building_id: str | None = None
    status: str | None = RecordStatus.ACTIVE.value


@dataclass
class ResidentRow:
    id: uuid.UUID
    full_name: str
    phone: str | None
    email: str | None
    status: RecordStatus
    apartments: list[str] = field(default_factory=list)
    relations: set[ResidentRelation] = field(default_factory=set)
    can_view_financials: bool = False
    whatsapp_opt_in: bool = False


async def list_residents(
    session: AsyncSession, residential_id: uuid.UUID, filters: ResidentFilters
) -> list[ResidentRow]:
    q = select(Resident).where(Resident.residential_id == residential_id).order_by(Resident.full_name)
    if filters.status:
        q = q.where(Resident.status == RecordStatus(filters.status))
    residents = (await session.scalars(q)).all()
    by_resident: dict[uuid.UUID, list[LinkView]] = {}
    for lv in await links(session, residential_id, include_past=False):
        by_resident.setdefault(lv.resident_id, []).append(lv)

    term = (filters.search or "").strip().lower()
    digits = re.sub(r"\D", "", term)
    rows = []
    for r in residents:
        lvs = by_resident.get(r.id, [])
        if filters.relation and not any(lv.relation.value == filters.relation for lv in lvs):
            continue
        if filters.building_id and not any(str(lv.building_id) == str(filters.building_id) for lv in lvs):
            continue
        if term:
            haystack = " ".join([r.full_name, r.email or "", *(lv.apartment for lv in lvs)]).lower()
            phones = re.sub(r"\D", "", f"{r.phone or ''} {r.whatsapp_phone or ''}")
            if term not in haystack and not (len(digits) >= 4 and digits in phones):
                continue
        rows.append(ResidentRow(
            r.id, r.full_name, r.whatsapp_phone or r.phone, r.email, r.status,
            [lv.apartment for lv in lvs], {lv.relation for lv in lvs},
            any(lv.can_view_financials for lv in lvs), r.whatsapp_opt_in,
        ))
    return rows


async def find_by_document(session: AsyncSession, residential_id: uuid.UUID, document: str) -> Resident | None:
    normalized = re.sub(r"[\s\-.]", "", document).upper()
    return await session.scalar(select(Resident).where(
        Resident.residential_id == residential_id,
        Resident.document_id_hash == crypto.keyed_hash(normalized)))


@dataclass
class ConversationSummary:
    id: uuid.UUID
    last_message_at: datetime
    messages: int
    last_text: str | None


async def conversations_for(
    session: AsyncSession, residential_id: uuid.UUID, resident_id: uuid.UUID
) -> list[ConversationSummary]:
    out = []
    for conv in (
        await session.scalars(
            select(WhatsAppConversation)
            .join(WhatsAppContact, WhatsAppContact.id == WhatsAppConversation.contact_id)
            .where(WhatsAppConversation.residential_id == residential_id,
                   WhatsAppContact.resident_id == resident_id)
            .order_by(WhatsAppConversation.last_message_at.desc())
        )
    ).all():
        count = await session.scalar(select(func.count()).where(WhatsAppMessage.conversation_id == conv.id))
        last = await session.scalar(
            select(WhatsAppMessage.body).where(WhatsAppMessage.conversation_id == conv.id)
            .order_by(WhatsAppMessage.created_at.desc()).limit(1))
        out.append(ConversationSummary(conv.id, conv.last_message_at, count or 0, last))
    return out


async def resident_options(session: AsyncSession, residential_id: uuid.UUID) -> dict[str, str]:
    """Residentes activos para elegir en un desplegable: id → 'Nombre (A-101, B-203)'."""
    apts: dict[uuid.UUID, list[str]] = {}
    for lv in await links(session, residential_id, include_past=False):
        apts.setdefault(lv.resident_id, []).append(lv.apartment)
    out = {}
    for r in (await session.scalars(select(Resident).where(
            Resident.residential_id == residential_id, Resident.status == RecordStatus.ACTIVE)
            .order_by(Resident.full_name))).all():
        where = f" ({', '.join(apts[r.id])})" if r.id in apts else ""
        out[r.id.hex] = f"{r.full_name}{where}"
    return out
