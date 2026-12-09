"""Informes. Cada informe se construye con datos reales y se devuelve como un
``Report`` genérico (columnas + filas + totales), que la pantalla muestra y los
exportadores convierten a Excel o PDF sin saber de qué informe se trata."""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import func, select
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
    Residential,
)
from app.lib.dates import add_months, first_of_month, format_date, month_label
from app.modules.ledger.service import (
    AGING_BUCKETS,
    MOVEMENT_LABELS,
    DelinquencyFilters,
    InvoiceFilters,
    build_statement,
    delinquency,
    list_invoices,
)
from app.modules.reports.charts import SEQUENTIAL, Chart, cents, fold_series
from app.modules.residents.service import RELATION_LABELS, display_phone, links


class ReportError(Exception):
    pass


@dataclass
class Column:
    key: str
    label: str
    kind: str = "text"  # text | money | int | pct | date


@dataclass
class Report:
    title: str
    subtitle: str
    columns: list[Column]
    rows: list[dict]
    totals: dict | None = None
    summary: list[tuple[str, str]] = field(default_factory=list)  # pares (etiqueta, valor ya formateado)
    notes: list[str] = field(default_factory=list)
    currency: str = "DOP"
    file_stem: str = "informe"
    charts: list[Chart] = field(default_factory=list)


REPORTS = {
    "ingresos": ("Ingresos", "Pagos recibidos por mes y método de pago."),
    "pendientes": ("Cuotas pendientes", "Todas las cuotas con saldo por cobrar."),
    "morosidad": ("Morosidad", "Deuda vencida por apartamento y antigüedad."),
    "estado_cuenta": ("Estado de cuenta", "Movimientos y saldo de un apartamento."),
    "pagos_residente": ("Pagos de un residente", "Historial de pagos de los apartamentos de un residente."),
    "anual": ("Resumen anual", "Facturado y cobrado mes a mes durante un año."),
    "comparativa": ("Comparativa", "Dos meses frente a frente."),
    "ocupacion": ("Ocupación", "Apartamentos ocupados, disponibles y en mantenimiento."),
}


def _pct(part: int, total: int) -> float | None:
    return round(part / total * 100, 1) if total else None


# ─── 1. Ingresos ────────────────────────────────────────────────────────


async def income_report(session: AsyncSession, res: Residential, date_from: date, date_to: date) -> Report:
    if date_from > date_to:
        raise ReportError("La fecha inicial es posterior a la final.")
    methods = (await session.scalars(select(PaymentMethod).where(PaymentMethod.residential_id == res.id)
                                     .order_by(PaymentMethod.sort_order))).all()
    data: dict[date, dict] = {}
    for paid_at, method_id, amount in (await session.execute(
            select(Payment.paid_at, Payment.payment_method_id, Payment.amount_cents).where(
                Payment.residential_id == res.id, Payment.status == PaymentStatus.CONFIRMED,
                Payment.paid_at >= date_from, Payment.paid_at <= date_to))).all():
        m = first_of_month(paid_at)
        row = data.setdefault(m, {"count": 0, "total": 0, **{str(x.id): 0 for x in methods}})
        row["count"] += 1
        row["total"] += amount
        row[str(method_id)] += amount
    cols = [Column("month", "Mes"), Column("count", "Pagos", "int")]
    cols += [Column(str(m.id), m.name, "money") for m in methods]
    cols.append(Column("total", "Total", "money"))
    rows = []
    m = first_of_month(date_from)
    while m <= date_to:
        r = data.get(m, {"count": 0, "total": 0, **{str(x.id): 0 for x in methods}})
        rows.append({"month": month_label(m).capitalize(), **r})
        m = add_months(m, 1)
    totals = {"month": "Total", **{c.key: sum(r[c.key] for r in rows) for c in cols[1:]}}
    rep = Report("Ingresos", f"Pagos recibidos del {format_date(date_from)} al {format_date(date_to)}",
                  cols, rows, totals, currency=res.currency,
                  notes=["No incluye pagos revertidos."], file_stem=f"ingresos_{date_from:%Y%m%d}_{date_to:%Y%m%d}")
    months = [r["month"][:3] + " " + r["month"][-2:] for r in rows]
    by_method = fold_series([(m.name, cents([r[str(m.id)] for r in rows])) for m in methods])
    if by_method:
        rep.charts.append(Chart("Ingresos por mes y método de pago", "stacked" if len(by_method) > 1 else "bar",
                                months, by_method))
    return rep


# ─── 2. Cuotas pendientes ───────────────────────────────────────────────


async def pending_report(session: AsyncSession, res: Residential, today: date) -> Report:
    lines = await list_invoices(session, res.id, InvoiceFilters(status="open"), today)
    lines.sort(key=lambda i: (i.apartment, i.due_date))
    rows = [{"apt": i.apartment, "number": i.number, "concept": i.concept, "due": i.due_date,
             "amount": i.amount_cents, "paid": i.paid_cents, "open": i.open_cents,
             "state": "Vencida" if i.overdue else "Por vencer"} for i in lines]
    cols = [Column("apt", "Apto."), Column("number", "Nº"), Column("concept", "Concepto"),
            Column("due", "Vence", "date"), Column("amount", "Importe", "money"), Column("paid", "Pagado", "money"),
            Column("open", "Pendiente", "money"), Column("state", "Estado")]
    overdue = sum(r["open"] for r in rows if r["state"] == "Vencida")
    total = sum(r["open"] for r in rows)
    rep = Report("Cuotas pendientes", f"Situación al {format_date(today)}", cols, rows,
                  {"apt": "Total", "amount": sum(r["amount"] for r in rows), "paid": sum(r["paid"] for r in rows),
                   "open": total},
                  summary=[("Pendiente total", _m(total, res)), ("Vencido", _m(overdue, res)),
                           ("Por vencer", _m(total - overdue, res)), ("Cuotas", str(len(rows)))],
                  currency=res.currency, file_stem=f"cuotas_pendientes_{today:%Y%m%d}")
    per_apt: dict[str, int] = defaultdict(int)
    for r in rows:
        per_apt[r["apt"]] += r["open"]
    top = sorted(per_apt.items(), key=lambda x: -x[1])[:10]
    if top:
        rep.charts.append(Chart("Apartamentos con más pendiente", "hbar", [a for a, _ in top],
                                [("Pendiente", cents([v for _, v in top]))]))
    return rep


def _m(cents: int, res: Residential) -> str:
    from app.lib.money import format_money
    return format_money(cents, res.currency)


# ─── 3. Morosidad ───────────────────────────────────────────────────────


async def delinquency_report(session: AsyncSession, res: Residential, today: date,
                             building_id: str | None = None, min_cents: int = 0) -> Report:
    data = await delinquency(session, res.id, DelinquencyFilters(building_id, None, min_cents), today)
    rows = [{"apt": r.apartment, "who": r.responsible or "—", "phone": display_phone(r.phone),
             "count": r.overdue_count, "overdue": r.overdue_cents, "since": r.oldest_due, "days": r.days,
             "bucket": r.bucket} for r in data]
    cols = [Column("apt", "Apto."), Column("who", "Responsable"), Column("phone", "Teléfono"),
            Column("count", "Cuotas", "int"), Column("overdue", "Vencido", "money"), Column("since", "Desde", "date"),
            Column("days", "Días", "int"), Column("bucket", "Antigüedad")]
    summary = [("Total vencido", _m(sum(r["overdue"] for r in rows), res)), ("Apartamentos", str(len(rows)))]
    for b in AGING_BUCKETS:
        part = [r for r in rows if r["bucket"] == b]
        summary.append((b, f"{_m(sum(r['overdue'] for r in part), res)} ({len(part)})"))
    rep = Report("Morosidad", f"Deuda vencida al {format_date(today)}", cols, rows,
                  {"apt": "Total", "count": sum(r["count"] for r in rows), "overdue": sum(r["overdue"] for r in rows)},
                  summary=summary, currency=res.currency, file_stem=f"morosidad_{today:%Y%m%d}")
    if rows:
        by_bucket = [sum(r["overdue"] for r in rows if r["bucket"] == b) for b in AGING_BUCKETS]
        rep.charts.append(Chart("Deuda vencida por antigüedad", "bar", AGING_BUCKETS,
                                [("Vencido", cents(by_bucket))], point_colors=SEQUENTIAL,
                                note="Más oscuro = deuda más antigua."))
        top = rows[:10]
        rep.charts.append(Chart("Los apartamentos que más deben", "hbar", [r["apt"] for r in top],
                                [("Vencido", cents([r["overdue"] for r in top]))],
                                point_colors=[SEQUENTIAL[AGING_BUCKETS.index(r["bucket"])] for r in top]))
    return rep


# ─── 4. Estado de cuenta ────────────────────────────────────────────────


async def statement_report(session: AsyncSession, res: Residential, apartment_id: uuid.UUID, today: date) -> Report:
    apt = await session.get(Apartment, apartment_id)
    if apt is None or apt.residential_id != res.id:
        raise ReportError("Elige un apartamento.")
    st = await build_statement(session, res.id, [apt.id], today)
    people = [lv for lv in await links(session, res.id, apartment_id=apt.id, include_past=False)]
    rows = [{"date": m.occurred_at, "type": MOVEMENT_LABELS[m.type], "desc": m.description,
             "charge": m.amount_cents if m.amount_cents > 0 else None,
             "credit": -m.amount_cents if m.amount_cents < 0 else None, "running": m.running_cents}
            for m in reversed(st.movements)]
    cols = [Column("date", "Fecha", "date"), Column("type", "Tipo"), Column("desc", "Concepto"),
            Column("charge", "Cargo", "money"), Column("credit", "Abono", "money"), Column("running", "Saldo", "money")]
    holder = ", ".join(f"{p.resident} ({RELATION_LABELS[p.relation].lower()})" for p in people) or "—"
    summary = [("Saldo pendiente", _m(max(st.balance_cents, 0), res) if st.balance_cents >= 0
                else f"{_m(-st.balance_cents, res)} a favor"),
               ("Total facturado", _m(st.billed_cents, res)), ("Total pagado", _m(st.paid_cents, res)),
               ("Vencido", f"{_m(st.overdue_cents, res)} ({st.overdue_count} cuotas)"),
               ("Próximo vencimiento", f"{format_date(st.next_due.due_date)}: {_m(st.next_due.open_cents, res)}"
                if st.next_due else "Nada pendiente")]
    rep = Report(f"Estado de cuenta {apt.number}", f"Residentes: {holder}. Al {format_date(today)}", cols, rows,
                  summary=summary, currency=res.currency, file_stem=f"estado_cuenta_{apt.number}_{today:%Y%m%d}")
    if rows:
        rep.charts.append(Chart("Evolución del saldo", "line", [r["date"].strftime("%d/%m/%y") for r in rows],
                                [("Saldo", cents([r["running"] for r in rows]))],
                                note="Sube con cada cuota y baja con cada pago."))
    return rep


# ─── 5. Pagos de un residente ───────────────────────────────────────────


async def resident_payments_report(session: AsyncSession, res: Residential, resident_id: uuid.UUID,
                                   today: date) -> Report:
    r = await session.get(Resident, resident_id)
    if r is None or r.residential_id != res.id:
        raise ReportError("Elige un residente.")
    periods = await links(session, res.id, resident_id=r.id)
    if not periods:
        raise ReportError("Este residente no está ni ha estado vinculado a ningún apartamento.")
    rows = []
    for lv in periods:
        until = lv.end_date or today
        for p, method in (await session.execute(
                select(Payment, PaymentMethod.name).join(PaymentMethod, PaymentMethod.id == Payment.payment_method_id)
                .where(Payment.residential_id == res.id, Payment.apartment_id == lv.apartment_id,
                       Payment.paid_at >= lv.start_date, Payment.paid_at <= until))).all():
            rows.append({"date": p.paid_at, "apt": lv.apartment, "method": method, "ref": p.reference or "—",
                         "amount": p.amount_cents if p.status == PaymentStatus.CONFIRMED else 0,
                         "state": "Revertido" if p.status == PaymentStatus.REVERSED else "Confirmado"})
    rows.sort(key=lambda x: x["date"], reverse=True)
    cols = [Column("date", "Fecha", "date"), Column("apt", "Apto."), Column("method", "Método"),
            Column("ref", "Referencia"), Column("amount", "Importe", "money"), Column("state", "Estado")]
    rep = Report(f"Pagos de {r.full_name}", "Pagos de sus apartamentos mientras ha vivido en ellos", cols, rows,
                  {"date": "Total", "amount": sum(x["amount"] for x in rows)}, currency=res.currency,
                  notes=["Los pagos revertidos aparecen con importe 0."],
                  file_stem=f"pagos_{r.full_name.split()[0].lower()}_{today:%Y%m%d}")
    per_month: dict[date, int] = defaultdict(int)
    for x in rows:
        per_month[first_of_month(x["date"])] += x["amount"]
    if per_month:
        ms = sorted(per_month)
        rep.charts.append(Chart("Pagos por mes", "bar", [month_label(m, short=True) for m in ms],
                                [("Pagado", cents([per_month[m] for m in ms]))]))
    return rep


# ─── 6. Resumen anual ───────────────────────────────────────────────────


async def annual_report(session: AsyncSession, res: Residential, year: int) -> Report:
    start, end = date(year, 1, 1), date(year, 12, 31)
    billed: dict[date, int] = defaultdict(int)
    billed_paid: dict[date, int] = defaultdict(int)
    for period, amount, paid in (await session.execute(
            select(Invoice.period, Invoice.amount_cents, Invoice.paid_cents).where(
                Invoice.residential_id == res.id, Invoice.status != InvoiceStatus.VOID,
                Invoice.period >= start, Invoice.period <= end))).all():
        billed[period] += amount
        billed_paid[period] += paid
    collected: dict[date, int] = defaultdict(int)
    for paid_at, amount in (await session.execute(
            select(Payment.paid_at, Payment.amount_cents).where(
                Payment.residential_id == res.id, Payment.status == PaymentStatus.CONFIRMED,
                Payment.paid_at >= start, Payment.paid_at <= end))).all():
        collected[first_of_month(paid_at)] += amount
    rows = []
    for i in range(12):
        m = date(year, i + 1, 1)
        rows.append({"month": month_label(m).capitalize(), "billed": billed[m], "collected": collected[m],
                     "billed_paid": billed_paid[m], "open": billed[m] - billed_paid[m],
                     "rate": _pct(billed_paid[m], billed[m])})
    tb, tp = sum(r["billed"] for r in rows), sum(r["billed_paid"] for r in rows)
    cols = [Column("month", "Mes"), Column("billed", "Facturado", "money"),
            Column("collected", "Cobrado en el mes", "money"), Column("billed_paid", "Pagado de lo facturado", "money"),
            Column("open", "Aún pendiente", "money"), Column("rate", "% recaudación", "pct")]
    rep = Report(f"Resumen anual {year}", f"Del 1 de enero al 31 de diciembre de {year}", cols, rows,
                  {"month": "Total", "billed": tb, "collected": sum(r["collected"] for r in rows),
                   "billed_paid": tp, "open": tb - tp, "rate": _pct(tp, tb)},
                  summary=[("Facturado", _m(tb, res)), ("Cobrado", _m(sum(r["collected"] for r in rows), res)),
                           ("Recaudación", f"{_pct(tp, tb) or 0} %")],
                  notes=["«Cobrado en el mes» son los pagos recibidos ese mes, incluidos atrasos. «Pagado de lo "
                         "facturado» es cuánto de las cuotas de ese mes se ha pagado hasta hoy."],
                  currency=res.currency, file_stem=f"resumen_anual_{year}")
    short = [month_label(date(year, i + 1, 1), short=True) for i in range(12)]
    rep.charts.append(Chart("Facturado y cobrado por mes", "bar", short,
                            [("Facturado", cents([r["billed"] for r in rows])),
                             ("Cobrado en el mes", cents([r["collected"] for r in rows]))]))
    rep.charts.append(Chart("Porcentaje de recaudación de las cuotas de cada mes", "line", short,
                            [("% recaudación", [r["rate"] for r in rows])], unit="pct"))
    return rep


# ─── 7. Comparativa ─────────────────────────────────────────────────────


async def _overdue_at(session: AsyncSession, residential_id: uuid.UUID, as_of: date) -> tuple[int, int]:
    """Deuda vencida y apartamentos morosos tal como estaban en una fecha pasada."""
    paid_by_invoice: dict[uuid.UUID, int] = defaultdict(int)
    for inv_id, amount in (await session.execute(
            select(PaymentAllocation.invoice_id, PaymentAllocation.amount_cents)
            .join(Payment, Payment.id == PaymentAllocation.payment_id)
            .where(PaymentAllocation.residential_id == residential_id, Payment.status == PaymentStatus.CONFIRMED,
                   Payment.paid_at <= as_of))).all():
        paid_by_invoice[inv_id] += amount
    total, apts = 0, set()
    for inv_id, apt_id, amount in (await session.execute(
            select(Invoice.id, Invoice.apartment_id, Invoice.amount_cents).where(
                Invoice.residential_id == residential_id, Invoice.status != InvoiceStatus.VOID,
                Invoice.due_date < as_of))).all():
        open_ = amount - paid_by_invoice.get(inv_id, 0)
        if open_ > 0:
            total += open_
            apts.add(apt_id)
    return total, len(apts)


async def _month_figures(session: AsyncSession, residential_id: uuid.UUID, month: date, today: date) -> dict:
    end = min(add_months(month, 1) - timedelta(days=1), today)
    billed = await session.scalar(select(func.coalesce(func.sum(Invoice.amount_cents), 0)).where(
        Invoice.residential_id == residential_id, Invoice.status != InvoiceStatus.VOID, Invoice.period == month)) or 0
    billed_paid = await session.scalar(select(func.coalesce(func.sum(Invoice.paid_cents), 0)).where(
        Invoice.residential_id == residential_id, Invoice.status != InvoiceStatus.VOID, Invoice.period == month)) or 0
    collected, n = (await session.execute(select(func.coalesce(func.sum(Payment.amount_cents), 0), func.count()).where(
        Payment.residential_id == residential_id, Payment.status == PaymentStatus.CONFIRMED,
        Payment.paid_at >= month, Payment.paid_at <= end))).one()
    overdue, delinquent = await _overdue_at(session, residential_id, end)
    return {"billed": int(billed), "collected": int(collected), "payments": int(n), "rate": _pct(int(billed_paid), int(billed)),
            "overdue": overdue, "delinquent": delinquent}


async def compare_report(session: AsyncSession, res: Residential, month_a: date, month_b: date,
                         today: date) -> Report:
    a, b = first_of_month(month_a), first_of_month(month_b)
    fa, fb = await _month_figures(session, res.id, a, today), await _month_figures(session, res.id, b, today)
    la, lb = month_label(a).capitalize(), month_label(b).capitalize()
    metrics = [("billed", "Facturado", "money"), ("collected", "Cobrado en el mes", "money"),
               ("payments", "Pagos recibidos", "int"), ("rate", "% recaudación de las cuotas del mes", "pct"),
               ("overdue", "Deuda vencida al cierre del mes (o a hoy)", "money"),
               ("delinquent", "Apartamentos con deuda vencida al cierre (o a hoy)", "int")]
    rows = []
    for key, label, kind in metrics:
        va, vb = fa[key], fb[key]
        diff = None if va is None or vb is None else round(vb - va, 1) if kind == "pct" else vb - va
        rows.append({"metric": label, "a": va, "b": vb, "diff": diff, "_kind": kind})
    cols = [Column("metric", "Indicador"), Column("a", la, "auto"), Column("b", lb, "auto"),
            Column("diff", "Diferencia", "auto")]
    rep = Report("Comparativa", f"{la} frente a {lb}", cols, rows, currency=res.currency,
                  notes=["La deuda al cierre se calcula con los pagos registrados hasta el último día de cada mes."],
                  file_stem=f"comparativa_{a:%Y%m}_{b:%Y%m}")
    money = [r for r in rows if r["_kind"] == "money"]
    rep.charts.append(Chart("Comparación de importes", "bar", [r["metric"].split(" (")[0] for r in money],
                            [(la, cents([r["a"] for r in money])), (lb, cents([r["b"] for r in money]))]))
    return rep


# ─── 8. Ocupación ───────────────────────────────────────────────────────


async def occupancy_report(session: AsyncSession, res: Residential, today: date) -> Report:
    rows = []
    for b in (await session.scalars(select(Building).where(Building.residential_id == res.id)
                                    .order_by(Building.code))).all():
        counts = dict((await session.execute(select(Apartment.status, func.count()).where(
            Apartment.building_id == b.id).group_by(Apartment.status))).all())
        total = sum(counts.values())
        people = await session.scalar(select(func.count(func.distinct(ApartmentResident.resident_id)))
                                      .join(Apartment, Apartment.id == ApartmentResident.apartment_id)
                                      .join(Resident, Resident.id == ApartmentResident.resident_id)
                                      .where(Apartment.building_id == b.id, ApartmentResident.end_date.is_(None),
                                             Resident.status == RecordStatus.ACTIVE))
        occ = counts.get(ApartmentStatus.OCCUPIED, 0)
        rows.append({"building": b.name, "total": total, "occupied": occ,
                     "available": counts.get(ApartmentStatus.AVAILABLE, 0),
                     "maintenance": counts.get(ApartmentStatus.MAINTENANCE, 0), "rate": _pct(occ, total),
                     "residents": people or 0})
    cols = [Column("building", "Edificio"), Column("total", "Apartamentos", "int"), Column("occupied", "Ocupados", "int"),
            Column("available", "Disponibles", "int"), Column("maintenance", "Mantenimiento", "int"),
            Column("rate", "% ocupación", "pct"), Column("residents", "Residentes activos", "int")]
    t = {k: sum(r[k] for r in rows) for k in ("total", "occupied", "available", "maintenance", "residents")}
    rep = Report("Ocupación", f"Situación al {format_date(today)}", cols, rows,
                  {"building": "Total", **t, "rate": _pct(t["occupied"], t["total"])},
                  currency=res.currency, file_stem=f"ocupacion_{today:%Y%m%d}")
    if rows:
        rep.charts.append(Chart("Ocupación por edificio", "stacked", [r["building"] for r in rows],
                                [("Ocupados", [r["occupied"] for r in rows]), ("Disponibles", [r["available"] for r in rows]),
                                 ("Mantenimiento", [r["maintenance"] for r in rows])], unit="int"))
    return rep
