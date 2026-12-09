"""Saldos y estados de cuenta.

El saldo de un apartamento es SIEMPRE la suma de sus asientos en el libro mayor
(``account_movements``): + cuotas emitidas, − pagos, ± ajustes. Nada se guarda
precalculado, así que no puede desincronizarse.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.enums import InvoiceStatus, MovementType, PaymentStatus
from app.db.models import AccountMovement, Apartment, Invoice, Payment, PaymentMethod

MOVEMENT_LABELS = {
    MovementType.CHARGE: "Cuota",
    MovementType.PAYMENT: "Pago",
    MovementType.ADJUSTMENT: "Ajuste",
    MovementType.VOID_CHARGE: "Anulación de cuota",
    MovementType.PAYMENT_REVERSAL: "Reversión de pago",
}

INVOICE_STATUS_LABELS = {
    InvoiceStatus.PENDING: "Pendiente",
    InvoiceStatus.PARTIALLY_PAID: "Pago parcial",
    InvoiceStatus.PAID: "Pagada",
    InvoiceStatus.OVERDUE: "Vencida",
    InvoiceStatus.VOID: "Anulada",
}


@dataclass
class AccountState:
    balance_cents: int = 0
    open_cents: int = 0  # suma de lo pendiente de cuotas abiertas
    overdue_cents: int = 0
    overdue_count: int = 0
    oldest_overdue: date | None = None
    state: str = "none"  # none (sin cuotas) | paid | pending | overdue


async def account_states(
    session: AsyncSession, residential_id: uuid.UUID, today: date
) -> dict[uuid.UUID, AccountState]:
    """Estado de pago de todos los apartamentos del residencial en 2 consultas."""
    states: dict[uuid.UUID, AccountState] = defaultdict(AccountState)
    for apt_id, total in (
        await session.execute(
            select(AccountMovement.apartment_id, func.sum(AccountMovement.amount_cents))
            .where(AccountMovement.residential_id == residential_id)
            .group_by(AccountMovement.apartment_id)
        )
    ).all():
        states[apt_id].balance_cents = int(total or 0)
    for apt_id, amount, paid, due in (
        await session.execute(
            select(Invoice.apartment_id, Invoice.amount_cents, Invoice.paid_cents, Invoice.due_date)
            .where(Invoice.residential_id == residential_id, Invoice.status != InvoiceStatus.VOID)
        )
    ).all():
        st = states[apt_id]
        if st.state == "none":
            st.state = "paid"
        open_amount = amount - paid
        if open_amount <= 0:
            continue
        st.open_cents += open_amount
        if due < today:
            st.overdue_cents += open_amount
            st.overdue_count += 1
            st.oldest_overdue = min(st.oldest_overdue or due, due)
            st.state = "overdue"
        elif st.state != "overdue":
            st.state = "pending"
    return states


@dataclass
class InvoiceLine:
    id: uuid.UUID
    number: str
    apartment: str
    concept: str
    period: date
    due_date: date
    amount_cents: int
    paid_cents: int
    status: InvoiceStatus
    overdue: bool

    @property
    def open_cents(self) -> int:
        return 0 if self.status == InvoiceStatus.VOID else self.amount_cents - self.paid_cents


@dataclass
class MovementLine:
    occurred_at: date
    apartment: str
    type: MovementType
    description: str
    amount_cents: int
    running_cents: int = 0


@dataclass
class PaymentLine:
    id: uuid.UUID
    paid_at: date
    apartment: str
    method: str
    reference: str | None
    amount_cents: int
    reversed: bool


@dataclass
class Statement:
    """Estado de cuenta de uno o varios apartamentos."""

    balance_cents: int = 0
    billed_cents: int = 0
    paid_cents: int = 0  # pagos confirmados
    overdue_cents: int = 0
    overdue_count: int = 0
    next_due: InvoiceLine | None = None
    invoices: list[InvoiceLine] = field(default_factory=list)
    movements: list[MovementLine] = field(default_factory=list)
    payments: list[PaymentLine] = field(default_factory=list)

    @property
    def credit_cents(self) -> int:
        return -self.balance_cents if self.balance_cents < 0 else 0


async def build_statement(
    session: AsyncSession, residential_id: uuid.UUID, apartment_ids: list[uuid.UUID], today: date
) -> Statement:
    st = Statement()
    if not apartment_ids:
        return st
    numbers = dict(
        (
            await session.execute(
                select(Apartment.id, Apartment.number).where(
                    Apartment.residential_id == residential_id, Apartment.id.in_(apartment_ids)
                )
            )
        ).all()
    )
    ids = list(numbers)  # solo los que de verdad son de este residencial

    for inv in (
        await session.scalars(
            select(Invoice)
            .where(Invoice.residential_id == residential_id, Invoice.apartment_id.in_(ids))
            .order_by(Invoice.period.desc(), Invoice.number.desc())
        )
    ).all():
        line = InvoiceLine(inv.id, inv.number, numbers[inv.apartment_id], inv.concept, inv.period,
                           inv.due_date, inv.amount_cents, inv.paid_cents, inv.status,
                           overdue=inv.status != InvoiceStatus.VOID and inv.paid_cents < inv.amount_cents
                           and inv.due_date < today)
        st.invoices.append(line)
        if inv.status == InvoiceStatus.VOID:
            continue
        st.billed_cents += inv.amount_cents
        if line.overdue:
            st.overdue_cents += line.open_cents
            st.overdue_count += 1
        elif line.open_cents > 0 and (st.next_due is None or line.due_date < st.next_due.due_date):
            st.next_due = line

    running = 0
    for m in (
        await session.scalars(
            select(AccountMovement)
            .where(AccountMovement.residential_id == residential_id, AccountMovement.apartment_id.in_(ids))
            .order_by(AccountMovement.occurred_at, AccountMovement.created_at)
        )
    ).all():
        running += m.amount_cents
        st.movements.append(MovementLine(m.occurred_at, numbers[m.apartment_id], m.type,
                                         m.description, m.amount_cents, running))
    st.movements.reverse()  # más reciente primero
    st.balance_cents = running

    for p, method in (
        await session.execute(
            select(Payment, PaymentMethod.name)
            .join(PaymentMethod, PaymentMethod.id == Payment.payment_method_id)
            .where(Payment.residential_id == residential_id, Payment.apartment_id.in_(ids))
            .order_by(Payment.paid_at.desc(), Payment.created_at.desc())
        )
    ).all():
        reversed_ = p.status == PaymentStatus.REVERSED
        st.payments.append(PaymentLine(p.id, p.paid_at, numbers[p.apartment_id], method,
                                       p.reference, p.amount_cents, reversed_))
        if not reversed_:
            st.paid_cents += p.amount_cents
    return st


def aging_bucket(oldest_due: date | None, today: date) -> str | None:
    """Antigüedad de la deuda: 1–30, 31–60, 61–90, más de 90 días."""
    if oldest_due is None:
        return None
    days = (today - oldest_due).days
    if days <= 30:
        return "1–30 días"
    if days <= 60:
        return "31–60 días"
    if days <= 90:
        return "61–90 días"
    return "Más de 90 días"


# ─── listados para «Cuotas y pagos» ─────────────────────────────────────


@dataclass
class InvoiceFilters:
    period: date | None = None  # mes (día 1)
    status: str | None = None  # pending | partially_paid | paid | overdue | void | open
    building_id: str | None = None
    search: str = ""


async def list_invoices(
    session: AsyncSession, residential_id: uuid.UUID, f: InvoiceFilters, today: date
) -> list[InvoiceLine]:
    from app.db.models import Building

    q = (select(Invoice, Apartment.number).join(Apartment, Apartment.id == Invoice.apartment_id)
         .where(Invoice.residential_id == residential_id)
         .order_by(Invoice.period.desc(), Apartment.number))
    if f.period:
        q = q.where(Invoice.period == f.period)
    if f.building_id:
        q = q.join(Building, Building.id == Apartment.building_id).where(Building.id == uuid.UUID(str(f.building_id)))
    term = (f.search or "").strip().lower()
    out = []
    for inv, number in (await session.execute(q)).all():
        overdue = inv.status != InvoiceStatus.VOID and inv.paid_cents < inv.amount_cents and inv.due_date < today
        line = InvoiceLine(inv.id, inv.number, number, inv.concept, inv.period, inv.due_date,
                           inv.amount_cents, inv.paid_cents, inv.status, overdue)
        if term and term not in number.lower() and term not in inv.number.lower() and term not in inv.concept.lower():
            continue
        if f.status == "overdue" and not overdue:
            continue
        if f.status == "open" and line.open_cents <= 0:
            continue
        if f.status in ("pending", "partially_paid") and (overdue or inv.status.value != f.status):
            continue
        if f.status in ("paid", "void") and inv.status.value != f.status:
            continue
        out.append(line)
    return out


@dataclass
class PaymentFilters:
    date_from: date | None = None
    date_to: date | None = None
    method_id: str | None = None
    search: str = ""
    include_reversed: bool = True


@dataclass
class PaymentRow:
    id: uuid.UUID
    paid_at: date
    apartment_id: uuid.UUID
    apartment: str
    payer: str | None
    method: str
    reference: str | None
    amount_cents: int
    allocated_cents: int
    reversed: bool
    reversal_reason: str | None
    receipt_document_id: uuid.UUID | None
    notes: str | None


async def list_payments(session: AsyncSession, residential_id: uuid.UUID, f: PaymentFilters) -> list[PaymentRow]:
    from app.db.models import PaymentAllocation, Resident

    q = (select(Payment, Apartment.number, PaymentMethod.name, Resident.full_name)
         .join(Apartment, Apartment.id == Payment.apartment_id)
         .join(PaymentMethod, PaymentMethod.id == Payment.payment_method_id)
         .outerjoin(Resident, Resident.id == Payment.resident_id)
         .where(Payment.residential_id == residential_id)
         .order_by(Payment.paid_at.desc(), Payment.created_at.desc()))
    if f.date_from:
        q = q.where(Payment.paid_at >= f.date_from)
    if f.date_to:
        q = q.where(Payment.paid_at <= f.date_to)
    if f.method_id:
        q = q.where(Payment.payment_method_id == uuid.UUID(str(f.method_id)))
    if not f.include_reversed:
        q = q.where(Payment.status == PaymentStatus.CONFIRMED)
    allocated = dict((await session.execute(
        select(PaymentAllocation.payment_id, func.sum(PaymentAllocation.amount_cents))
        .where(PaymentAllocation.residential_id == residential_id)
        .group_by(PaymentAllocation.payment_id))).all())
    term = (f.search or "").strip().lower()
    out = []
    for p, number, method, payer in (await session.execute(q)).all():
        if term and not any(term in (x or "").lower() for x in (number, payer, p.reference, method)):
            continue
        out.append(PaymentRow(p.id, p.paid_at, p.apartment_id, number, payer, method, p.reference,
                              p.amount_cents, int(allocated.get(p.id) or 0), p.status == PaymentStatus.REVERSED,
                              p.reversal_reason, p.receipt_document_id, p.notes))
    return out


# ─── morosidad ──────────────────────────────────────────────────────────

AGING_BUCKETS = ["1–30 días", "31–60 días", "61–90 días", "Más de 90 días"]


@dataclass
class DelinquencyFilters:
    building_id: str | None = None
    bucket: str | None = None
    min_cents: int = 0
    as_of: date | None = None  # deuda vencida a esta fecha (por defecto, hoy)


@dataclass
class DelinquentRow:
    apartment_id: uuid.UUID
    apartment: str
    building: str
    responsible: str | None
    responsible_id: uuid.UUID | None
    phone: str | None
    overdue_cents: int
    overdue_count: int
    oldest_due: date
    days: int
    bucket: str
    balance_cents: int


async def delinquency(
    session: AsyncSession, residential_id: uuid.UUID, f: DelinquencyFilters, today: date
) -> list[DelinquentRow]:
    from app.db.models import ApartmentResident, Building, Resident

    as_of = f.as_of or today
    states = await account_states(session, residential_id, as_of)
    people: dict[uuid.UUID, tuple] = {}
    for apt_id, rid, name, wa, phone, billing in (await session.execute(
            select(ApartmentResident.apartment_id, Resident.id, Resident.full_name, Resident.whatsapp_phone,
                   Resident.phone, ApartmentResident.is_billing_responsible)
            .join(Resident, Resident.id == ApartmentResident.resident_id)
            .where(ApartmentResident.residential_id == residential_id, ApartmentResident.end_date.is_(None))
            .order_by(ApartmentResident.is_billing_responsible.desc(),
                      ApartmentResident.is_primary_contact.desc()))).all():
        if apt_id not in people or billing:
            people.setdefault(apt_id, (rid, name, wa or phone))
    rows = []
    for apt_id, number, code, building_id in (await session.execute(
            select(Apartment.id, Apartment.number, Building.code, Building.id)
            .join(Building, Building.id == Apartment.building_id)
            .where(Apartment.residential_id == residential_id).order_by(Apartment.number))).all():
        st = states.get(apt_id)
        if not st or st.overdue_cents <= 0:
            continue
        if f.building_id and str(building_id).replace("-", "") != str(f.building_id).replace("-", ""):
            continue
        if st.overdue_cents < (f.min_cents or 0):
            continue
        bucket = aging_bucket(st.oldest_overdue, as_of)
        if f.bucket and bucket != f.bucket:
            continue
        rid, name, phone = people.get(apt_id, (None, None, None))
        rows.append(DelinquentRow(apt_id, number, code, name, rid, phone, st.overdue_cents, st.overdue_count,
                                  st.oldest_overdue, (as_of - st.oldest_overdue).days, bucket, st.balance_cents))
    rows.sort(key=lambda r: (-r.overdue_cents, r.apartment))
    return rows
