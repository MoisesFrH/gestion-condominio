"""Consulta del registro de auditoría."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.enums import ActorType
from app.db.models import AuditLog, User
from app.lib.money import format_money

ACTION_LABELS = {
    "apartment.create": "Creó un apartamento", "apartment.update": "Modificó un apartamento",
    "apartment.delete": "Eliminó un apartamento",
    "apartment_resident.link": "Vinculó un residente a un apartamento",
    "apartment_resident.update": "Cambió los permisos de un residente en un apartamento",
    "apartment_resident.end": "Registró la salida de un residente",
    "building.create": "Creó un edificio", "building.update": "Modificó un edificio",
    "building.delete": "Eliminó un edificio",
    "campaign.create": "Preparó un envío de WhatsApp", "campaign.cancel": "Canceló un envío de WhatsApp",
    "group.save": "Guardó un grupo de WhatsApp", "group.archive": "Quitó un grupo de WhatsApp",
    "group_post.create": "Preparó una publicación para un grupo",
    "group_post.published": "Marcó una publicación como publicada",
    "invoice.void": "Anuló una cuota", "invoices.create_manual": "Emitió cuotas puntuales",
    "invoices.generate_month": "Generó las cuotas del mes",
    "monthly_fee.set": "Cambió la cuota mensual", "monthly_fee.stop": "Dejó de facturar un apartamento",
    "payment.create": "Registró un pago", "payment.reverse": "Revirtió un pago",
    "payment.attach_receipt": "Adjuntó un comprobante",
    "payment_method.save": "Guardó un método de pago",
    "resident.create": "Creó un residente", "resident.update": "Modificó un residente",
    "resident.activate": "Reactivó un residente", "resident.deactivate": "Desactivó un residente",
    "residential.create": "Creó el residencial", "residential.update": "Modificó los datos del residencial",
    "role.save": "Guardó un rol", "role.delete": "Eliminó un rol",
    "template.save": "Guardó una plantilla", "template.delete": "Eliminó una plantilla",
    "user.add_member": "Dio acceso a un usuario", "user.change_role": "Cambió el rol de un usuario",
    "user.activate": "Devolvió el acceso a un usuario", "user.deactivate": "Quitó el acceso a un usuario",
    "user.reset_password": "Restableció una contraseña", "user.change_password": "Cambió su contraseña",
    "user.enable_2fa": "Activó la verificación en dos pasos",
    "user.disable_2fa": "Desactivó la verificación en dos pasos",
    "user.create_first_admin": "Configuración inicial",
}

AREAS = {
    "payment": "Pagos", "invoice": "Cuotas", "monthly_fee": "Cuotas", "apartment": "Apartamentos",
    "building": "Apartamentos", "resident": "Residentes", "apartment_resident": "Residentes",
    "campaign": "WhatsApp", "group": "WhatsApp", "template": "WhatsApp", "user": "Usuarios", "role": "Usuarios",
    "residential": "Configuración", "payment_method": "Configuración",
}

FIELD_LABELS = {
    "amount_cents": "Importe", "number": "Número", "name": "Nombre", "full_name": "Nombre", "phone": "Teléfono",
    "whatsapp_phone": "WhatsApp", "email": "Email", "status": "Estado", "floor": "Piso", "reason": "Motivo",
    "concept": "Concepto", "due_day": "Día de vencimiento", "effective_from": "Desde", "relation": "Relación",
    "is_billing_responsible": "Responsable de pago", "can_view_financials": "Ve sus finanzas",
    "receives_communications": "Recibe avisos", "is_primary_contact": "Contacto principal", "role": "Rol",
    "paid_at": "Fecha del pago", "method": "Método", "reference": "Referencia", "period": "Mes",
    "created": "Creadas", "total_cents": "Total", "recipients": "Destinatarios", "excluded": "Excluidos",
}


@dataclass
class AuditFilters:
    date_from: date | None = None
    date_to: date | None = None
    user_id: str | None = None
    area: str | None = None


@dataclass
class AuditRow:
    id: uuid.UUID
    when: datetime
    who: str
    action: str
    area: str
    details: list[str]


def _value(key: str, value, currency: str) -> str:
    if value is None or value == "":
        return "—"
    if key.endswith("_cents") and isinstance(value, int | float):
        return format_money(int(value), currency)
    if isinstance(value, bool):
        return "Sí" if value else "No"
    if isinstance(value, list):
        return ", ".join(str(v) for v in value) or "—"
    return str(value)


def describe(before: dict | None, after: dict | None, currency: str) -> list[str]:
    before, after = before or {}, after or {}
    lines = []
    for key in list(dict.fromkeys([*after.keys(), *before.keys()])):
        if key.endswith("_id") or key in ("apartments", "audience"):
            continue
        label = FIELD_LABELS.get(key, key.replace("_", " ").capitalize())
        if key in before and key in after:
            if before[key] != after[key]:
                lines.append(f"{label}: {_value(key, before[key], currency)} → {_value(key, after[key], currency)}")
        elif key in after:
            lines.append(f"{label}: {_value(key, after[key], currency)}")
        else:
            lines.append(f"{label} (antes): {_value(key, before[key], currency)}")
    return lines


async def list_audit(session: AsyncSession, residential_id: uuid.UUID, f: AuditFilters, currency: str,
                     *, include_platform: bool, limit: int = 500) -> list[AuditRow]:
    cond = AuditLog.residential_id == residential_id
    if include_platform:
        cond = or_(cond, AuditLog.residential_id.is_(None))
    q = (select(AuditLog, User.name).outerjoin(User, User.id == AuditLog.actor_user_id).where(cond)
         .order_by(AuditLog.created_at.desc()).limit(limit))
    if f.date_from:
        q = q.where(AuditLog.created_at >= datetime.combine(f.date_from, time.min))
    if f.date_to:
        q = q.where(AuditLog.created_at < datetime.combine(f.date_to + timedelta(days=1), time.min))
    if f.user_id:
        q = q.where(AuditLog.actor_user_id == uuid.UUID(str(f.user_id)))
    out = []
    for log, name in (await session.execute(q)).all():
        area = AREAS.get(log.action.split(".")[0], "Otros")
        if f.area and area != f.area:
            continue
        who = name or ("Sistema" if log.actor_type == ActorType.SYSTEM else "—")
        out.append(AuditRow(log.id, log.created_at, who, ACTION_LABELS.get(log.action, log.action), area,
                            describe(log.before, log.after, currency)))
    return out


async def audit_users(session: AsyncSession, residential_id: uuid.UUID) -> dict[str, str]:
    rows = (await session.execute(select(User.id, User.name).join(
        AuditLog, AuditLog.actor_user_id == User.id).where(AuditLog.residential_id == residential_id)
        .distinct())).all()
    return {uid.hex: name for uid, name in sorted(rows, key=lambda r: r[1])}
