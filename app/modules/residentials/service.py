"""Alta y configuración de residenciales."""

from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit, snapshot
from app.db.enums import PaymentMethodKind
from app.db.models import PaymentMethod, Residential, User

EDITABLE = [
    "name", "legal_name", "tax_id", "address", "city", "country", "currency", "timezone",
    "default_due_day", "payment_instructions", "contact_info",
]

CURRENCIES = {"DOP": "Peso dominicano (RD$)", "USD": "Dólar (US$)", "EUR": "Euro (€)"}
TIMEZONES = {
    "America/Santo_Domingo": "Santo Domingo",
    "America/Guayaquil": "Ecuador",
    "America/New_York": "Nueva York / Miami",
    "Europe/Madrid": "Madrid",
}


class ResidentialError(Exception):
    pass


@dataclass
class ResidentialData:
    name: str
    legal_name: str | None = None
    tax_id: str | None = None
    address: str | None = None
    city: str | None = None
    country: str = "DO"
    currency: str = "DOP"
    timezone: str = "America/Santo_Domingo"
    default_due_day: int = 10
    payment_instructions: str | None = None
    contact_info: str | None = None

    def validate(self) -> None:
        if not self.name or not self.name.strip():
            raise ResidentialError("El nombre es obligatorio.")
        if self.currency not in CURRENCIES:
            raise ResidentialError("Moneda no admitida.")
        if self.timezone not in TIMEZONES:
            raise ResidentialError("Zona horaria no admitida.")
        if not 1 <= int(self.default_due_day) <= 28:
            raise ResidentialError("El día de vencimiento debe estar entre 1 y 28.")


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "residencial"


async def _unique_slug(session: AsyncSession, name: str) -> str:
    base = slugify(name)
    slug, n = base, 2
    while await session.scalar(select(Residential.id).where(Residential.slug == slug)):
        slug, n = f"{base}-{n}", n + 1
    return slug


async def create_residential(
    session: AsyncSession, *, actor: User, name: str, data: ResidentialData | None = None,
    is_demo: bool = False,
) -> Residential:
    data = data or ResidentialData(name=name)
    data.name = name
    data.validate()
    r = Residential(slug=await _unique_slug(session, data.name), is_demo=is_demo,
                    **{k: _clean(getattr(data, k)) for k in EDITABLE})
    session.add(r)
    await session.flush()
    # Métodos de pago iniciales (editables más adelante)
    session.add_all([
        PaymentMethod(residential_id=r.id, kind=PaymentMethodKind.BANK_TRANSFER,
                      name="Transferencia bancaria", sort_order=1),
        PaymentMethod(residential_id=r.id, kind=PaymentMethodKind.CASH, name="Efectivo", sort_order=2),
        PaymentMethod(residential_id=r.id, kind=PaymentMethodKind.CARD, name="Tarjeta", sort_order=3),
        PaymentMethod(residential_id=r.id, kind=PaymentMethodKind.OTHER, name="Otro", sort_order=4),
    ])
    await audit(session, action="residential.create", entity_type="residential", entity_id=r.id,
                actor_user_id=actor.id, residential_id=r.id, after=snapshot(r, EDITABLE))
    return r


async def update_residential(
    session: AsyncSession, *, actor: User, residential_id: uuid.UUID, data: ResidentialData
) -> Residential:
    data.validate()
    r = await session.get(Residential, residential_id)
    if r is None:
        raise ResidentialError("Residencial no encontrado.")
    before = snapshot(r, EDITABLE)
    for k in EDITABLE:
        setattr(r, k, _clean(getattr(data, k)))
    after = snapshot(r, EDITABLE)
    if before != after:
        await audit(session, action="residential.update", entity_type="residential",
                    entity_id=r.id, actor_user_id=actor.id, residential_id=r.id,
                    before=before, after=after)
    return r


def _clean(value):
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


# ─── métodos de pago ────────────────────────────────────────────────────

PAYMENT_KIND_LABELS = {
    PaymentMethodKind.BANK_TRANSFER: "Transferencia",
    PaymentMethodKind.CASH: "Efectivo",
    PaymentMethodKind.CARD: "Tarjeta",
    PaymentMethodKind.OTHER: "Otro",
}


async def list_payment_methods(session: AsyncSession, residential_id: uuid.UUID) -> list[PaymentMethod]:
    return list((await session.scalars(select(PaymentMethod).where(PaymentMethod.residential_id == residential_id)
                                       .order_by(PaymentMethod.is_active.desc(), PaymentMethod.sort_order,
                                                 PaymentMethod.name))).all())


async def save_payment_method(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, name: str, kind: str,
    instructions: str | None, is_active: bool = True, method_id: uuid.UUID | None = None,
) -> PaymentMethod:
    from sqlalchemy import func

    name = (name or "").strip()
    if not name:
        raise ResidentialError("Ponle un nombre, por ejemplo «Transferencia Banco Popular».")
    try:
        kind_enum = PaymentMethodKind(kind)
    except ValueError:
        raise ResidentialError("Elige el tipo.") from None
    clash = await session.scalar(select(PaymentMethod.id).where(
        PaymentMethod.residential_id == residential_id, func.lower(PaymentMethod.name) == name.lower(),
        PaymentMethod.id != (method_id or uuid.uuid4())))
    if clash:
        raise ResidentialError(f"Ya existe un método llamado «{name}».")
    if method_id:
        m = await session.get(PaymentMethod, method_id)
        if m is None or m.residential_id != residential_id:
            raise ResidentialError("Método no encontrado.")
        before = {"name": m.name, "kind": m.kind.value, "active": m.is_active}
    else:
        last = await session.scalar(select(func.max(PaymentMethod.sort_order)).where(
            PaymentMethod.residential_id == residential_id)) or 0
        m = PaymentMethod(residential_id=residential_id, kind=kind_enum, name=name, sort_order=last + 1)
        session.add(m)
        before = None
    if not is_active and m.is_active:
        active_count = await session.scalar(select(func.count()).where(
            PaymentMethod.residential_id == residential_id, PaymentMethod.is_active.is_(True)))
        if active_count <= 1:
            raise ResidentialError("Debe quedar al menos un método de pago activo.")
    m.name, m.kind, m.instructions, m.is_active = name, kind_enum, _clean(instructions), bool(is_active)
    await session.flush()
    await audit(session, action="payment_method.save", entity_type="payment_method", entity_id=m.id,
                residential_id=residential_id, actor_user_id=actor_id, before=before,
                after={"name": name, "kind": kind_enum.value, "active": m.is_active})
    return m
