"""Cuotas, pagos, asignaciones y libro mayor.

(Las comprobaciones "el período empieza el día 1" usan funciones de fecha de
PostgreSQL y están en la migración 0002; en SQLite las garantiza el servicio.)

Reglas que garantiza la base de datos (CHECK aquí; triggers en la migración
``0002_integridad_financiera``):

- El saldo de un apartamento es la suma de ``account_movements``.
  (+ deuda / − abono). Esa tabla es de solo inserción.
- Pagos y cuotas no se borran: se revierten o se anulan, con motivo.
- ``invoices.paid_cents`` es una caché que debe cuadrar con las asignaciones
  al confirmar cada transacción.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAt, Timestamps, UUIDPk, tenant_fk, tenant_rel
from app.db.enums import (
    ActorType,
    InvoiceSource,
    InvoiceStatus,
    MovementType,
    PaymentMethodKind,
    PaymentStatus,
    pg_enum,
)


class MonthlyFee(UUIDPk, Timestamps, Base):
    """Cuota recurrente configurada para un apartamento, con vigencia."""

    __tablename__ = "monthly_fees"
    __table_args__ = (
        tenant_fk("apartment_id", "apartments"),
        UniqueConstraint("residential_id", "id"),
        Index(None, "residential_id", "apartment_id", "is_active"),
        CheckConstraint("amount_cents >= 0", name="amount"),
        CheckConstraint("due_day BETWEEN 1 AND 28", name="due_day"),
        CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="range"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    apartment_id: Mapped[uuid.UUID]
    concept: Mapped[str] = mapped_column(
        String(200), default="Cuota de mantenimiento", server_default="Cuota de mantenimiento"
    )
    amount_cents: Mapped[int] = mapped_column(Integer)
    due_day: Mapped[int] = mapped_column(Integer)
    effective_from: Mapped[date] = mapped_column(Date)  # primer mes en que aplica
    effective_to: Mapped[date | None] = mapped_column(Date)  # último mes (incl.)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())

    apartment = tenant_rel("MonthlyFee", "apartment_id", "Apartment")


class Invoice(UUIDPk, Timestamps, Base):
    """Cuota emitida: lo que se debe."""

    __tablename__ = "invoices"
    __table_args__ = (
        tenant_fk("apartment_id", "apartments"),
        tenant_fk("responsible_resident_id", "residents"),
        tenant_fk("monthly_fee_id", "monthly_fees"),
        UniqueConstraint("residential_id", "dedupe_key"),  # idempotencia de generación
        UniqueConstraint("residential_id", "number"),
        UniqueConstraint("residential_id", "id"),
        Index(None, "residential_id", "apartment_id", "period"),
        Index(None, "residential_id", "status", "due_date"),
        Index(None, "residential_id", "period"),
        CheckConstraint("amount_cents >= 0", name="amount"),
        CheckConstraint("paid_cents >= 0 AND paid_cents <= amount_cents", name="paid"),
        CheckConstraint("due_date >= issue_date", name="due_after_issue"),
        CheckConstraint("(status = 'void') = (voided_at IS NOT NULL)", name="void_consistent"),
        CheckConstraint(
            "status <> 'void' OR (voided_by_id IS NOT NULL AND length(trim(coalesce(void_reason, ''))) > 0)",
            name="void_reason",
        ),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="RESTRICT")
    )
    apartment_id: Mapped[uuid.UUID]
    responsible_resident_id: Mapped[uuid.UUID | None]
    monthly_fee_id: Mapped[uuid.UUID | None]
    source: Mapped[InvoiceSource] = mapped_column(pg_enum(InvoiceSource))
    number: Mapped[str] = mapped_column(String(30))  # correlativo legible "2026-11-000123"
    concept: Mapped[str] = mapped_column(String(200))
    period: Mapped[date] = mapped_column(Date)  # 1.er día del mes
    amount_cents: Mapped[int] = mapped_column(Integer)
    paid_cents: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    issue_date: Mapped[date] = mapped_column(Date)
    due_date: Mapped[date] = mapped_column(Date)
    status: Mapped[InvoiceStatus] = mapped_column(
        pg_enum(InvoiceStatus), default=InvoiceStatus.PENDING, server_default="pending"
    )
    # "fee:{monthly_fee_id}:{YYYY-MM}" o "manual:{uuid}"
    dedupe_key: Mapped[str] = mapped_column(String(120))
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    voided_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    void_reason: Mapped[str | None] = mapped_column(Text)

    apartment = tenant_rel("Invoice", "apartment_id", "Apartment")
    responsible = tenant_rel("Invoice", "responsible_resident_id", "Resident")
    allocations: Mapped[list[PaymentAllocation]] = relationship(
        primaryjoin="and_(Invoice.id == foreign(PaymentAllocation.invoice_id), "
        "Invoice.residential_id == PaymentAllocation.residential_id)",
        viewonly=True,
    )


class PaymentMethod(UUIDPk, Timestamps, Base):
    __tablename__ = "payment_methods"
    __table_args__ = (
        UniqueConstraint("residential_id", "name"),
        UniqueConstraint("residential_id", "id"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    kind: Mapped[PaymentMethodKind] = mapped_column(pg_enum(PaymentMethodKind))
    name: Mapped[str] = mapped_column(String(100))  # "Transferencia Banco Popular"
    instructions: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class Payment(UUIDPk, CreatedAt, Base):
    """Pago recibido. Inmutable: se anula con reversión."""

    __tablename__ = "payments"
    __table_args__ = (
        tenant_fk("apartment_id", "apartments"),
        tenant_fk("resident_id", "residents"),
        tenant_fk("payment_method_id", "payment_methods"),
        UniqueConstraint("residential_id", "idempotency_key"),  # doble envío del formulario
        UniqueConstraint("residential_id", "id"),
        Index(None, "residential_id", "apartment_id", "paid_at"),
        Index(None, "residential_id", "paid_at"),
        CheckConstraint("amount_cents > 0", name="amount"),
        CheckConstraint(
            "(status = 'reversed') = (reversed_at IS NOT NULL) AND "
            "(status <> 'reversed' OR (reversed_by_id IS NOT NULL "
            "AND length(trim(coalesce(reversal_reason, ''))) > 0))",
            name="reversal",
        ),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="RESTRICT")
    )
    apartment_id: Mapped[uuid.UUID]
    resident_id: Mapped[uuid.UUID | None]
    payment_method_id: Mapped[uuid.UUID]
    amount_cents: Mapped[int] = mapped_column(Integer)
    paid_at: Mapped[date] = mapped_column(Date)
    reference: Mapped[str | None] = mapped_column(String(100))  # referencia de transferencia
    notes: Mapped[str | None] = mapped_column(Text)
    receipt_document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("documents.id", ondelete="RESTRICT"), unique=True
    )
    status: Mapped[PaymentStatus] = mapped_column(
        pg_enum(PaymentStatus), default=PaymentStatus.CONFIRMED, server_default="confirmed"
    )
    idempotency_key: Mapped[str] = mapped_column(String(64))
    created_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversed_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    reversal_reason: Mapped[str | None] = mapped_column(Text)

    apartment = tenant_rel("Payment", "apartment_id", "Apartment")
    resident = tenant_rel("Payment", "resident_id", "Resident")
    payment_method = tenant_rel("Payment", "payment_method_id", "PaymentMethod")
    allocations: Mapped[list[PaymentAllocation]] = relationship(
        primaryjoin="and_(Payment.id == foreign(PaymentAllocation.payment_id), "
        "Payment.residential_id == PaymentAllocation.residential_id)",
        viewonly=True,
    )


class PaymentAllocation(UUIDPk, CreatedAt, Base):
    """Reparto de un pago entre cuotas. Lo no asignado queda como saldo a favor."""

    __tablename__ = "payment_allocations"
    __table_args__ = (
        tenant_fk("payment_id", "payments"),
        tenant_fk("invoice_id", "invoices"),
        UniqueConstraint("payment_id", "invoice_id"),
        Index(None, "residential_id", "invoice_id"),
        CheckConstraint("amount_cents > 0", name="amount"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="RESTRICT")
    )
    payment_id: Mapped[uuid.UUID]
    invoice_id: Mapped[uuid.UUID]
    amount_cents: Mapped[int] = mapped_column(Integer)


class AccountMovement(UUIDPk, CreatedAt, Base):
    """Libro mayor por apartamento. Única fuente de verdad del saldo."""

    __tablename__ = "account_movements"
    __table_args__ = (
        tenant_fk("apartment_id", "apartments"),
        tenant_fk("invoice_id", "invoices"),
        tenant_fk("payment_id", "payments"),
        Index(None, "residential_id", "apartment_id", "occurred_at"),
        Index(None, "residential_id", "occurred_at"),
        # Idempotencia contable: una emisión y una anulación por cuota;
        # un asiento y una reversión por pago.
        Index("uq_movement_charge_per_invoice", "invoice_id", unique=True,
              postgresql_where=text("type = 'charge'"), sqlite_where=text("type = 'charge'")),
        Index("uq_movement_void_per_invoice", "invoice_id", unique=True,
              postgresql_where=text("type = 'void_charge'"), sqlite_where=text("type = 'void_charge'")),
        Index("uq_movement_entry_per_payment", "payment_id", unique=True,
              postgresql_where=text("type = 'payment'"), sqlite_where=text("type = 'payment'")),
        Index("uq_movement_reversal_per_payment", "payment_id", unique=True,
              postgresql_where=text("type = 'payment_reversal'"), sqlite_where=text("type = 'payment_reversal'")),
        CheckConstraint(
            "(type = 'charge' AND amount_cents > 0) OR "
            "(type = 'payment' AND amount_cents < 0) OR "
            "(type = 'void_charge' AND amount_cents < 0) OR "
            "(type = 'payment_reversal' AND amount_cents > 0) OR "
            "(type = 'adjustment' AND amount_cents <> 0)",
            name="sign",
        ),
        CheckConstraint(
            "(type IN ('charge', 'void_charge') AND invoice_id IS NOT NULL) OR "
            "(type IN ('payment', 'payment_reversal') AND payment_id IS NOT NULL) OR "
            "(type = 'adjustment')",
            name="links",
        ),
        CheckConstraint(
            "type <> 'adjustment' OR length(trim(description)) > 0", name="adjustment_reason"
        ),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="RESTRICT")
    )
    apartment_id: Mapped[uuid.UUID]
    type: Mapped[MovementType] = mapped_column(pg_enum(MovementType))
    amount_cents: Mapped[int] = mapped_column(Integer)  # con signo
    occurred_at: Mapped[date] = mapped_column(Date)  # fecha contable
    description: Mapped[str] = mapped_column(Text)
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    payment_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    reverses_movement_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("account_movements.id", ondelete="RESTRICT"), unique=True
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    actor_type: Mapped[ActorType] = mapped_column(
        pg_enum(ActorType), default=ActorType.USER, server_default="user"
    )
