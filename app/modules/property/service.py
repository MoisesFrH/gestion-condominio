"""Edificios, apartamentos y cuota mensual de cada apartamento.

Todas las funciones reciben ``residential_id`` y comprueban que los objetos
pertenecen a ese residencial: nunca se modifica nada de otro residencial
aunque llegue un identificador ajeno.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit, snapshot
from app.db.enums import ApartmentStatus
from app.db.models import (
    AccountMovement,
    Apartment,
    ApartmentResident,
    Building,
    Invoice,
    MonthlyFee,
    Payment,
)
from app.lib.dates import add_months, first_of_month


class PropertyError(Exception):
    """Error de validación mostrado tal cual al usuario."""


APARTMENT_STATUS_LABELS = {
    ApartmentStatus.OCCUPIED: "Ocupado",
    ApartmentStatus.AVAILABLE: "Disponible",
    ApartmentStatus.MAINTENANCE: "Mantenimiento",
}


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


# ─── edificios ──────────────────────────────────────────────────────────

BUILDING_FIELDS = ["code", "name", "floors", "notes"]


@dataclass
class BuildingData:
    code: str = ""
    name: str = ""
    floors: int | None = None
    notes: str | None = None


async def list_buildings(session: AsyncSession, residential_id: uuid.UUID) -> list[Building]:
    return list(
        (
            await session.scalars(
                select(Building).where(Building.residential_id == residential_id).order_by(Building.code)
            )
        ).all()
    )


async def save_building(
    session: AsyncSession,
    *,
    residential_id: uuid.UUID,
    actor_id: uuid.UUID,
    data: BuildingData,
    building_id: uuid.UUID | None = None,
) -> Building:
    code, name = _clean(data.code), _clean(data.name)
    if not code:
        raise PropertyError("El código del edificio es obligatorio (por ejemplo, A o Torre 1).")
    name = name or f"Torre {code}"
    if data.floors is not None and not 1 <= int(data.floors) <= 200:
        raise PropertyError("El número de pisos debe estar entre 1 y 200.")
    clash = await session.scalar(
        select(Building.id).where(
            Building.residential_id == residential_id,
            func.lower(Building.code) == code.lower(),
            Building.id != (building_id or uuid.uuid4()),
        )
    )
    if clash:
        raise PropertyError(f"Ya existe un edificio con el código «{code}».")

    if building_id is None:
        b = Building(residential_id=residential_id, code=code, name=name,
                     floors=int(data.floors) if data.floors else None, notes=_clean(data.notes))
        session.add(b)
        await session.flush()
        await audit(session, action="building.create", entity_type="building", entity_id=b.id,
                    residential_id=residential_id, actor_user_id=actor_id,
                    after=snapshot(b, BUILDING_FIELDS))
        return b

    b = await _get(session, Building, building_id, residential_id, "Edificio no encontrado.")
    before = snapshot(b, BUILDING_FIELDS)
    b.code, b.name = code, name
    b.floors = int(data.floors) if data.floors else None
    b.notes = _clean(data.notes)
    after = snapshot(b, BUILDING_FIELDS)
    if before != after:
        await audit(session, action="building.update", entity_type="building", entity_id=b.id,
                    residential_id=residential_id, actor_user_id=actor_id, before=before, after=after)
    return b


async def delete_building(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, building_id: uuid.UUID
) -> None:
    b = await _get(session, Building, building_id, residential_id, "Edificio no encontrado.")
    count = await session.scalar(select(func.count()).where(Apartment.building_id == b.id))
    if count:
        raise PropertyError(
            f"No se puede eliminar: el edificio tiene {count} apartamento(s). Muévelos o elimínalos antes."
        )
    await audit(session, action="building.delete", entity_type="building", entity_id=b.id,
                residential_id=residential_id, actor_user_id=actor_id,
                before=snapshot(b, BUILDING_FIELDS))
    await session.delete(b)


# ─── apartamentos ───────────────────────────────────────────────────────

APARTMENT_FIELDS = ["building_id", "number", "floor", "area_sqm", "status", "joined_at", "notes"]


@dataclass
class ApartmentData:
    building_id: str | None = None
    number: str = ""
    floor: int | None = None
    area_sqm: float | None = None
    status: str = ApartmentStatus.AVAILABLE.value
    joined_at: date | None = None
    notes: str | None = None


async def save_apartment(
    session: AsyncSession,
    *,
    residential_id: uuid.UUID,
    actor_id: uuid.UUID,
    data: ApartmentData,
    apartment_id: uuid.UUID | None = None,
) -> Apartment:
    number = _clean(data.number)
    if not number:
        raise PropertyError("El número del apartamento es obligatorio.")
    if not data.building_id:
        raise PropertyError("Elige el edificio.")
    building = await _get(session, Building, uuid.UUID(str(data.building_id)), residential_id,
                          "Edificio no válido.")
    if data.floor is not None and not -5 <= int(data.floor) <= 200:
        raise PropertyError("Piso no válido.")
    area = None
    if data.area_sqm not in (None, ""):
        area = Decimal(str(data.area_sqm)).quantize(Decimal("0.01"))
        if area <= 0 or area > 100000:
            raise PropertyError("Los metros cuadrados deben ser mayores que cero.")
    try:
        status = ApartmentStatus(data.status)
    except ValueError:
        raise PropertyError("Estado no válido.") from None
    clash = await session.scalar(
        select(Apartment.id).where(
            Apartment.residential_id == residential_id,
            func.lower(Apartment.number) == number.lower(),
            Apartment.id != (apartment_id or uuid.uuid4()),
        )
    )
    if clash:
        raise PropertyError(f"Ya existe el apartamento «{number}» en este residencial.")

    values = dict(
        building_id=building.id, number=number,
        floor=int(data.floor) if data.floor is not None else None,
        area_sqm=area, status=status, notes=_clean(data.notes),
    )
    if apartment_id is None:
        apt = Apartment(residential_id=residential_id, **values)
        if data.joined_at:
            apt.joined_at = data.joined_at
        session.add(apt)
        await session.flush()
        await audit(session, action="apartment.create", entity_type="apartment", entity_id=apt.id,
                    residential_id=residential_id, actor_user_id=actor_id,
                    after=snapshot(apt, APARTMENT_FIELDS))
        return apt

    apt = await _get(session, Apartment, apartment_id, residential_id, "Apartamento no encontrado.")
    before = snapshot(apt, APARTMENT_FIELDS)
    for k, v in values.items():
        setattr(apt, k, v)
    if data.joined_at:
        apt.joined_at = data.joined_at
    after = snapshot(apt, APARTMENT_FIELDS)
    if before != after:
        await audit(session, action="apartment.update", entity_type="apartment", entity_id=apt.id,
                    residential_id=residential_id, actor_user_id=actor_id, before=before, after=after)
    return apt


async def can_delete_apartment(session: AsyncSession, apartment_id: uuid.UUID) -> bool:
    """Solo se puede borrar un apartamento sin historial financiero."""
    for model in (Invoice, Payment, AccountMovement):
        if await session.scalar(select(func.count()).where(model.apartment_id == apartment_id)):
            return False
    return True


async def delete_apartment(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, apartment_id: uuid.UUID
) -> None:
    apt = await _get(session, Apartment, apartment_id, residential_id, "Apartamento no encontrado.")
    if not await can_delete_apartment(session, apt.id):
        raise PropertyError(
            "No se puede eliminar: el apartamento tiene cuotas o pagos registrados. "
            "Puedes marcarlo como disponible o en mantenimiento."
        )
    for link in (await session.scalars(
            select(ApartmentResident).where(ApartmentResident.apartment_id == apt.id))).all():
        await session.delete(link)
    for fee in (await session.scalars(select(MonthlyFee).where(MonthlyFee.apartment_id == apt.id))).all():
        await session.delete(fee)
    await audit(session, action="apartment.delete", entity_type="apartment", entity_id=apt.id,
                residential_id=residential_id, actor_user_id=actor_id,
                before=snapshot(apt, APARTMENT_FIELDS))
    await session.delete(apt)


# ─── cuota mensual ──────────────────────────────────────────────────────


@dataclass
class FeeChange:
    amount_cents: int
    due_day: int
    effective_from: date  # cualquier día: se toma el mes
    concept: str = "Cuota de mantenimiento"


async def fee_history(session: AsyncSession, apartment_id: uuid.UUID) -> list[MonthlyFee]:
    return list(
        (
            await session.scalars(
                select(MonthlyFee)
                .where(MonthlyFee.apartment_id == apartment_id)
                .order_by(MonthlyFee.effective_from.desc())
            )
        ).all()
    )


def current_fee(history: list[MonthlyFee], month: date) -> MonthlyFee | None:
    month = first_of_month(month)
    for fee in history:
        if fee.is_active and fee.effective_from <= month and (
            fee.effective_to is None or fee.effective_to >= month
        ):
            return fee
    return None


async def set_monthly_fee(
    session: AsyncSession,
    *,
    residential_id: uuid.UUID,
    actor_id: uuid.UUID,
    apartment_id: uuid.UUID,
    change: FeeChange,
) -> MonthlyFee:
    """Fija la cuota desde un mes. Las cuotas ya emitidas no cambian: la cuota
    anterior se cierra el mes previo y la nueva empieza en ``effective_from``."""
    apt = await _get(session, Apartment, apartment_id, residential_id, "Apartamento no encontrado.")
    if change.amount_cents <= 0:
        raise PropertyError("El importe de la cuota debe ser mayor que cero.")
    if not 1 <= int(change.due_day) <= 28:
        raise PropertyError("El día de vencimiento debe estar entre 1 y 28.")
    start = first_of_month(change.effective_from)
    concept = _clean(change.concept) or "Cuota de mantenimiento"

    history = await fee_history(session, apt.id)
    for fee in history:
        if not fee.is_active:
            continue
        if fee.effective_to is not None and fee.effective_to < start:
            continue  # ya terminó antes: no se solapa
        issued_from = await session.scalar(
            select(func.max(Invoice.period)).where(Invoice.monthly_fee_id == fee.id)
        )
        if issued_from is not None and issued_from >= start:
            raise PropertyError(
                f"Ya se emitieron cuotas con el importe anterior hasta {issued_from:%m/%Y}. "
                f"El cambio debe empezar en un mes posterior."
            )
        if fee.effective_from >= start:
            # Empezaba en el mismo mes o después y no tiene cuotas emitidas: se sustituye.
            fee.is_active = False
        else:
            fee.effective_to = add_months(start, -1)

    new = MonthlyFee(residential_id=residential_id, apartment_id=apt.id, concept=concept,
                     amount_cents=change.amount_cents, due_day=int(change.due_day),
                     effective_from=start)
    session.add(new)
    await session.flush()
    await audit(session, action="monthly_fee.set", entity_type="apartment", entity_id=apt.id,
                residential_id=residential_id, actor_user_id=actor_id,
                after={"amount_cents": new.amount_cents, "due_day": new.due_day,
                       "effective_from": start, "concept": concept})
    return new


async def stop_monthly_fee(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
    apartment_id: uuid.UUID, last_month: date,
) -> None:
    """Deja de facturar a partir del mes siguiente a ``last_month``."""
    apt = await _get(session, Apartment, apartment_id, residential_id, "Apartamento no encontrado.")
    last = first_of_month(last_month)
    for fee in await fee_history(session, apt.id):
        if not fee.is_active or (fee.effective_to is not None and fee.effective_to <= last):
            continue
        issued = await session.scalar(select(func.max(Invoice.period)).where(Invoice.monthly_fee_id == fee.id))
        if issued is not None and issued > last:
            raise PropertyError(f"Ya hay cuotas emitidas hasta {issued:%m/%Y}.")
        if fee.effective_from > last:
            fee.is_active = False
        else:
            fee.effective_to = last
    await audit(session, action="monthly_fee.stop", entity_type="apartment", entity_id=apt.id,
                residential_id=residential_id, actor_user_id=actor_id, after={"last_month": last})


# ─── utilidades ─────────────────────────────────────────────────────────


async def _get(session: AsyncSession, model, obj_id: uuid.UUID, residential_id: uuid.UUID, msg: str):
    obj = await session.get(model, obj_id)
    if obj is None or obj.residential_id != residential_id:
        raise PropertyError(msg)
    return obj


@dataclass
class ApartmentFilters:
    search: str = ""
    building_id: str | None = None
    floor: int | None = None
    status: str | None = None
    payment: str | None = None  # paid | pending | overdue | none


@dataclass
class ApartmentRow:
    id: uuid.UUID
    number: str
    building: str
    building_id: uuid.UUID
    floor: int | None
    status: ApartmentStatus
    residents: list[str] = field(default_factory=list)
    fee_cents: int | None = None
    balance_cents: int = 0
    payment_state: str = "none"  # paid | pending | overdue | none


async def list_apartments(
    session: AsyncSession, residential_id: uuid.UUID, filters: ApartmentFilters, today: date
) -> list[ApartmentRow]:
    from app.db.models import Resident
    from app.modules.ledger.service import account_states

    states = await account_states(session, residential_id, today)
    month = first_of_month(today)

    fees: dict[uuid.UUID, int] = {}
    for fee in (await session.scalars(select(MonthlyFee).where(
            MonthlyFee.residential_id == residential_id, MonthlyFee.is_active.is_(True),
            MonthlyFee.effective_from <= month))).all():
        if fee.effective_to is None or fee.effective_to >= month:
            fees[fee.apartment_id] = fee.amount_cents

    people: dict[uuid.UUID, list[tuple[bool, str]]] = {}
    for apt_id, name, primary in (
        await session.execute(
            select(ApartmentResident.apartment_id, Resident.full_name, ApartmentResident.is_primary_contact)
            .join(Resident, Resident.id == ApartmentResident.resident_id)
            .where(ApartmentResident.residential_id == residential_id, ApartmentResident.end_date.is_(None))
        )
    ).all():
        people.setdefault(apt_id, []).append((not primary, name))

    query = (
        select(Apartment, Building.code)
        .join(Building, Building.id == Apartment.building_id)
        .where(Apartment.residential_id == residential_id)
        .order_by(Building.code, Apartment.floor, Apartment.number)
    )
    if filters.building_id:
        query = query.where(Apartment.building_id == uuid.UUID(str(filters.building_id)))
    if filters.floor is not None:
        query = query.where(Apartment.floor == int(filters.floor))
    if filters.status:
        query = query.where(Apartment.status == ApartmentStatus(filters.status))

    term = (filters.search or "").strip().lower()
    rows: list[ApartmentRow] = []
    for apt, code in (await session.execute(query)).all():
        names = [n for _, n in sorted(people.get(apt.id, []))]
        st = states.get(apt.id)
        row = ApartmentRow(apt.id, apt.number, code, apt.building_id, apt.floor, apt.status, names,
                           fees.get(apt.id), st.balance_cents if st else 0, st.state if st else "none")
        if term and term not in apt.number.lower() and not any(term in n.lower() for n in names):
            continue
        if filters.payment and row.payment_state != filters.payment:
            continue
        rows.append(row)
    return rows


async def floors_in_use(session: AsyncSession, residential_id: uuid.UUID) -> list[int]:
    return sorted(
        f for f in (await session.scalars(
            select(Apartment.floor).where(Apartment.residential_id == residential_id).distinct())).all()
        if f is not None
    )
