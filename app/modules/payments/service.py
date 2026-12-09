"""Registro de pagos.

Un pago, en una sola transacción:
1. Crea ``payments`` (idempotente por ``idempotency_key``).
2. Crea el asiento ``payment`` (−importe) en el libro mayor.
3. Lo asigna a cuotas: las indicadas, o automáticamente a la más antigua
   primero. Lo que sobra queda como saldo a favor.
4. Actualiza ``paid_cents`` y el estado de cada cuota.
5. Registra la auditoría.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.db.enums import InvoiceStatus, MovementType, PaymentStatus
from app.db.models import (
    AccountMovement,
    Apartment,
    Invoice,
    Payment,
    PaymentAllocation,
    PaymentMethod,
)
from app.modules.billing.service import refresh_status


class PaymentError(Exception):
    pass


@dataclass
class PaymentRequest:
    residential_id: uuid.UUID
    apartment_id: uuid.UUID
    amount_cents: int
    paid_at: date
    payment_method_id: uuid.UUID
    idempotency_key: str
    resident_id: uuid.UUID | None = None
    reference: str | None = None
    notes: str | None = None
    # Asignación manual: [(invoice_id, importe)]. None → automática (más antigua primero).
    allocations: list[tuple[uuid.UUID, int]] | None = None


async def record_payment(
    session: AsyncSession, req: PaymentRequest, *, actor_user_id: uuid.UUID, today: date
) -> Payment:
    existing = await session.scalar(
        select(Payment).where(
            Payment.residential_id == req.residential_id,
            Payment.idempotency_key == req.idempotency_key,
        )
    )
    if existing:
        return existing  # el mismo formulario enviado dos veces

    if req.amount_cents <= 0:
        raise PaymentError("El importe debe ser mayor que cero.")
    apartment = await session.get(Apartment, req.apartment_id)
    if apartment is None or apartment.residential_id != req.residential_id:
        raise PaymentError("Apartamento no encontrado.")
    method = await session.get(PaymentMethod, req.payment_method_id)
    if method is None or method.residential_id != req.residential_id or not method.is_active:
        raise PaymentError("Método de pago no válido.")

    payment = Payment(
        residential_id=req.residential_id,
        apartment_id=req.apartment_id,
        resident_id=req.resident_id,
        payment_method_id=req.payment_method_id,
        amount_cents=req.amount_cents,
        paid_at=req.paid_at,
        reference=(req.reference or "").strip() or None,
        notes=(req.notes or "").strip() or None,
        idempotency_key=req.idempotency_key,
        created_by_id=actor_user_id,
        status=PaymentStatus.CONFIRMED,
    )
    session.add(payment)
    await session.flush()
    session.add(
        AccountMovement(
            residential_id=req.residential_id,
            apartment_id=req.apartment_id,
            type=MovementType.PAYMENT,
            amount_cents=-req.amount_cents,
            occurred_at=req.paid_at,
            description=f"Pago por {method.name.lower()}"
            + (f", referencia {payment.reference}" if payment.reference else ""),
            payment_id=payment.id,
            created_by_id=actor_user_id,
        )
    )

    if req.allocations is not None:
        await _allocate_manual(session, payment, req.allocations, today)
    else:
        await _allocate_fifo(session, payment, req.amount_cents, today)

    await audit(
        session, action="payment.create", entity_type="payment", entity_id=payment.id,
        residential_id=req.residential_id, actor_user_id=actor_user_id,
        after={"apartment_id": req.apartment_id, "amount_cents": req.amount_cents,
               "paid_at": req.paid_at, "method": method.name, "reference": payment.reference},
    )
    await session.flush()
    return payment


async def _open_invoices(session: AsyncSession, residential_id, apartment_id) -> list[Invoice]:
    return list(
        (
            await session.scalars(
                select(Invoice)
                .where(
                    Invoice.residential_id == residential_id,
                    Invoice.apartment_id == apartment_id,
                    Invoice.status != InvoiceStatus.VOID,
                    Invoice.paid_cents < Invoice.amount_cents,
                )
                .order_by(Invoice.due_date, Invoice.number)
            )
        ).all()
    )


async def _allocate_fifo(session: AsyncSession, payment: Payment, available: int, today: date) -> int:
    for inv in await _open_invoices(session, payment.residential_id, payment.apartment_id):
        if available <= 0:
            break
        amount = min(available, inv.amount_cents - inv.paid_cents)
        _apply(session, payment, inv, amount, today)
        available -= amount
    return available


async def _allocate_manual(session, payment: Payment, allocations, today: date) -> None:
    total = sum(a for _, a in allocations)
    if total > payment.amount_cents:
        raise PaymentError("La suma asignada supera el importe del pago.")
    for invoice_id, amount in allocations:
        inv = await session.get(Invoice, invoice_id)
        if inv is None or inv.apartment_id != payment.apartment_id:
            raise PaymentError("Cuota no válida para este apartamento.")
        if inv.status == InvoiceStatus.VOID:
            raise PaymentError(f"La cuota {inv.number} está anulada.")
        if amount <= 0 or amount > inv.amount_cents - inv.paid_cents:
            raise PaymentError(f"Importe no válido para la cuota {inv.number}.")
        _apply(session, payment, inv, amount, today)


def _apply(session: AsyncSession, payment: Payment, inv: Invoice, amount: int, today: date) -> None:
    session.add(PaymentAllocation(residential_id=payment.residential_id, payment_id=payment.id,
                                  invoice_id=inv.id, amount_cents=amount))
    inv.paid_cents += amount
    refresh_status(inv, today)


async def unallocated_cents(session: AsyncSession, payment: Payment) -> int:
    allocated = await session.scalar(
        select(func.coalesce(func.sum(PaymentAllocation.amount_cents), 0)).where(
            PaymentAllocation.payment_id == payment.id
        )
    )
    return payment.amount_cents - int(allocated)


async def apply_open_credit(
    session: AsyncSession, *, residential_id: uuid.UUID, apartment_id: uuid.UUID,
    today: date | None = None,
) -> None:
    """Aplica pagos con importe sin asignar (saldo a favor) a cuotas abiertas."""
    payments = (
        await session.scalars(
            select(Payment)
            .where(
                Payment.residential_id == residential_id,
                Payment.apartment_id == apartment_id,
                Payment.status == PaymentStatus.CONFIRMED,
            )
            .order_by(Payment.paid_at, Payment.created_at)
        )
    ).all()
    for p in payments:
        left = await unallocated_cents(session, p)
        if left > 0:
            await _allocate_fifo(session, p, left, today or p.paid_at)
    await session.flush()


# ─── reversión ──────────────────────────────────────────────────────────


async def reverse_payment(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
    payment_id: uuid.UUID, reason: str, today: date,
) -> Payment:
    """Revierte un pago (p. ej. transferencia devuelta o registrado por error).

    No se borra nada: el pago queda como ``reversed`` con su motivo, se añade un
    contra-asiento ``payment_reversal`` y se descuenta de las cuotas a las que
    se había aplicado.
    """
    reason = (reason or "").strip()
    if not reason:
        raise PaymentError("Indica el motivo de la reversión.")
    payment = await session.get(Payment, payment_id)
    if payment is None or payment.residential_id != residential_id:
        raise PaymentError("Pago no encontrado.")
    if payment.status == PaymentStatus.REVERSED:
        raise PaymentError("Este pago ya está revertido.")

    payment.status = PaymentStatus.REVERSED
    payment.reversed_at = datetime.now(UTC)
    payment.reversed_by_id = actor_id
    payment.reversal_reason = reason
    session.add(AccountMovement(
        residential_id=residential_id, apartment_id=payment.apartment_id,
        type=MovementType.PAYMENT_REVERSAL, amount_cents=payment.amount_cents, occurred_at=today,
        description=f"Reversión de pago del {payment.paid_at:%d/%m/%Y}: {reason}",
        payment_id=payment.id, created_by_id=actor_id,
    ))
    for alloc in (await session.scalars(
            select(PaymentAllocation).where(PaymentAllocation.payment_id == payment.id))).all():
        inv = await session.get(Invoice, alloc.invoice_id)
        inv.paid_cents -= alloc.amount_cents
        refresh_status(inv, today)
    await audit(session, action="payment.reverse", entity_type="payment", entity_id=payment.id,
                residential_id=residential_id, actor_user_id=actor_id,
                after={"reason": reason, "amount_cents": payment.amount_cents})
    await session.flush()
    # Si el apartamento tenía otros pagos sin asignar, ahora pueden cubrir esas cuotas.
    await apply_open_credit(session, residential_id=residential_id, apartment_id=payment.apartment_id,
                            today=today)
    return payment


# ─── consultas ──────────────────────────────────────────────────────────


@dataclass
class OpenInvoice:
    id: uuid.UUID
    number: str
    concept: str
    due_date: date
    open_cents: int
    overdue: bool


async def open_invoices(
    session: AsyncSession, residential_id: uuid.UUID, apartment_id: uuid.UUID, today: date
) -> list[OpenInvoice]:
    return [
        OpenInvoice(i.id, i.number, i.concept, i.due_date, i.amount_cents - i.paid_cents, i.due_date < today)
        for i in await _open_invoices(session, residential_id, apartment_id)
    ]


async def apartment_credit_cents(session: AsyncSession, residential_id: uuid.UUID, apartment_id: uuid.UUID) -> int:
    """Importe pagado y aún sin aplicar a ninguna cuota (saldo a favor)."""
    total = 0
    for p in (await session.scalars(select(Payment).where(
            Payment.residential_id == residential_id, Payment.apartment_id == apartment_id,
            Payment.status == PaymentStatus.CONFIRMED))).all():
        total += await unallocated_cents(session, p)
    return total


async def attach_receipt(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
    payment_id: uuid.UUID, file_name: str, content: bytes,
) -> None:
    from app.db.enums import DocumentKind
    from app.db.models import Document
    from app.lib import storage

    payment = await session.get(Payment, payment_id)
    if payment is None or payment.residential_id != residential_id:
        raise PaymentError("Pago no encontrado.")
    if payment.status == PaymentStatus.REVERSED:
        raise PaymentError("No se puede adjuntar un comprobante a un pago revertido.")
    try:
        stored = storage.save(residential_id, file_name, content)
    except storage.StorageError as e:
        raise PaymentError(str(e)) from None
    doc = Document(residential_id=residential_id, kind=DocumentKind.PAYMENT_RECEIPT, storage_key=stored.key,
                   file_name=file_name[:255], mime_type=stored.mime, size_bytes=stored.size,
                   sha256=stored.sha256, uploaded_by_id=actor_id)
    session.add(doc)
    await session.flush()
    payment.receipt_document_id = doc.id
    await audit(session, action="payment.attach_receipt", entity_type="payment", entity_id=payment.id,
                residential_id=residential_id, actor_user_id=actor_id, after={"file": file_name})


async def read_receipt(session: AsyncSession, residential_id: uuid.UUID, document_id: uuid.UUID) -> tuple[str, bytes]:
    from app.db.models import Document
    from app.lib import storage

    doc = await session.get(Document, document_id)
    if doc is None or doc.residential_id != residential_id:
        raise PaymentError("Comprobante no encontrado.")
    return doc.file_name, storage.read(doc.storage_key)
