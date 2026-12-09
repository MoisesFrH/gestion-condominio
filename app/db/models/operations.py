"""Operación interna del residencial: gastos, caja chica, informe mensual y lecturas del gas."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, CreatedAt, Timestamps, UUIDPk


def _fk(local: str, table: str, name: str) -> ForeignKeyConstraint:
    """FK compuesta (residential_id, local) con nombre corto. Solo se anula la columna propia al borrar."""
    return ForeignKeyConstraint(["residential_id", local], [f"{table}.residential_id", f"{table}.id"], name=name)


class Expense(UUIDPk, Timestamps, Base):
    """Gasto de la administración: compra de materiales, servicios, pagos a suplidores…"""

    __tablename__ = "expenses"
    __table_args__ = (
        _fk("ticket_id", "support_tickets", "fk_expenses_ticket"),
        _fk("project_id", "residential_projects", "fk_expenses_project"),
        UniqueConstraint("residential_id", "id"),
        Index(None, "residential_id", "spent_on"),
        CheckConstraint("amount_cents > 0", name="amount"),
        CheckConstraint("(voided_at IS NULL) = (void_reason IS NULL)", name="void"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("residentials.id", ondelete="CASCADE"))
    spent_on: Mapped[date] = mapped_column(Date)
    description: Mapped[str] = mapped_column(String(300))
    category: Mapped[str] = mapped_column(String(60))
    supplier: Mapped[str | None] = mapped_column(String(200))
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    source: Mapped[str] = mapped_column(String(20), default="bank", server_default="bank")  # petty_cash | bank | other
    receipt_document_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("documents.id", ondelete="SET NULL"))
    ticket_id: Mapped[uuid.UUID | None]  # tarea interna o avería relacionada
    project_id: Mapped[uuid.UUID | None]  # proyecto u obra relacionada
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    voided_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    void_reason: Mapped[str | None] = mapped_column(Text)


class PettyCashMovement(UUIDPk, CreatedAt, Base):
    """Entrada o salida de la caja chica. El saldo es la suma de los movimientos."""

    __tablename__ = "petty_cash_movements"
    __table_args__ = (
        _fk("expense_id", "expenses", "fk_petty_cash_expense"),
        Index(None, "residential_id", "occurred_on"),
        CheckConstraint("amount_cents <> 0", name="amount"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("residentials.id", ondelete="CASCADE"))
    occurred_on: Mapped[date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(20))  # replenish | expense | void | adjust
    amount_cents: Mapped[int] = mapped_column(BigInteger)  # + entra, − sale
    description: Mapped[str] = mapped_column(String(300))
    expense_id: Mapped[uuid.UUID | None]
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class MonthlyReport(UUIDPk, CreatedAt, Base):
    """Informe mensual a los residentes: cuándo se preparó el envío de cada mes."""

    __tablename__ = "monthly_reports"
    __table_args__ = (UniqueConstraint("residential_id", "period"),)

    residential_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("residentials.id", ondelete="CASCADE"))
    period: Mapped[date] = mapped_column(Date)  # 1.er día del mes informado
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("campaigns.id", ondelete="SET NULL"))
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class GasRound(UUIDPk, Timestamps, Base):
    """Lecturas del gas de un mes."""

    __tablename__ = "gas_rounds"
    __table_args__ = (
        UniqueConstraint("residential_id", "period"),
        UniqueConstraint("residential_id", "id"),
        CheckConstraint("price_cents >= 0", name="price"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("residentials.id", ondelete="CASCADE"))
    period: Mapped[date] = mapped_column(Date)  # 1.er día del mes de la lectura
    unit: Mapped[str] = mapped_column(String(20))  # galones, m³…
    price_cents: Mapped[int] = mapped_column(Integer)  # precio por unidad
    status: Mapped[str] = mapped_column(String(20), default="open", server_default="open")  # open | billed
    billed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notice_campaign_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("campaigns.id", ondelete="SET NULL"))
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class GasReading(UUIDPk, Timestamps, Base):
    """Lectura del contador de gas de un apartamento en un mes."""

    __tablename__ = "gas_readings"
    __table_args__ = (
        _fk("round_id", "gas_rounds", "fk_gas_readings_round"),
        _fk("apartment_id", "apartments", "fk_gas_readings_apartment"),
        _fk("invoice_id", "invoices", "fk_gas_readings_invoice"),
        UniqueConstraint("round_id", "apartment_id"),
        Index(None, "residential_id", "apartment_id"),
        CheckConstraint("reading IS NULL OR reading >= 0", name="reading"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("residentials.id", ondelete="CASCADE"))
    round_id: Mapped[uuid.UUID]
    apartment_id: Mapped[uuid.UUID]
    reading: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))  # vacío: hay foto pero falta el número
    previous_reading: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    photo_document_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("documents.id", ondelete="SET NULL"))
    source: Mapped[str] = mapped_column(String(20), default="web", server_default="web")  # web | whatsapp
    reported_by: Mapped[str | None] = mapped_column(String(120))  # usuario o teléfono de quien la tomó
    invoice_id: Mapped[uuid.UUID | None]
    amount_cents: Mapped[int | None] = mapped_column(Integer)
