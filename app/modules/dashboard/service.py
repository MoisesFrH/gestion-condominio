"""Indicadores del panel principal. Todo se calcula con datos reales de la base
de datos; nada se guarda precalculado."""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.enums import ApartmentStatus, InvoiceStatus, PaymentStatus, RecordStatus
from app.db.models import (
    Apartment,
    ApartmentResident,
    Building,
    Invoice,
    Payment,
    PaymentAllocation,
    PaymentMethod,
    Resident,
)
from app.lib.dates import add_months, first_of_month, month_label


@dataclass
class Kpis:
    apartments: int = 0
    occupied: int = 0
    available: int = 0
    maintenance: int = 0
    residents: int = 0
    billed_month: int = 0  # céntimos facturados en el mes
    collected_month: int = 0  # céntimos cobrados en el mes (pagos recibidos)
    month_invoices_paid: int = 0  # de lo facturado este mes, cuánto está pagado
    outstanding: int = 0  # pendiente de cobro total (todas las cuotas abiertas)
    overdue: int = 0  # de eso, vencido
    units_up_to_date: int = 0
    units_pending: int = 0  # deben pero aún no ha vencido
    units_delinquent: int = 0  # con alguna cuota vencida

    @property
    def collection_rate(self) -> float | None:
        if not self.billed_month:
            return None
        return self.month_invoices_paid / self.billed_month


@dataclass
class Activity:
    when: datetime | date
    icon: str
    title: str
    detail: str
    amount: int | None = None


@dataclass
class Unit:
    """Un apartamento en el mapa del dashboard."""

    building: str
    floor: int
    number: str
    state: str  # paid | pending | overdue | vacant | maintenance
    owed: int = 0
    id: str = ""  # hex, para enlazar a la ficha
    overdue: int = 0  # importe vencido
    overdue_count: int = 0  # cuotas vencidas
    overdue_since: date | None = None  # vencimiento de la cuota impaga más antigua
    responsible: str = ""  # responsable de pago
    building_name: str = ""
    building_id: str = ""  # hex
    month_billed: int = 0  # cuota del mes en curso
    month_paid: int = 0  # lo pagado de esa cuota


@dataclass
class Dashboard:
    month: date
    kpis: Kpis
    months: list[str] = field(default_factory=list)
    billed_series: list[int] = field(default_factory=list)
    collected_series: list[int] = field(default_factory=list)
    recent_payments: list[Activity] = field(default_factory=list)
    recent_invoices: list[Activity] = field(default_factory=list)
    recent_residents: list[Activity] = field(default_factory=list)
    units: list[Unit] = field(default_factory=list)


async def build_dashboard(session: AsyncSession, residential_id: uuid.UUID, today: date,
                          *, historic: bool = False) -> Dashboard:
    """Situación del residencial en la fecha ``today``.

    Con ``historic=True`` (una fecha pasada) solo cuentan las cuotas emitidas hasta ese día y los pagos
    con fecha hasta ese día (incluidos los que se revirtieron después). Los apartamentos y residentes
    son los de hoy: su historial no se guarda.
    """
    month = first_of_month(today)
    k = Kpis()

    # ─── apartamentos y residentes ─────────────────────────────────────
    rows = (
        await session.execute(
            select(Apartment.status, func.count())
            .where(Apartment.residential_id == residential_id)
            .group_by(Apartment.status)
        )
    ).all()
    by_status = {s: n for s, n in rows}
    k.occupied = by_status.get(ApartmentStatus.OCCUPIED, 0)
    k.available = by_status.get(ApartmentStatus.AVAILABLE, 0)
    k.maintenance = by_status.get(ApartmentStatus.MAINTENANCE, 0)
    k.apartments = k.occupied + k.available + k.maintenance
    k.residents = await session.scalar(
        select(func.count()).where(
            Resident.residential_id == residential_id, Resident.status == RecordStatus.ACTIVE
        )
    ) or 0

    # ─── cuotas ────────────────────────────────────────────────────────
    rows = (
        await session.execute(
            select(Invoice.id, Invoice.apartment_id, Invoice.period, Invoice.amount_cents, Invoice.paid_cents,
                   Invoice.due_date)
            .where(Invoice.residential_id == residential_id, Invoice.status != InvoiceStatus.VOID,
                   Invoice.issue_date <= today)
        )
    ).all()
    if historic:
        # Lo pagado de cada cuota hasta esa fecha, a partir de los repartos de cada pago.
        paid_then: dict[uuid.UUID, int] = defaultdict(int)
        for inv_id, amount in (await session.execute(
            select(PaymentAllocation.invoice_id, PaymentAllocation.amount_cents)
            .join(Payment, Payment.id == PaymentAllocation.payment_id)
            .where(PaymentAllocation.residential_id == residential_id, Payment.paid_at <= today,
                   _valid_on(today))
        )).all():
            paid_then[inv_id] += amount
        invoices = [(apt, period, amount, min(paid_then.get(inv_id, 0), amount), due)
                    for inv_id, apt, period, amount, _paid, due in rows]
    else:
        invoices = [(apt, period, amount, paid, due) for _id, apt, period, amount, paid, due in rows]
    start = add_months(month, -11)
    billed_by_month: dict[date, int] = defaultdict(int)
    unit_state: dict[uuid.UUID, str] = {}
    for apt, period, amount, paid, due in invoices:
        if period >= start:
            billed_by_month[period] += amount
        if period == month:
            k.billed_month += amount
            k.month_invoices_paid += paid
        open_amount = amount - paid
        if open_amount > 0:
            k.outstanding += open_amount
            if due < today:
                k.overdue += open_amount
                unit_state[apt] = "delinquent"
            elif unit_state.get(apt) != "delinquent":
                unit_state[apt] = "pending"
    k.units_delinquent = sum(1 for v in unit_state.values() if v == "delinquent")
    k.units_pending = sum(1 for v in unit_state.values() if v == "pending")
    billed_units = {apt for apt, *_ in invoices}
    k.units_up_to_date = len(billed_units) - k.units_delinquent - k.units_pending

    # ─── pagos ─────────────────────────────────────────────────────────
    payments = (
        await session.execute(
            select(Payment.paid_at, Payment.amount_cents).where(
                Payment.residential_id == residential_id,
                _valid_on(today) if historic else Payment.status == PaymentStatus.CONFIRMED,
                Payment.paid_at >= start,
                Payment.paid_at <= today,
            )
        )
    ).all()
    collected_by_month: dict[date, int] = defaultdict(int)
    for paid_at, amount in payments:
        collected_by_month[first_of_month(paid_at)] += amount
    k.collected_month = collected_by_month.get(month, 0)

    d = Dashboard(month=month, kpis=k)
    for i in range(12):
        m = add_months(start, i)
        d.months.append(month_label(m, short=True))
        d.billed_series.append(billed_by_month.get(m, 0))
        d.collected_series.append(collected_by_month.get(m, 0))

    # ─── mapa de apartamentos ──────────────────────────────────────────
    owed: dict[uuid.UUID, int] = defaultdict(int)
    overdue: dict[uuid.UUID, int] = defaultdict(int)
    overdue_count: dict[uuid.UUID, int] = defaultdict(int)
    overdue_since: dict[uuid.UUID, date] = {}
    month_billed: dict[uuid.UUID, int] = defaultdict(int)
    month_paid: dict[uuid.UUID, int] = defaultdict(int)
    for apt, period, amount, paid, due in invoices:
        if period == month:
            month_billed[apt] += amount
            month_paid[apt] += paid
        open_amount = max(amount - paid, 0)
        owed[apt] += open_amount
        if open_amount and due < today:
            overdue[apt] += open_amount
            overdue_count[apt] += 1
            overdue_since[apt] = min(due, overdue_since.get(apt, due))
    responsible = {
        apt_id: name for apt_id, name in (await session.execute(
            select(ApartmentResident.apartment_id, Resident.full_name)
            .join(Resident, Resident.id == ApartmentResident.resident_id)
            .where(ApartmentResident.residential_id == residential_id,
                   ApartmentResident.is_billing_responsible.is_(True),
                   ApartmentResident.end_date.is_(None))
            .order_by(ApartmentResident.start_date)
        )).all()
    }
    for apt_id, number, floor, status, code, building_name, building_id in (
        await session.execute(
            select(Apartment.id, Apartment.number, Apartment.floor, Apartment.status, Building.code,
                   Building.name, Building.id)
            .join(Building, Building.id == Apartment.building_id)
            .where(Apartment.residential_id == residential_id)
            .order_by(Building.code, Apartment.floor.desc(), Apartment.number)
        )
    ).all():
        if status == ApartmentStatus.MAINTENANCE:
            state = "maintenance"
        elif status == ApartmentStatus.AVAILABLE or apt_id not in billed_units:
            state = "vacant"
        else:
            state = {"delinquent": "overdue", "pending": "pending"}.get(unit_state.get(apt_id, ""), "paid")
        d.units.append(Unit(code, floor or 0, number, state, owed.get(apt_id, 0), apt_id.hex,
                            overdue.get(apt_id, 0), overdue_count.get(apt_id, 0), overdue_since.get(apt_id),
                            responsible.get(apt_id, ""), building_name, building_id.hex,
                            month_billed.get(apt_id, 0), month_paid.get(apt_id, 0)))

    # ─── actividad reciente ────────────────────────────────────────────
    for p, number, method in (
        await session.execute(
            select(Payment, Apartment.number, PaymentMethod.name)
            .join(Apartment, Apartment.id == Payment.apartment_id)
            .join(PaymentMethod, PaymentMethod.id == Payment.payment_method_id)
            .where(Payment.residential_id == residential_id, Payment.paid_at <= today)
            .order_by(Payment.paid_at.desc(), Payment.created_at.desc())
            .limit(6)
        )
    ).all():
        reversed_ = ", revertido" if p.status == PaymentStatus.REVERSED else ""
        d.recent_payments.append(
            Activity(p.paid_at, "payments", f"Apto. {number}", f"{method}{reversed_}", p.amount_cents)
        )
    for inv, number in (
        await session.execute(
            select(Invoice, Apartment.number)
            .join(Apartment, Apartment.id == Invoice.apartment_id)
            .where(Invoice.residential_id == residential_id, Invoice.issue_date <= today)
            .order_by(Invoice.issue_date.desc(), Invoice.number.desc())
            .limit(6)
        )
    ).all():
        d.recent_invoices.append(
            Activity(inv.issue_date, "receipt_long", f"Apto. {number}", inv.concept, inv.amount_cents)
        )
    for r in (
        await session.scalars(
            select(Resident)
            .where(Resident.residential_id == residential_id,
                   Resident.registered_at < datetime.combine(today + timedelta(days=1), time.min))
            .order_by(Resident.registered_at.desc())
            .limit(6)
        )
    ).all():
        d.recent_residents.append(Activity(r.registered_at, "person_add", r.full_name, r.email or r.phone or ""))
    return d


def _valid_on(day: date):
    """Pago vigente ese día: confirmado, o revertido después de esa fecha."""
    return or_(Payment.status == PaymentStatus.CONFIRMED,
               and_(Payment.status == PaymentStatus.REVERSED,
                    Payment.reversed_at >= datetime.combine(day + timedelta(days=1), time.min)))
