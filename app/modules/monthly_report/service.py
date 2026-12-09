"""Informe mensual a los residentes: qué se cobró, qué se gastó y en qué, y cómo van las obras.

Solo lleva totales del residencial: nunca quién debe. Se prepara cada mes (por defecto, el día 10,
con los datos del mes anterior), la administración lo revisa y lo envía por WhatsApp como aviso
general. El PDF completo se descarga desde el sistema.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.audit import audit
from app.db.enums import InvoiceStatus, PaymentStatus, TicketStatus
from app.db.models import (
    Campaign,
    Expense,
    Invoice,
    MonthlyReport,
    Payment,
    Residential,
    ResidentialProject,
    SupportTicket,
)
from app.lib.dates import MONTHS_ES, format_date
from app.lib.money import format_money
from app.modules.communications.service import Audience, CommunicationError, create_send
from app.modules.expenses.service import (
    SOURCES,
    MonthTotals,
    month_bounds,
    month_totals,
    petty_cash_balance,
)

DEFAULT_DAY = 10


class ReportError(Exception):
    """Error mostrado tal cual al usuario."""


def report_day(res: Residential) -> int:
    day = int(((res.settings or {}).get("monthly_report") or {}).get("day") or DEFAULT_DAY)
    return min(max(day, 1), 28)


async def save_report_day(session: AsyncSession, *, residential: Residential, actor_id: uuid.UUID, day: int) -> None:
    if not 1 <= day <= 28:
        raise ReportError("Elige un día entre el 1 y el 28.")
    res = await session.get(Residential, residential.id)
    settings = dict(res.settings or {})
    settings["monthly_report"] = {**(settings.get("monthly_report") or {}), "day": day}
    res.settings = settings
    flag_modified(res, "settings")
    residential.settings = settings
    await audit(session, action="monthly_report.config", entity_type="residential", entity_id=res.id,
                residential_id=res.id, actor_user_id=actor_id, after={"day": day})


def previous_month(today: date) -> date:
    return (today.replace(day=1) - timedelta(days=1)).replace(day=1)


def month_name(d: date) -> str:
    return f"{MONTHS_ES[d.month - 1]} {d.year}"


@dataclass
class ProjectLine:
    name: str
    status: str
    progress: int
    spent_cents: int


@dataclass
class MonthlyData:
    period: date
    residential: str
    currency: str
    billed_cents: int  # cuotas del mes
    billed_paid_cents: int  # de esas, lo ya pagado
    collected_cents: int  # todo lo cobrado en el mes (incluye deudas atrasadas)
    expenses: MonthTotals
    petty_cash_cents: int  # saldo de la caja chica al cierre del mes
    cases_opened: int
    cases_resolved: int
    projects: list[ProjectLine] = field(default_factory=list)

    @property
    def collection_rate(self) -> int | None:
        return round(100 * self.billed_paid_cents / self.billed_cents) if self.billed_cents else None

    @property
    def net_cents(self) -> int:
        return self.collected_cents - self.expenses.total_cents


async def build(session: AsyncSession, res: Residential, period: date) -> MonthlyData:
    start, end = month_bounds(period)
    rid = res.id
    billed, billed_paid = (await session.execute(
        select(func.coalesce(func.sum(Invoice.amount_cents), 0), func.coalesce(func.sum(Invoice.paid_cents), 0))
        .where(Invoice.residential_id == rid, Invoice.period == start, Invoice.status != InvoiceStatus.VOID))).one()
    collected = await session.scalar(
        select(func.coalesce(func.sum(Payment.amount_cents), 0)).where(
            Payment.residential_id == rid, Payment.status == PaymentStatus.CONFIRMED,
            Payment.paid_at >= start, Payment.paid_at <= end))
    t0 = datetime.combine(start, time.min, tzinfo=UTC)
    t1 = datetime.combine(end + timedelta(days=1), time.min, tzinfo=UTC)
    opened = await session.scalar(select(func.count()).select_from(SupportTicket).where(
        SupportTicket.residential_id == rid, SupportTicket.number > 0, SupportTicket.channel != "internal",
        SupportTicket.created_at >= t0, SupportTicket.created_at < t1))
    resolved = await session.scalar(select(func.count()).select_from(SupportTicket).where(
        SupportTicket.residential_id == rid, SupportTicket.number > 0, SupportTicket.channel != "internal",
        SupportTicket.status.in_([TicketStatus.RESOLVED, TicketStatus.CLOSED]),
        SupportTicket.updated_at >= t0, SupportTicket.updated_at < t1))

    spent_by_project = dict((await session.execute(
        select(Expense.project_id, func.sum(Expense.amount_cents)).where(
            Expense.residential_id == rid, Expense.voided_at.is_(None), Expense.project_id.is_not(None),
            Expense.spent_on >= start, Expense.spent_on <= end).group_by(Expense.project_id))).all())
    projects = []
    for p in (await session.scalars(select(ResidentialProject).where(
            ResidentialProject.residential_id == rid, ResidentialProject.visible_to_residents.is_(True),
            ResidentialProject.status != "cancelled"))).all():
        recently_done = p.status == "done" and p.finished_on and start <= p.finished_on <= end
        if p.status in ("in_progress", "paused") or recently_done or p.id in spent_by_project:
            projects.append(ProjectLine(p.name, p.status, p.progress, int(spent_by_project.get(p.id) or 0)))
    projects.sort(key=lambda x: (x.status == "done", -x.progress, x.name))

    return MonthlyData(
        period=start, residential=res.name, currency=res.currency, billed_cents=int(billed),
        billed_paid_cents=int(billed_paid), collected_cents=int(collected or 0),
        expenses=await month_totals(session, rid, start),
        petty_cash_cents=await petty_cash_balance(session, rid, until=end),
        cases_opened=int(opened or 0), cases_resolved=int(resolved or 0), projects=projects)


# ─── WhatsApp ───────────────────────────────────────────────────────────

STATUS = {"in_progress": "en curso", "paused": "pausado", "planned": "planificado", "done": "terminado"}


def whatsapp_text(d: MonthlyData, top: int = 6) -> str:
    """Resumen corto para WhatsApp. {nombre} se cambia por el nombre de cada residente."""
    money = lambda c: format_money(c, d.currency)  # noqa: E731
    lines = [f"Hola, {{nombre}}. Este es el informe de *{month_name(d.period)}* de {d.residential}:", ""]
    rate = f" ({d.collection_rate} % de las cuotas del mes)" if d.collection_rate is not None else ""
    lines.append(f"*Cobrado:* {money(d.collected_cents)}{rate}")
    lines.append(f"*Gastado:* {money(d.expenses.total_cents)}")
    for cat, total in d.expenses.by_category[:top]:
        lines.append(f"• {cat}: {money(total)}")
    rest = d.expenses.by_category[top:]
    if rest:
        lines.append(f"• Otros ({len(rest)} categorías): {money(sum(t for _, t in rest))}")
    if d.projects:
        lines += ["", "*Obras y proyectos:*"]
        for p in d.projects[:5]:
            lines.append(f"• {p.name}: {'terminado' if p.status == 'done' else f'{p.progress} %'}")
    if d.cases_opened or d.cases_resolved:
        lines += ["", f"*Averías:* {d.cases_opened} reportadas, {d.cases_resolved} resueltas."]
    lines += ["", "Si quieres el informe completo en PDF, pídelo a la administración."]
    return "\n".join(lines)


async def report_status(session: AsyncSession, residential_id: uuid.UUID, period: date
                        ) -> tuple[MonthlyReport | None, Campaign | None]:
    rep = await session.scalar(select(MonthlyReport).where(MonthlyReport.residential_id == residential_id,
                                                           MonthlyReport.period == period))
    camp = await session.get(Campaign, rep.campaign_id) if rep and rep.campaign_id else None
    return rep, camp


async def prepare_send(session: AsyncSession, *, residential: Residential, actor_id: uuid.UUID, period: date,
                       body: str, audience: Audience, today: date) -> Campaign:
    try:
        camp = await create_send(session, residential_id=residential.id, actor_id=actor_id,
                                 name=f"Informe mensual: {month_name(period)}", audience=audience, body=body,
                                 purpose="general", today=today)
    except CommunicationError as e:
        raise ReportError(str(e)) from e
    rep, _ = await report_status(session, residential.id, period)
    if rep is None:
        rep = MonthlyReport(residential_id=residential.id, period=period, created_by_id=actor_id)
        session.add(rep)
    rep.campaign_id = camp.id
    await session.flush()
    return camp


async def is_due(session: AsyncSession, res: Residential, today: date) -> date | None:
    """El mes que toca informar, si ya pasó el día del informe y no se ha preparado el envío."""
    if today.day < report_day(res):
        return None
    period = previous_month(today)
    rep, _ = await report_status(session, res.id, period)
    return None if rep and rep.campaign_id else period


# ─── PDF ────────────────────────────────────────────────────────────────


def to_pdf(d: MonthlyData) -> bytes:
    from app.modules.reports.export import _Pdf

    money = lambda c: format_money(c, d.currency)  # noqa: E731
    title = f"Informe de {month_name(d.period)}"
    pdf = _Pdf(title, d.residential, "P")
    pdf.alias_nb_pages()
    pdf.add_page()
    ink, muted, green = (19, 41, 37), (94, 110, 107), (14, 107, 92)
    pdf.set_text_color(*ink)
    pdf.set_font("DejaVu", "B", 18)
    pdf.cell(0, 10, title, new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("DejaVu", "", 10)
    pdf.set_text_color(*muted)
    pdf.cell(0, 6, f"{d.residential}. Resumen para los residentes.", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    tiles = [("Cobrado en el mes", money(d.collected_cents)),
             ("Gastado en el mes", money(d.expenses.total_cents)),
             ("Cuotas del mes pagadas", f"{d.collection_rate} %" if d.collection_rate is not None else "—"),
             ("Caja chica al cierre", money(d.petty_cash_cents))]
    w = pdf.epw / 4
    y = pdf.get_y()
    for i, (label, value) in enumerate(tiles):
        pdf.set_xy(pdf.l_margin + i * w, y)
        pdf.set_font("DejaVu", "", 8)
        pdf.set_text_color(*muted)
        pdf.cell(w - 3, 5, label)
        pdf.set_xy(pdf.l_margin + i * w, y + 5)
        pdf.set_font("DejaVu", "B", 12)
        pdf.set_text_color(*ink)
        pdf.cell(w - 3, 7, value)
    pdf.set_xy(pdf.l_margin, y + 16)

    def heading(text: str) -> None:
        pdf.ln(3)
        pdf.set_font("DejaVu", "B", 12)
        pdf.set_text_color(*ink)
        pdf.cell(0, 8, text, new_x="LMARGIN", new_y="NEXT")

    heading("En qué se gastó")
    if not d.expenses.by_category:
        pdf.set_font("DejaVu", "", 10)
        pdf.cell(0, 6, "No se registraron gastos este mes.", new_x="LMARGIN", new_y="NEXT")
    top = d.expenses.by_category[0][1] if d.expenses.by_category else 1
    for cat, total in d.expenses.by_category:
        pct = round(100 * total / d.expenses.total_cents) if d.expenses.total_cents else 0
        y = pdf.get_y()
        pdf.set_font("DejaVu", "", 10)
        pdf.set_text_color(*ink)
        pdf.cell(62, 7, cat)
        bar = 80 * total / top
        pdf.set_fill_color(*green)
        pdf.rect(pdf.l_margin + 62, y + 2, max(bar, 0.8), 3.2, style="F")
        pdf.set_x(pdf.l_margin + 146)
        pdf.cell(0, 7, f"{money(total)}  ({pct} %)", align="R", new_x="LMARGIN", new_y="NEXT")
    if d.expenses.by_source:
        pdf.set_font("DejaVu", "", 8)
        pdf.set_text_color(*muted)
        pdf.cell(0, 6, "Pagado con: " + ", ".join(f"{SOURCES.get(k, k).lower()} {money(v)}"
                                                    for k, v in d.expenses.by_source.items()),
                 new_x="LMARGIN", new_y="NEXT")

    if d.projects:
        heading("Obras y proyectos")
        for p in d.projects:
            pdf.set_font("DejaVu", "", 10)
            pdf.set_text_color(*ink)
            pdf.cell(100, 7, p.name)
            pdf.cell(40, 7, "Terminado" if p.status == "done" else f"{STATUS.get(p.status, p.status)}, {p.progress} %")
            pdf.cell(0, 7, f"Gastado en el mes: {money(p.spent_cents)}" if p.spent_cents else "", align="R",
                     new_x="LMARGIN", new_y="NEXT")

    heading("Averías")
    pdf.set_font("DejaVu", "", 10)
    pdf.cell(0, 7, f"{d.cases_opened} reportadas y {d.cases_resolved} resueltas en el mes.",
             new_x="LMARGIN", new_y="NEXT")

    pdf.ln(4)
    pdf.set_font("DejaVu", "", 8)
    pdf.set_text_color(*muted)
    pdf.multi_cell(0, 4.5, "Cobrado incluye pagos de cuotas de meses anteriores. «Cuotas del mes pagadas» es la "
                           "parte de las cuotas de este mes ya pagada a la fecha del informe. "
                           f"Preparado el {format_date(date.today())}.")
    return bytes(pdf.output())
