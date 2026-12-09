"""Emisión de cuotas.

- ``generate_month``: genera las cuotas recurrentes de un mes. Idempotente: la
  clave ``fee:{monthly_fee_id}:{YYYY-MM}`` impide duplicados aunque se lance
  varias veces (a la vez o en días distintos).
- Cada cuota emitida crea su asiento ``charge`` en el libro mayor.
- Si el apartamento tiene saldo a favor (pagos sin asignar), se aplica.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.db.enums import ActorType, InvoiceSource, InvoiceStatus, MovementType
from app.db.models import AccountMovement, Apartment, ApartmentResident, Invoice, MonthlyFee
from app.lib.dates import first_of_month, month_label


@dataclass
class GenerationResult:
    period: date
    created: int
    skipped_existing: int
    total_cents: int


def due_date_for(period: date, due_day: int) -> date:
    return period.replace(day=min(max(due_day, 1), 28))


async def next_invoice_number(session: AsyncSession, residential_id: uuid.UUID, period: date) -> str:
    prefix = f"{period:%Y%m}-"
    last = await session.scalar(
        select(func.max(Invoice.number)).where(
            Invoice.residential_id == residential_id, Invoice.number.like(f"{prefix}%")
        )
    )
    seq = int(last.split("-")[1]) + 1 if last else 1
    return f"{prefix}{seq:05d}"


async def generate_month(
    session: AsyncSession,
    *,
    residential_id: uuid.UUID,
    period: date,
    actor_user_id: uuid.UUID | None,
    issue_date: date | None = None,
) -> GenerationResult:
    from app.modules.payments.service import apply_open_credit

    period = first_of_month(period)
    issue_date = issue_date or period
    fees = (
        await session.scalars(
            select(MonthlyFee)
            .where(
                MonthlyFee.residential_id == residential_id,
                MonthlyFee.is_active.is_(True),
                MonthlyFee.effective_from <= period,
                or_(MonthlyFee.effective_to.is_(None), MonthlyFee.effective_to >= period),
            )
            .order_by(MonthlyFee.apartment_id)
        )
    ).all()
    existing = set(
        (
            await session.scalars(
                select(Invoice.dedupe_key).where(
                    Invoice.residential_id == residential_id, Invoice.period == period
                )
            )
        ).all()
    )
    created = skipped = total = 0
    touched: set[uuid.UUID] = set()
    for fee in fees:
        key = f"fee:{fee.id}:{period:%Y-%m}"
        if key in existing:
            skipped += 1
            continue
        responsible = await session.scalar(
            select(ApartmentResident.resident_id).where(
                ApartmentResident.residential_id == residential_id,
                ApartmentResident.apartment_id == fee.apartment_id,
                ApartmentResident.is_billing_responsible.is_(True),
                ApartmentResident.end_date.is_(None),
            ).limit(1)
        )
        due = due_date_for(period, fee.due_day)
        # Si el mes se genera tarde (p. ej. el 29 una cuota que vencía el 10), la cuota no puede
        # emitirse después de su vencimiento: se emite con fecha del vencimiento y queda vencida.
        inv_issue = min(issue_date, due)
        inv = Invoice(
            residential_id=residential_id,
            apartment_id=fee.apartment_id,
            responsible_resident_id=responsible,
            monthly_fee_id=fee.id,
            source=InvoiceSource.RECURRING,
            number=await next_invoice_number(session, residential_id, period),
            concept=f"{fee.concept} de {month_label(period)}",
            period=period,
            amount_cents=fee.amount_cents,
            issue_date=inv_issue,
            due_date=due,
            status=InvoiceStatus.PENDING,
            dedupe_key=key,
        )
        session.add(inv)
        await session.flush()
        session.add(
            AccountMovement(
                residential_id=residential_id,
                apartment_id=fee.apartment_id,
                type=MovementType.CHARGE,
                amount_cents=fee.amount_cents,
                occurred_at=inv_issue,
                description=inv.concept,
                invoice_id=inv.id,
                created_by_id=actor_user_id,
                actor_type=ActorType.USER if actor_user_id else ActorType.SYSTEM,
            )
        )
        created += 1
        total += fee.amount_cents
        touched.add(fee.apartment_id)
    await session.flush()
    for apartment_id in touched:
        await apply_open_credit(session, residential_id=residential_id, apartment_id=apartment_id,
                                today=issue_date)
    if created:
        await audit(
            session, action="invoices.generate_month", entity_type="residential",
            entity_id=residential_id, residential_id=residential_id, actor_user_id=actor_user_id,
            actor_type=ActorType.USER if actor_user_id else ActorType.SYSTEM,
            after={"period": period, "created": created, "total_cents": total},
        )
    return GenerationResult(period=period, created=created, skipped_existing=skipped,
                            total_cents=total)


def refresh_status(inv: Invoice, today: date) -> None:
    """Recalcula el estado a partir de importes y fechas."""
    if inv.status == InvoiceStatus.VOID:
        return
    if inv.paid_cents >= inv.amount_cents:
        inv.status = InvoiceStatus.PAID
    elif inv.due_date < today:
        inv.status = InvoiceStatus.OVERDUE
    elif inv.paid_cents > 0:
        inv.status = InvoiceStatus.PARTIALLY_PAID
    else:
        inv.status = InvoiceStatus.PENDING


async def mark_overdue(session: AsyncSession, *, residential_id: uuid.UUID, today: date) -> int:
    """Tarea diaria: marca como vencidas las cuotas impagadas con fecha pasada."""
    invoices = (
        await session.scalars(
            select(Invoice).where(
                Invoice.residential_id == residential_id,
                Invoice.status.in_([InvoiceStatus.PENDING, InvoiceStatus.PARTIALLY_PAID]),
                Invoice.due_date < today,
            )
        )
    ).all()
    for inv in invoices:
        refresh_status(inv, today)
    return len(invoices)


async def active_apartment_ids(session: AsyncSession, residential_id: uuid.UUID) -> list[uuid.UUID]:
    return list(
        (await session.scalars(select(Apartment.id).where(Apartment.residential_id == residential_id))).all()
    )


# ─── vista previa de la generación mensual ──────────────────────────────


@dataclass
class MonthPreview:
    period: date
    to_create: list[tuple[str, int]]  # (apartamento, importe)
    already: int
    without_fee: list[str]  # apartamentos ocupados sin cuota configurada

    @property
    def total_cents(self) -> int:
        return sum(a for _, a in self.to_create)


async def preview_month(session: AsyncSession, *, residential_id: uuid.UUID, period: date) -> MonthPreview:
    from app.db.enums import ApartmentStatus

    period = first_of_month(period)
    fees = (await session.scalars(select(MonthlyFee).where(
        MonthlyFee.residential_id == residential_id, MonthlyFee.is_active.is_(True),
        MonthlyFee.effective_from <= period,
        or_(MonthlyFee.effective_to.is_(None), MonthlyFee.effective_to >= period)))).all()
    existing = set((await session.scalars(select(Invoice.dedupe_key).where(
        Invoice.residential_id == residential_id, Invoice.period == period))).all())
    numbers = dict((await session.execute(select(Apartment.id, Apartment.number).where(
        Apartment.residential_id == residential_id))).all())
    to_create, already = [], 0
    with_fee = set()
    for fee in fees:
        with_fee.add(fee.apartment_id)
        if f"fee:{fee.id}:{period:%Y-%m}" in existing:
            already += 1
        else:
            to_create.append((numbers[fee.apartment_id], fee.amount_cents))
    occupied = (await session.scalars(select(Apartment).where(
        Apartment.residential_id == residential_id, Apartment.status == ApartmentStatus.OCCUPIED))).all()
    without = sorted(a.number for a in occupied if a.id not in with_fee)
    return MonthPreview(period, sorted(to_create), already, without)


# ─── cuotas puntuales (derramas, multas, reparaciones…) ─────────────────


class BillingError(Exception):
    pass


async def create_manual_invoices(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
    apartment_ids: list[uuid.UUID], concept: str, amount_cents: int, due_date: date, today: date,
) -> int:

    concept = (concept or "").strip()
    if not concept:
        raise BillingError("Escribe el concepto (por ejemplo, «Derrama pintura de fachada»).")
    if amount_cents <= 0:
        raise BillingError("El importe debe ser mayor que cero.")
    if not apartment_ids:
        raise BillingError("Elige al menos un apartamento.")
    if due_date < today:
        raise BillingError("La fecha de vencimiento no puede ser anterior a hoy.")
    created = 0
    for apt_id in apartment_ids:
        await add_charge(session, residential_id=residential_id, actor_id=actor_id, apartment_id=apt_id,
                         concept=concept, amount_cents=amount_cents, due_date=due_date, today=today)
        created += 1
    await audit(session, action="invoices.create_manual", entity_type="residential", entity_id=residential_id,
                residential_id=residential_id, actor_user_id=actor_id,
                after={"concept": concept, "amount_cents": amount_cents, "apartments": len(apartment_ids),
                       "due_date": due_date})
    return created


async def add_charge(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID | None, apartment_id: uuid.UUID,
    concept: str, amount_cents: int, due_date: date, today: date, dedupe_key: str | None = None,
) -> Invoice:
    """Una cuota puntual en la cuenta de un apartamento (gas, multa, derrama…), con su asiento.

    Con ``dedupe_key`` no se crea dos veces la misma cuota."""
    from app.modules.payments.service import apply_open_credit

    if dedupe_key:
        existing = await session.scalar(select(Invoice).where(Invoice.residential_id == residential_id,
                                                              Invoice.dedupe_key == dedupe_key))
        if existing is not None:
            return existing
    apt = await session.get(Apartment, apartment_id)
    if apt is None or apt.residential_id != residential_id:
        raise BillingError("Apartamento no válido.")
    period = first_of_month(today)
    responsible = await session.scalar(select(ApartmentResident.resident_id).where(
        ApartmentResident.apartment_id == apt.id, ApartmentResident.is_billing_responsible.is_(True),
        ApartmentResident.end_date.is_(None)).limit(1))
    inv = Invoice(
        residential_id=residential_id, apartment_id=apt.id, responsible_resident_id=responsible,
        source=InvoiceSource.MANUAL, number=await next_invoice_number(session, residential_id, period),
        concept=concept[:200], period=period, amount_cents=amount_cents, issue_date=today,
        due_date=due_date, status=InvoiceStatus.PENDING, dedupe_key=dedupe_key or f"manual:{uuid.uuid4()}",
    )
    session.add(inv)
    await session.flush()
    session.add(AccountMovement(
        residential_id=residential_id, apartment_id=apt.id, type=MovementType.CHARGE,
        amount_cents=amount_cents, occurred_at=today, description=concept[:200], invoice_id=inv.id,
        created_by_id=actor_id,
    ))
    await session.flush()
    await apply_open_credit(session, residential_id=residential_id, apartment_id=apt.id, today=today)
    return inv


# ─── anulación ──────────────────────────────────────────────────────────


async def void_invoice(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
    invoice_id: uuid.UUID, reason: str, today: date,
) -> Invoice:
    """Anula una cuota emitida por error. No se borra: queda como «anulada» con
    su motivo y un contra-asiento que la descuenta del saldo."""
    from datetime import UTC, datetime

    reason = (reason or "").strip()
    if not reason:
        raise BillingError("Indica el motivo de la anulación.")
    inv = await session.get(Invoice, invoice_id)
    if inv is None or inv.residential_id != residential_id:
        raise BillingError("Cuota no encontrada.")
    if inv.status == InvoiceStatus.VOID:
        raise BillingError("La cuota ya está anulada.")
    if inv.paid_cents > 0:
        raise BillingError("La cuota tiene pagos aplicados. Revierte primero esos pagos y después anúlala.")
    inv.status = InvoiceStatus.VOID
    inv.voided_at = datetime.now(UTC)
    inv.voided_by_id = actor_id
    inv.void_reason = reason
    session.add(AccountMovement(
        residential_id=residential_id, apartment_id=inv.apartment_id, type=MovementType.VOID_CHARGE,
        amount_cents=-inv.amount_cents, occurred_at=today, description=f"Anulación de {inv.concept}: {reason}",
        invoice_id=inv.id, created_by_id=actor_id,
    ))
    await audit(session, action="invoice.void", entity_type="invoice", entity_id=inv.id,
                residential_id=residential_id, actor_user_id=actor_id,
                after={"number": inv.number, "amount_cents": inv.amount_cents, "reason": reason})
    return inv
