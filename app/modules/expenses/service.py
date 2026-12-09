"""Gastos de la administración y caja chica.

- Un gasto es una salida de dinero del residencial: materiales, servicios, pagos a suplidores…
  Nunca se borra: se anula con un motivo.
- Si se pagó con la caja chica, deja además un movimiento que descuenta su saldo. La caja se repone
  con «reposiciones» y se cuadra con un «arqueo» (lo que hay contado en la caja).
- Un gasto puede ir ligado a una tarea interna o avería (caso) y a un proyecto, para saber cuánto
  costó cada cosa.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.audit import audit
from app.db.enums import DocumentKind
from app.db.models import (
    Document,
    Expense,
    PettyCashMovement,
    Residential,
    ResidentialProject,
    SupportTicket,
    User,
)
from app.lib import storage
from app.lib.money import format_money

DEFAULT_CATEGORIES = [
    "Mantenimiento y reparaciones", "Materiales e insumos", "Limpieza", "Jardinería", "Seguridad",
    "Electricidad", "Agua", "Gas", "Personal", "Administración", "Otros",
]
SOURCES = {"petty_cash": "Caja chica", "bank": "Cuenta del residencial", "other": "Otro"}


class ExpenseError(Exception):
    """Error mostrado tal cual al usuario."""


@dataclass
class ExpenseConfig:
    categories: list[str]
    petty_cash_fund_cents: int  # fondo fijo de la caja chica (0 = sin definir)


def expense_config(res: Residential) -> ExpenseConfig:
    raw = (res.settings or {}).get("expenses") or {}
    cats = [c for c in raw.get("categories") or [] if isinstance(c, str) and c.strip()] or list(DEFAULT_CATEGORIES)
    return ExpenseConfig(cats, int(raw.get("petty_cash_fund_cents") or 0))


async def save_expense_config(session: AsyncSession, *, residential: Residential, actor_id: uuid.UUID,
                              categories: list[str], fund_cents: int) -> None:
    cats: list[str] = []
    for c in categories:
        c = (c or "").strip()[:60]
        if c and c.lower() not in {x.lower() for x in cats}:
            cats.append(c)
    if not cats:
        raise ExpenseError("Deja al menos una categoría de gasto.")
    if fund_cents < 0:
        raise ExpenseError("El fondo de la caja chica no puede ser negativo.")
    res = await session.get(Residential, residential.id)
    settings = dict(res.settings or {})
    settings["expenses"] = {"categories": cats, "petty_cash_fund_cents": fund_cents}
    res.settings = settings
    flag_modified(res, "settings")
    residential.settings = settings
    await audit(session, action="expenses.config", entity_type="residential", entity_id=res.id,
                residential_id=res.id, actor_user_id=actor_id, after=settings["expenses"])


# ─── gastos ─────────────────────────────────────────────────────────────


@dataclass
class ExpenseData:
    spent_on: date
    description: str
    category: str
    amount_cents: int
    supplier: str | None = None
    source: str = "bank"
    ticket_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None


@dataclass
class Receipt:
    file_name: str
    content: bytes


async def petty_cash_balance(session: AsyncSession, residential_id: uuid.UUID, until: date | None = None) -> int:
    q = select(func.coalesce(func.sum(PettyCashMovement.amount_cents), 0)).where(
        PettyCashMovement.residential_id == residential_id)
    if until is not None:
        q = q.where(PettyCashMovement.occurred_on <= until)
    return int(await session.scalar(q))


async def _store(session: AsyncSession, residential_id: uuid.UUID, receipt: Receipt, actor_id) -> uuid.UUID:
    try:
        stored = storage.save(residential_id, receipt.file_name, receipt.content)
    except storage.StorageError as e:
        raise ExpenseError(str(e)) from None
    doc = Document(residential_id=residential_id, kind=DocumentKind.OTHER, storage_key=stored.key,
                   file_name=receipt.file_name[:255], mime_type=stored.mime, size_bytes=stored.size,
                   sha256=stored.sha256, uploaded_by_id=actor_id)
    session.add(doc)
    await session.flush()
    return doc.id


async def create_expense(session: AsyncSession, *, residential: Residential, actor_id: uuid.UUID,
                         data: ExpenseData, today: date, receipt: Receipt | None = None) -> Expense:
    rid = residential.id
    description = (data.description or "").strip()
    if not description:
        raise ExpenseError("Describe el gasto (por ejemplo, «Pintura para el lobby»).")
    if not (data.category or "").strip():
        raise ExpenseError("Elige la categoría del gasto.")
    if data.amount_cents <= 0:
        raise ExpenseError("El monto debe ser mayor que cero.")
    if data.spent_on > today:
        raise ExpenseError("La fecha del gasto no puede ser futura.")
    if data.source not in SOURCES:
        raise ExpenseError("Indica cómo se pagó.")
    if data.ticket_id:
        t = await session.get(SupportTicket, data.ticket_id)
        if t is None or t.residential_id != rid:
            raise ExpenseError("Caso no encontrado.")
    if data.project_id:
        p = await session.get(ResidentialProject, data.project_id)
        if p is None or p.residential_id != rid:
            raise ExpenseError("Proyecto no encontrado.")
    if data.source == "petty_cash":
        balance = await petty_cash_balance(session, rid)
        if data.amount_cents > balance:
            raise ExpenseError(f"La caja chica solo tiene {format_money(balance, residential.currency)}. "
                               "Registra primero una reposición.")
    exp = Expense(residential_id=rid, spent_on=data.spent_on, description=description[:300],
                  category=data.category.strip()[:60], supplier=(data.supplier or "").strip()[:200] or None,
                  amount_cents=data.amount_cents, source=data.source, ticket_id=data.ticket_id,
                  project_id=data.project_id, created_by_id=actor_id)
    if receipt is not None:
        exp.receipt_document_id = await _store(session, rid, receipt, actor_id)
    session.add(exp)
    await session.flush()
    if data.source == "petty_cash":
        session.add(PettyCashMovement(residential_id=rid, occurred_on=data.spent_on, kind="expense",
                                      amount_cents=-data.amount_cents, description=description[:300],
                                      expense_id=exp.id, created_by_id=actor_id))
        await session.flush()
    await audit(session, action="expense.create", entity_type="expense", entity_id=exp.id, residential_id=rid,
                actor_user_id=actor_id, after={"amount_cents": exp.amount_cents, "category": exp.category,
                                               "source": exp.source, "description": exp.description})
    return exp


async def void_expense(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                       expense_id: uuid.UUID, reason: str, today: date) -> Expense:
    reason = (reason or "").strip()
    if not reason:
        raise ExpenseError("Indica el motivo de la anulación.")
    exp = await session.get(Expense, expense_id)
    if exp is None or exp.residential_id != residential_id:
        raise ExpenseError("Gasto no encontrado.")
    if exp.voided_at:
        raise ExpenseError("Este gasto ya está anulado.")
    exp.voided_at, exp.voided_by_id, exp.void_reason = datetime.now(UTC), actor_id, reason
    if exp.source == "petty_cash":  # el dinero vuelve a la caja
        session.add(PettyCashMovement(residential_id=residential_id, occurred_on=today, kind="void",
                                      amount_cents=exp.amount_cents, expense_id=exp.id, created_by_id=actor_id,
                                      description=f"Anulado: {exp.description}"[:300]))
    await session.flush()
    await audit(session, action="expense.void", entity_type="expense", entity_id=exp.id,
                residential_id=residential_id, actor_user_id=actor_id, after={"reason": reason})
    return exp


async def replenish(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, amount_cents: int,
                    day: date, description: str = "") -> PettyCashMovement:
    if amount_cents <= 0:
        raise ExpenseError("El monto de la reposición debe ser mayor que cero.")
    m = PettyCashMovement(residential_id=residential_id, occurred_on=day, kind="replenish",
                          amount_cents=amount_cents, created_by_id=actor_id,
                          description=(description or "").strip()[:300] or "Reposición de caja chica")
    session.add(m)
    await session.flush()
    await audit(session, action="petty_cash.replenish", entity_type="residential", entity_id=residential_id,
                residential_id=residential_id, actor_user_id=actor_id, after={"amount_cents": amount_cents})
    return m


async def count_cash(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                     counted_cents: int, day: date, note: str = "") -> int:
    """Arqueo: deja el saldo igual a lo contado. Devuelve la diferencia registrada (0 si cuadra)."""
    if counted_cents < 0:
        raise ExpenseError("Lo contado no puede ser negativo.")
    diff = counted_cents - await petty_cash_balance(session, residential_id)
    if diff:
        text = "Arqueo: sobrante" if diff > 0 else "Arqueo: faltante"
        session.add(PettyCashMovement(residential_id=residential_id, occurred_on=day, kind="adjust",
                                      amount_cents=diff, created_by_id=actor_id,
                                      description=(f"{text}. {note.strip()}" if note.strip() else text)[:300]))
        await session.flush()
    await audit(session, action="petty_cash.count", entity_type="residential", entity_id=residential_id,
                residential_id=residential_id, actor_user_id=actor_id,
                after={"counted_cents": counted_cents, "difference_cents": diff})
    return diff


# ─── consultas ──────────────────────────────────────────────────────────


def month_bounds(month: date) -> tuple[date, date]:
    start = month.replace(day=1)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return start, end


@dataclass
class ExpenseRow:
    expense: Expense
    ticket_number: int | None
    project_name: str | None
    author: str | None


async def list_expenses(session: AsyncSession, residential_id: uuid.UUID, *, month: date | None = None,
                        category: str | None = None, source: str | None = None, search: str = "",
                        ticket_id: uuid.UUID | None = None, project_id: uuid.UUID | None = None,
                        include_voided: bool = True) -> list[ExpenseRow]:
    q = (select(Expense, SupportTicket.number, ResidentialProject.name, User.name)
         .outerjoin(SupportTicket, SupportTicket.id == Expense.ticket_id)
         .outerjoin(ResidentialProject, ResidentialProject.id == Expense.project_id)
         .outerjoin(User, User.id == Expense.created_by_id)
         .where(Expense.residential_id == residential_id))
    if month is not None:
        start, end = month_bounds(month)
        q = q.where(Expense.spent_on >= start, Expense.spent_on <= end)
    if category:
        q = q.where(Expense.category == category)
    if source:
        q = q.where(Expense.source == source)
    if ticket_id:
        q = q.where(Expense.ticket_id == ticket_id)
    if project_id:
        q = q.where(Expense.project_id == project_id)
    if not include_voided:
        q = q.where(Expense.voided_at.is_(None))
    if search.strip():
        like = f"%{search.strip()}%"
        q = q.where(Expense.description.ilike(like) | Expense.supplier.ilike(like))
    rows = (await session.execute(q.order_by(Expense.spent_on.desc(), Expense.created_at.desc()))).all()
    return [ExpenseRow(e, n, p, a) for e, n, p, a in rows]


@dataclass
class MonthTotals:
    total_cents: int = 0
    count: int = 0
    by_category: list[tuple[str, int]] = field(default_factory=list)  # de mayor a menor
    by_source: dict[str, int] = field(default_factory=dict)


async def month_totals(session: AsyncSession, residential_id: uuid.UUID, month: date) -> MonthTotals:
    start, end = month_bounds(month)
    rows = (await session.execute(
        select(Expense.category, Expense.source, func.sum(Expense.amount_cents), func.count())
        .where(Expense.residential_id == residential_id, Expense.voided_at.is_(None),
               Expense.spent_on >= start, Expense.spent_on <= end)
        .group_by(Expense.category, Expense.source))).all()
    t = MonthTotals()
    cats: dict[str, int] = {}
    for cat, src, total, n in rows:
        total = int(total or 0)
        t.total_cents += total
        t.count += n
        cats[cat] = cats.get(cat, 0) + total
        t.by_source[src] = t.by_source.get(src, 0) + total
    t.by_category = sorted(cats.items(), key=lambda kv: (-kv[1], kv[0]))
    return t


async def linked_total(session: AsyncSession, residential_id: uuid.UUID, *, ticket_id: uuid.UUID | None = None,
                       project_id: uuid.UUID | None = None) -> int:
    q = select(func.coalesce(func.sum(Expense.amount_cents), 0)).where(
        Expense.residential_id == residential_id, Expense.voided_at.is_(None))
    if ticket_id:
        q = q.where(Expense.ticket_id == ticket_id)
    if project_id:
        q = q.where(Expense.project_id == project_id)
    return int(await session.scalar(q))


@dataclass
class CashRow:
    movement: PettyCashMovement
    balance_after: int
    author: str | None


async def petty_cash_history(session: AsyncSession, residential_id: uuid.UUID, limit: int = 50) -> list[CashRow]:
    rows = (await session.execute(
        select(PettyCashMovement, User.name).outerjoin(User, User.id == PettyCashMovement.created_by_id)
        .where(PettyCashMovement.residential_id == residential_id)
        .order_by(PettyCashMovement.occurred_on, PettyCashMovement.created_at))).all()
    out, balance = [], 0
    for m, who in rows:
        balance += m.amount_cents
        out.append(CashRow(m, balance, who))
    return list(reversed(out))[:limit]


async def receipt_of(session: AsyncSession, residential_id: uuid.UUID, document_id: uuid.UUID) -> Document:
    """El documento solo se sirve si es el comprobante de un gasto de este residencial."""
    doc = await session.get(Document, document_id)
    used = await session.scalar(select(Expense.id).where(Expense.residential_id == residential_id,
                                                         Expense.receipt_document_id == document_id).limit(1))
    if doc is None or doc.residential_id != residential_id or used is None:
        raise ExpenseError("Comprobante no encontrado.")
    return doc
