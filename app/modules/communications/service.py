"""Comunicaciones por WhatsApp: plantillas, destinatarios, envío asistido y grupos.

Envío asistido (``channel = "whatsapp_web"``)
-----------------------------------------------
La plataforma prepara cada mensaje con los datos reales del residente y abre
el chat en el WhatsApp Web del administrador con el texto ya escrito; la
persona pulsa «enviar». Se usan los enlaces oficiales de WhatsApp
(``web.whatsapp.com/send?phone=…&text=…``): no se automatiza WhatsApp Web.
Cada envío queda registrado (``campaigns`` + ``campaign_recipients``).

Cuando se conecte la API oficial (``channel = "cloud_api"``), el mismo envío
podrá salir de forma automática sin cambiar plantillas ni destinatarios.

Reglas de privacidad y consentimiento
-------------------------------------
- Solo se incluye a residentes activos, con número de WhatsApp, que autorizan
  mensajes de WhatsApp y que reciben avisos en ese apartamento.
- Los avisos generales (no relacionados con pagos) exigen además el
  consentimiento para avisos generales.
- Un mensaje con datos financieros (saldo, vencido…) solo se prepara para
  quien tiene permiso para consultar las finanzas de ese apartamento.
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.db.enums import (
    CampaignStatus,
    GroupPostStatus,
    RecipientStatus,
    RecordStatus,
    ResidentRelation,
    TemplateCategory,
)
from app.db.models import (
    Apartment,
    ApartmentResident,
    Campaign,
    CampaignRecipient,
    GroupPost,
    MessageTemplate,
    Resident,
    Residential,
    User,
    WhatsAppGroup,
)
from app.lib.dates import format_date
from app.lib.money import format_money
from app.modules.ledger.service import account_states


class CommunicationError(Exception):
    """Error mostrado tal cual al usuario."""


# ─── variables ──────────────────────────────────────────────────────────

VARIABLES: dict[str, str] = {
    "nombre": "Nombre del residente",
    "apartamento": "Apartamento(s)",
    "residencial": "Nombre del residencial",
    "cuota": "Cuota mensual",
    "saldo": "Saldo pendiente total",
    "vencido": "Importe vencido",
    "cuotas_vencidas": "Número de cuotas vencidas",
    "proximo_vencimiento": "Fecha del próximo vencimiento",
    "importe_proximo": "Importe del próximo vencimiento",
    "como_pagar": "Instrucciones de pago",
    "contacto": "Contacto de administración",
}
FINANCIAL_VARIABLES = {"cuota", "saldo", "vencido", "cuotas_vencidas", "proximo_vencimiento", "importe_proximo"}
_VAR_RE = re.compile(r"\{([a-z_]+)\}")


def variables_in(text: str) -> set[str]:
    return set(_VAR_RE.findall(text or ""))


def check_body(body: str, extra: set[str] | frozenset = frozenset()) -> None:
    if not (body or "").strip():
        raise CommunicationError("Escribe el mensaje.")
    unknown = variables_in(body) - set(VARIABLES) - set(extra)
    if unknown:
        raise CommunicationError(
            "Variables desconocidas: " + ", ".join("{" + v + "}" for v in sorted(unknown))
            + ". Usa los botones de variables para insertarlas."
        )
    if len(body) > 4000:
        raise CommunicationError("El mensaje es demasiado largo (máximo 4.000 caracteres).")


def render(body: str, values: dict[str, str]) -> str:
    return _VAR_RE.sub(lambda m: values.get(m.group(1), m.group(0)), body).strip()


def whatsapp_web_url(phone_e164: str, text: str) -> str:
    """Enlace oficial «clic para chatear» de WhatsApp Web, con el texto ya escrito."""
    digits = re.sub(r"\D", "", phone_e164)
    return f"https://web.whatsapp.com/send?phone={digits}&text={quote(text)}"


# ─── plantillas ─────────────────────────────────────────────────────────

PURPOSES = {"billing": "Relacionado con pagos", "general": "Aviso general"}

DEFAULT_TEMPLATES = [
    ("recordatorio", "Recordatorio de pago", "billing",
     "Hola, {nombre}. Te recordamos que la cuota del apartamento {apartamento} vence el "
     "{proximo_vencimiento}. Importe: {importe_proximo}.\n\n{como_pagar}\n\nGracias."),
    ("vencido", "Aviso de cuotas vencidas", "billing",
     "Hola, {nombre}. El apartamento {apartamento} tiene {cuotas_vencidas} cuota(s) vencida(s) por un total "
     "de {vencido}. Te agradecemos ponerte al día lo antes posible.\n\n{como_pagar}\n\n"
     "Si ya realizaste el pago, envíanos el comprobante por aquí. Gracias."),
    ("estado", "Estado de cuenta", "billing",
     "Hola, {nombre}. Te compartimos el estado de cuenta del apartamento {apartamento}:\n"
     "Saldo pendiente: {saldo}\nVencido: {vencido}\nPróximo vencimiento: {proximo_vencimiento}\n\n"
     "Para cualquier duda: {contacto}"),
    ("pago_recibido", "Confirmación de pago", "billing",
     "Hola, {nombre}. Hemos recibido tu pago del apartamento {apartamento}. Saldo pendiente actual: "
     "{saldo}. ¡Gracias!"),
    ("aviso", "Aviso general", "general",
     "Estimados residentes de {residencial}:\n\n[Escribe aquí el aviso]\n\nAtentamente, la administración."),
]


async def ensure_default_templates(session: AsyncSession, residential_id: uuid.UUID) -> None:
    existing = await session.scalar(select(func.count()).where(MessageTemplate.residential_id == residential_id))
    if existing:
        return
    for key, name, purpose, body in DEFAULT_TEMPLATES:
        session.add(MessageTemplate(
            residential_id=residential_id, name=name, provider_name=key, body=body,
            category=TemplateCategory.UTILITY if purpose == "billing" else TemplateCategory.MARKETING,
        ))
    await session.flush()


def template_purpose(t: MessageTemplate) -> str:
    return "general" if t.category == TemplateCategory.MARKETING else "billing"


async def list_templates(session: AsyncSession, residential_id: uuid.UUID) -> list[MessageTemplate]:
    await ensure_default_templates(session, residential_id)
    return list((await session.scalars(select(MessageTemplate).where(
        MessageTemplate.residential_id == residential_id, MessageTemplate.is_active.is_(True))
        .order_by(MessageTemplate.created_at, MessageTemplate.name))).all())


async def save_template(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, name: str, body: str,
    purpose: str, template_id: uuid.UUID | None = None,
) -> MessageTemplate:
    name = (name or "").strip()
    if not name:
        raise CommunicationError("Ponle un nombre a la plantilla.")
    check_body(body)
    category = TemplateCategory.MARKETING if purpose == "general" else TemplateCategory.UTILITY
    if template_id:
        t = await session.get(MessageTemplate, template_id)
        if t is None or t.residential_id != residential_id:
            raise CommunicationError("Plantilla no encontrada.")
        t.name, t.body, t.category = name, body.strip(), category
    else:
        key = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:60] or "plantilla"
        key = f"{key}_{uuid.uuid4().hex[:6]}"
        t = MessageTemplate(residential_id=residential_id, name=name, provider_name=key, body=body.strip(),
                            category=category)
        session.add(t)
    await session.flush()
    await audit(session, action="template.save", entity_type="message_template", entity_id=t.id,
                residential_id=residential_id, actor_user_id=actor_id, after={"name": name})
    return t


async def delete_template(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                          template_id: uuid.UUID) -> None:
    t = await session.get(MessageTemplate, template_id)
    if t is None or t.residential_id != residential_id:
        raise CommunicationError("Plantilla no encontrada.")
    t.is_active = False  # se conserva para el historial de envíos
    await audit(session, action="template.delete", entity_type="message_template", entity_id=t.id,
                residential_id=residential_id, actor_user_id=actor_id)


# ─── destinatarios ──────────────────────────────────────────────────────

AUDIENCES = {
    "resident": "Un residente",
    "apartment": "Un apartamento",
    "all": "Todos los residentes",
    "owners": "Propietarios",
    "tenants": "Inquilinos",
    "pending": "Con cuotas pendientes",
    "overdue": "Con cuotas vencidas",
    "building": "Un edificio",
    "apartments": "Varios apartamentos",
}


@dataclass
class Audience:
    kind: str = "all"
    resident_id: str | None = None
    apartment_id: str | None = None
    building_id: str | None = None
    apartment_ids: list[str] | None = None  # kind "apartments"

    def as_dict(self) -> dict:
        return {k: v for k, v in vars(self).items() if v}


@dataclass
class Recipient:
    resident_id: uuid.UUID
    name: str
    phone: str
    apartments: list[str]
    body: str
    values: dict[str, str]


@dataclass
class Excluded:
    name: str
    reason: str


@dataclass
class AudiencePreview:
    recipients: list[Recipient] = field(default_factory=list)
    excluded: list[Excluded] = field(default_factory=list)


async def build_audience(
    session: AsyncSession, residential_id: uuid.UUID, audience: Audience, body: str, purpose: str, today: date,
    extra: dict[uuid.UUID, dict[str, str]] | None = None,
) -> AudiencePreview:
    """Calcula quién recibiría el mensaje y el texto exacto para cada persona.

    ``extra`` añade variables propias de cada apartamento (p. ej. su lectura del gas)."""
    extra = extra or {}
    extra_names = {k for vals in extra.values() for k in vals}
    check_body(body, extra_names)
    if audience.kind not in AUDIENCES:
        raise CommunicationError("Elige a quién enviar el mensaje.")
    if audience.kind in ("resident", "apartment", "building") and not (
            audience.resident_id or audience.apartment_id or audience.building_id):
        raise CommunicationError(f"Elige {AUDIENCES[audience.kind].lower()}.")
    res = await session.get(Residential, residential_id)
    states = await account_states(session, residential_id, today)
    uses_money = bool(variables_in(body) & (FINANCIAL_VARIABLES | extra_names))

    rows = (await session.execute(
        select(ApartmentResident, Apartment, Resident)
        .join(Apartment, Apartment.id == ApartmentResident.apartment_id)
        .join(Resident, Resident.id == ApartmentResident.resident_id)
        .where(ApartmentResident.residential_id == residential_id, ApartmentResident.end_date.is_(None))
        .order_by(Resident.full_name, Apartment.number))).all()

    def in_audience(link: ApartmentResident, apt: Apartment, r: Resident) -> bool:
        k = audience.kind
        # Un edificio elegido además del grupo (p. ej. «con cuotas vencidas» del edificio 12) acota la lista.
        if audience.building_id and k not in ("resident", "apartment") and (
                str(apt.building_id).replace("-", "") != str(audience.building_id).replace("-", "")):
            return False
        if k == "resident":
            return str(r.id).replace("-", "") == str(audience.resident_id).replace("-", "")
        if k == "apartment":
            return str(apt.id).replace("-", "") == str(audience.apartment_id).replace("-", "")
        if k == "building":
            return str(apt.building_id).replace("-", "") == str(audience.building_id).replace("-", "")
        if k == "apartments":
            return apt.id.hex in {str(x).replace("-", "") for x in audience.apartment_ids or []}
        if k == "owners":
            return link.relation == ResidentRelation.OWNER
        if k == "tenants":
            return link.relation == ResidentRelation.TENANT
        if k == "pending":
            return states.get(apt.id) is not None and states[apt.id].open_cents > 0
        if k == "overdue":
            return states.get(apt.id) is not None and states[apt.id].overdue_cents > 0
        return True  # "all"

    debt_audience = audience.kind in ("pending", "overdue")
    per_resident: dict[uuid.UUID, dict] = {}
    reasons: dict[uuid.UUID, tuple[str, str]] = {}
    for link, apt, r in rows:
        if not in_audience(link, apt, r):
            continue
        entry = per_resident.setdefault(r.id, {"r": r, "apts": [], "money_apts": []})
        if not link.receives_communications:
            reasons.setdefault(r.id, (r.full_name, f"No recibe avisos de {apt.number}"))
            continue
        if (uses_money or debt_audience) and not link.can_view_financials:
            reasons.setdefault(r.id, (r.full_name, f"Sin permiso para ver las finanzas de {apt.number}"))
            continue
        entry["apts"].append(apt)
        entry["money_apts"].append(apt.id)

    # Un residente elegido directamente sin vínculos activos también puede recibir un mensaje sin datos financieros.
    if audience.kind == "resident" and audience.resident_id and not per_resident:
        r = await session.get(Resident, uuid.UUID(str(audience.resident_id)))
        if r is None or r.residential_id != residential_id:
            raise CommunicationError("Residente no encontrado.")
        per_resident[r.id] = {"r": r, "apts": [], "money_apts": []}

    preview = AudiencePreview()
    fees = await _current_fees(session, residential_id, today)
    for rid, entry in per_resident.items():
        r: Resident = entry["r"]
        reason = None
        if r.status != RecordStatus.ACTIVE:
            reason = "Residente inactivo"
        elif not r.whatsapp_phone:
            reason = "Sin número de WhatsApp"
        elif not r.whatsapp_opt_in:
            reason = "No autoriza mensajes de WhatsApp"
        elif purpose == "general" and not r.marketing_opt_in:
            reason = "No autoriza avisos generales"
        elif not entry["apts"] and (uses_money or audience.kind != "resident"):
            reason = reasons.get(rid, (None, "Sin apartamento con permiso"))[1]
        if reason:
            preview.excluded.append(Excluded(r.full_name, reason))
            continue
        values = _values(res, r, entry["apts"], states, fees)
        own = next((extra[a.id] for a in entry["apts"] if a.id in extra), None)
        if extra_names and own is None:
            preview.excluded.append(Excluded(r.full_name, "Sin datos para su apartamento"))
            continue
        values.update(own or {})
        preview.recipients.append(Recipient(r.id, r.full_name, r.whatsapp_phone, [a.number for a in entry["apts"]],
                                            render(body, values), values))
    preview.recipients.sort(key=lambda x: (x.apartments[:1], x.name))
    preview.excluded.sort(key=lambda x: x.name)
    return preview


async def _current_fees(session: AsyncSession, residential_id: uuid.UUID, today: date) -> dict[uuid.UUID, int]:
    from app.db.models import MonthlyFee
    from app.lib.dates import first_of_month

    month = first_of_month(today)
    out = {}
    for f in (await session.scalars(select(MonthlyFee).where(
            MonthlyFee.residential_id == residential_id, MonthlyFee.is_active.is_(True),
            MonthlyFee.effective_from <= month))).all():
        if f.effective_to is None or f.effective_to >= month:
            out[f.apartment_id] = f.amount_cents
    return out


def _values(res: Residential, r: Resident, apts: list[Apartment], states, fees) -> dict[str, str]:
    cur = res.currency
    balance = sum(states[a.id].balance_cents for a in apts if a.id in states)
    overdue = sum(states[a.id].overdue_cents for a in apts if a.id in states)
    overdue_n = sum(states[a.id].overdue_count for a in apts if a.id in states)
    fee = sum(fees.get(a.id, 0) for a in apts)
    first_name = r.full_name.split()[0] if r.full_name else ""
    return {
        "nombre": first_name,
        "apartamento": ", ".join(a.number for a in apts) or "—",
        "residencial": res.name,
        "cuota": format_money(fee, cur) if fee else "—",
        "saldo": format_money(max(balance, 0), cur),
        "vencido": format_money(overdue, cur),
        "cuotas_vencidas": str(overdue_n),
        "proximo_vencimiento": "—",
        "importe_proximo": "—",
        "como_pagar": res.payment_instructions or "Consulta con la administración cómo realizar el pago.",
        "contacto": res.contact_info or res.name,
    }


async def fill_next_due(session: AsyncSession, residential_id: uuid.UUID, preview: AudiencePreview,
                        body: str, today: date, currency: str) -> None:
    """Completa {proximo_vencimiento} e {importe_proximo} con la cuota abierta más próxima."""
    if not variables_in(body) & {"proximo_vencimiento", "importe_proximo"}:
        return
    from app.db.enums import InvoiceStatus
    from app.db.models import Invoice

    for rec in preview.recipients:
        apt_ids = (await session.scalars(select(Apartment.id).where(
            Apartment.residential_id == residential_id, Apartment.number.in_(rec.apartments)))).all()
        inv = await session.scalar(select(Invoice).where(
            Invoice.residential_id == residential_id, Invoice.apartment_id.in_(apt_ids),
            Invoice.status != InvoiceStatus.VOID, Invoice.paid_cents < Invoice.amount_cents,
            Invoice.due_date >= today).order_by(Invoice.due_date).limit(1))
        if inv:
            rec.values["proximo_vencimiento"] = format_date(inv.due_date)
            rec.values["importe_proximo"] = format_money(inv.amount_cents - inv.paid_cents, currency)
        else:
            rec.values["proximo_vencimiento"] = "sin cuotas pendientes"
            rec.values["importe_proximo"] = format_money(0, currency)
        rec.body = render(body, rec.values)


async def preview_audience(session: AsyncSession, residential_id: uuid.UUID, audience: Audience, body: str,
                           purpose: str, today: date,
                           extra: dict[uuid.UUID, dict[str, str]] | None = None) -> AudiencePreview:
    res = await session.get(Residential, residential_id)
    p = await build_audience(session, residential_id, audience, body, purpose, today, extra)
    await fill_next_due(session, residential_id, p, body, today, res.currency)
    return p


# ─── envíos ─────────────────────────────────────────────────────────────


async def create_send(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, name: str, audience: Audience,
    body: str, purpose: str, today: date, template_id: uuid.UUID | None = None,
    extra: dict[uuid.UUID, dict[str, str]] | None = None,
) -> Campaign:
    preview = await preview_audience(session, residential_id, audience, body, purpose, today, extra)
    if not preview.recipients:
        raise CommunicationError("Nadie recibiría este mensaje. Revisa los destinatarios y los motivos de exclusión.")
    campaign = Campaign(
        residential_id=residential_id, name=(name or "").strip() or AUDIENCES[audience.kind],
        channel="whatsapp_web", purpose=purpose if purpose in PURPOSES else "billing",
        template_id=template_id, free_text_body=body.strip(), audience_filter=audience.as_dict(),
        status=CampaignStatus.SENDING, started_at=datetime.now(UTC), created_by_id=actor_id,
        total_recipients=len(preview.recipients), skipped_count=len(preview.excluded),
    )
    session.add(campaign)
    await session.flush()
    for rec in preview.recipients:
        session.add(CampaignRecipient(
            residential_id=residential_id, campaign_id=campaign.id, resident_id=rec.resident_id,
            phone=rec.phone, rendered_variables=rec.values, body=rec.body, status=RecipientStatus.PENDING,
        ))
    await session.flush()
    await audit(session, action="campaign.create", entity_type="campaign", entity_id=campaign.id,
                residential_id=residential_id, actor_user_id=actor_id,
                after={"name": campaign.name, "recipients": len(preview.recipients),
                       "excluded": len(preview.excluded), "audience": audience.as_dict()})
    return campaign


async def _recipient(session: AsyncSession, residential_id: uuid.UUID, recipient_id: uuid.UUID) -> CampaignRecipient:
    rec = await session.get(CampaignRecipient, recipient_id)
    if rec is None or rec.residential_id != residential_id:
        raise CommunicationError("Destinatario no encontrado.")
    return rec


async def mark_opened(session: AsyncSession, *, residential_id: uuid.UUID, recipient_id: uuid.UUID) -> str:
    """Registra que se abrió el chat y devuelve el enlace de WhatsApp Web."""
    rec = await _recipient(session, residential_id, recipient_id)
    rec.opened_at = datetime.now(UTC)
    rec.attempts += 1
    return whatsapp_web_url(rec.phone, rec.body or "")


async def mark_result(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, recipient_id: uuid.UUID,
    sent: bool, reason: str | None = None,
) -> None:
    rec = await _recipient(session, residential_id, recipient_id)
    if sent:
        rec.status, rec.sent_at, rec.sent_by_id, rec.skip_reason = RecipientStatus.SENT, datetime.now(UTC), actor_id, None
    else:
        rec.status, rec.skip_reason = RecipientStatus.SKIPPED, (reason or "Omitido por el administrador")[:100]
    await session.flush()
    await _refresh_counts(session, rec.campaign_id)


async def _refresh_counts(session: AsyncSession, campaign_id: uuid.UUID) -> None:
    """Contadores del envío.

    - ``total_recipients``: mensajes preparados.
    - ``sent_count``: enviados (confirmados por quien envía).
    - ``failed_count``: omitidos durante el envío (no se pudieron o no se quisieron enviar).
    - ``skipped_count``: excluidos al preparar (sin consentimiento, sin número…).
    """
    c = await session.get(Campaign, campaign_id)
    counts = dict((await session.execute(select(CampaignRecipient.status, func.count())
                                         .where(CampaignRecipient.campaign_id == campaign_id)
                                         .group_by(CampaignRecipient.status))).all())
    c.sent_count = counts.get(RecipientStatus.SENT, 0)
    c.failed_count = counts.get(RecipientStatus.SKIPPED, 0) + counts.get(RecipientStatus.FAILED, 0)
    if counts.get(RecipientStatus.PENDING, 0) == 0:
        c.status, c.completed_at = CampaignStatus.COMPLETED, datetime.now(UTC)
    else:
        c.status, c.completed_at = CampaignStatus.SENDING, None


async def cancel_send(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                      campaign_id: uuid.UUID) -> None:
    c = await session.get(Campaign, campaign_id)
    if c is None or c.residential_id != residential_id:
        raise CommunicationError("Envío no encontrado.")
    for rec in (await session.scalars(select(CampaignRecipient).where(
            CampaignRecipient.campaign_id == c.id, CampaignRecipient.status == RecipientStatus.PENDING))).all():
        rec.status, rec.skip_reason = RecipientStatus.SKIPPED, "Envío cancelado"
    await session.flush()
    await _refresh_counts(session, c.id)
    c.status = CampaignStatus.CANCELLED
    await audit(session, action="campaign.cancel", entity_type="campaign", entity_id=c.id,
                residential_id=residential_id, actor_user_id=actor_id)


@dataclass
class QueueItem:
    id: uuid.UUID
    resident_id: uuid.UUID
    name: str
    apartments: str
    phone: str
    body: str
    status: RecipientStatus
    opened: bool
    sent_at: datetime | None
    skip_reason: str | None


async def send_queue(session: AsyncSession, residential_id: uuid.UUID, campaign_id: uuid.UUID
                     ) -> tuple[Campaign, list[QueueItem]]:
    c = await session.get(Campaign, campaign_id)
    if c is None or c.residential_id != residential_id:
        raise CommunicationError("Envío no encontrado.")
    items = []
    for rec, name in (await session.execute(
            select(CampaignRecipient, Resident.full_name).join(Resident, Resident.id == CampaignRecipient.resident_id)
            .where(CampaignRecipient.campaign_id == c.id).order_by(CampaignRecipient.created_at))).all():
        items.append(QueueItem(rec.id, rec.resident_id, name, (rec.rendered_variables or {}).get("apartamento", ""),
                               rec.phone, rec.body or "", rec.status, rec.opened_at is not None, rec.sent_at,
                               rec.skip_reason))
    return c, items


@dataclass
class CampaignRow:
    id: uuid.UUID
    name: str
    created_at: datetime
    created_by: str
    purpose: str
    status: CampaignStatus
    total: int
    sent: int
    skipped: int
    excluded: int


async def list_sends(session: AsyncSession, residential_id: uuid.UUID, limit: int = 100) -> list[CampaignRow]:
    out = []
    for c, who in (await session.execute(
            select(Campaign, User.name).join(User, User.id == Campaign.created_by_id)
            .where(Campaign.residential_id == residential_id)
            .order_by(Campaign.created_at.desc()).limit(limit))).all():
        out.append(CampaignRow(c.id, c.name, c.created_at, who, c.purpose, c.status, c.total_recipients,
                               c.sent_count, c.failed_count, c.skipped_count))
    return out


@dataclass
class SentMessage:
    sent_at: datetime
    campaign: str
    body: str
    sent_by: str | None


async def messages_for_resident(session: AsyncSession, residential_id: uuid.UUID, resident_id: uuid.UUID
                                ) -> list[SentMessage]:
    out = []
    for rec, cname, who in (await session.execute(
            select(CampaignRecipient, Campaign.name, User.name)
            .join(Campaign, Campaign.id == CampaignRecipient.campaign_id)
            .outerjoin(User, User.id == CampaignRecipient.sent_by_id)
            .where(CampaignRecipient.residential_id == residential_id, CampaignRecipient.resident_id == resident_id,
                   CampaignRecipient.status == RecipientStatus.SENT)
            .order_by(CampaignRecipient.sent_at.desc()))).all():
        out.append(SentMessage(rec.sent_at, cname, rec.body or "", who))
    return out


# ─── grupos (publicación manual) ────────────────────────────────────────


async def list_groups(session: AsyncSession, residential_id: uuid.UUID) -> list[WhatsAppGroup]:
    return list((await session.scalars(select(WhatsAppGroup).where(
        WhatsAppGroup.residential_id == residential_id, WhatsAppGroup.is_active.is_(True))
        .order_by(WhatsAppGroup.name))).all())


async def save_group(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, name: str,
    description: str | None, invite_link: str | None, audience_note: str | None, group_id: uuid.UUID | None = None,
) -> WhatsAppGroup:
    name = (name or "").strip()
    if not name:
        raise CommunicationError("Ponle un nombre al grupo.")
    link = (invite_link or "").strip() or None
    if link and not re.match(r"^https://chat\.whatsapp\.com/[A-Za-z0-9]+", link):
        raise CommunicationError("El enlace debe ser de invitación de WhatsApp: https://chat.whatsapp.com/…")
    if group_id:
        g = await session.get(WhatsAppGroup, group_id)
        if g is None or g.residential_id != residential_id:
            raise CommunicationError("Grupo no encontrado.")
    else:
        g = WhatsAppGroup(residential_id=residential_id, name=name)
        session.add(g)
    g.name, g.description, g.invite_link = name, (description or "").strip() or None, link
    g.audience_note = (audience_note or "").strip() or None
    await session.flush()
    await audit(session, action="group.save", entity_type="whatsapp_group", entity_id=g.id,
                residential_id=residential_id, actor_user_id=actor_id, after={"name": name})
    return g


async def archive_group(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                        group_id: uuid.UUID) -> None:
    g = await session.get(WhatsAppGroup, group_id)
    if g is None or g.residential_id != residential_id:
        raise CommunicationError("Grupo no encontrado.")
    g.is_active = False
    await audit(session, action="group.archive", entity_type="whatsapp_group", entity_id=g.id,
                residential_id=residential_id, actor_user_id=actor_id)


async def save_post(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                    group_id: uuid.UUID, body: str) -> GroupPost:
    g = await session.get(WhatsAppGroup, group_id)
    if g is None or g.residential_id != residential_id:
        raise CommunicationError("Grupo no encontrado.")
    if not (body or "").strip():
        raise CommunicationError("Escribe el mensaje.")
    res = await session.get(Residential, residential_id)
    text = render(body, {"residencial": res.name, "contacto": res.contact_info or res.name,
                         "como_pagar": res.payment_instructions or ""})
    leftover = variables_in(text)
    if leftover:
        raise CommunicationError("En un grupo no se pueden usar datos personales: quita "
                                 + ", ".join("{" + v + "}" for v in sorted(leftover)) + ".")
    p = GroupPost(residential_id=residential_id, group_id=g.id, body=text, status=GroupPostStatus.DRAFT)
    session.add(p)
    await session.flush()
    await audit(session, action="group_post.create", entity_type="group_post", entity_id=p.id,
                residential_id=residential_id, actor_user_id=actor_id)
    return p


async def mark_post_published(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                              post_id: uuid.UUID) -> None:
    p = await session.get(GroupPost, post_id)
    if p is None or p.residential_id != residential_id:
        raise CommunicationError("Publicación no encontrada.")
    p.status, p.published_at, p.published_by_id = GroupPostStatus.PUBLISHED_MANUALLY, datetime.now(UTC), actor_id
    await audit(session, action="group_post.published", entity_type="group_post", entity_id=p.id,
                residential_id=residential_id, actor_user_id=actor_id)


async def posts_by_group(session: AsyncSession, residential_id: uuid.UUID) -> dict[uuid.UUID, list[GroupPost]]:
    out: dict[uuid.UUID, list[GroupPost]] = defaultdict(list)
    for p in (await session.scalars(select(GroupPost).where(GroupPost.residential_id == residential_id,
                                                            GroupPost.status != GroupPostStatus.DISCARDED)
                                    .order_by(GroupPost.created_at.desc()))).all():
        out[p.group_id].append(p)
    return out
