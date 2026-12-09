"""Cuotas, pagos y saldos: los cálculos que más importan."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import func, select

from app.auth.permissions import ensure_rbac
from app.auth.service import create_first_admin
from app.db.enums import ApartmentStatus, InvoiceStatus
from app.db.models import (
    AccountMovement,
    Apartment,
    AuditLog,
    Building,
    Invoice,
    MonthlyFee,
    PaymentMethod,
    Residential,
)
from app.db.session import platform_session, tenant_session
from app.modules.billing.service import generate_month
from app.modules.dashboard.service import build_dashboard
from app.modules.payments.service import PaymentError, PaymentRequest, record_payment

SEP, OCT, NOV = date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1)


@pytest.fixture
async def world():
    """Un residencial con un apartamento A-101 y cuota de RD$ 3,500 desde septiembre."""
    async with platform_session() as s:
        await ensure_rbac(s)
        admin = await create_first_admin(s, name="Ana Admin", email="ana@test.local",
                                         password="contrasena-segura", residential_name="Prueba")
        res = await s.scalar(select(Residential))
        b = Building(residential_id=res.id, code="A", name="Torre A")
        s.add(b)
        await s.flush()
        apt = Apartment(residential_id=res.id, building_id=b.id, number="A-101", floor=1,
                        status=ApartmentStatus.OCCUPIED)
        s.add(apt)
        await s.flush()
        s.add(MonthlyFee(residential_id=res.id, apartment_id=apt.id, amount_cents=350000,
                         due_day=10, effective_from=SEP))
        method = await s.scalar(select(PaymentMethod).where(PaymentMethod.residential_id == res.id))
        return {"res": res.id, "apt": apt.id, "admin": admin.id, "method": method.id}


async def _generate(w, period):
    async with tenant_session(w["res"]) as s:
        return await generate_month(s, residential_id=w["res"], period=period,
                                    actor_user_id=w["admin"])


async def _pay(w, amount, key, *, paid_at=date(2026, 11, 5), allocations=None):
    async with tenant_session(w["res"]) as s:
        p = await record_payment(s, PaymentRequest(
            residential_id=w["res"], apartment_id=w["apt"], amount_cents=amount, paid_at=paid_at,
            payment_method_id=w["method"], idempotency_key=key, allocations=allocations,
        ), actor_user_id=w["admin"], today=paid_at)
        return p.id


async def _balance(w) -> int:
    async with tenant_session(w["res"]) as s:
        return await s.scalar(select(func.coalesce(func.sum(AccountMovement.amount_cents), 0))
                              .where(AccountMovement.apartment_id == w["apt"]))


async def _invoices(w) -> list[Invoice]:
    async with tenant_session(w["res"]) as s:
        return list((await s.scalars(select(Invoice).order_by(Invoice.period))).all())


async def test_generar_mes_es_idempotente(world):
    first = await _generate(world, SEP)
    again = await _generate(world, SEP)
    assert (first.created, first.skipped_existing) == (1, 0)
    assert (again.created, again.skipped_existing) == (0, 1)
    invs = await _invoices(world)
    assert len(invs) == 1 and invs[0].due_date == date(2026, 9, 10)
    assert invs[0].concept == "Cuota de mantenimiento de septiembre 2026"
    assert await _balance(world) == 350000


async def test_no_genera_antes_de_la_vigencia(world):
    assert (await _generate(world, date(2026, 8, 1))).created == 0


async def test_pago_se_asigna_a_la_cuota_mas_antigua(world):
    for m in (SEP, OCT, NOV):
        await _generate(world, m)
    await _pay(world, 500000, "k1")  # 5,000: paga septiembre entero y 1,500 de octubre
    sep, oct_, nov = await _invoices(world)
    assert (sep.paid_cents, sep.status) == (350000, InvoiceStatus.PAID)
    assert (oct_.paid_cents, oct_.status) == (150000, InvoiceStatus.OVERDUE)  # venció el 10/10
    assert (nov.paid_cents, nov.status) == (0, InvoiceStatus.PENDING)
    assert await _balance(world) == 3 * 350000 - 500000


async def test_mismo_formulario_dos_veces_crea_un_solo_pago(world):
    await _generate(world, NOV)
    first = await _pay(world, 100000, "form-1")
    second = await _pay(world, 100000, "form-1")
    assert first == second
    assert await _balance(world) == 250000


async def test_saldo_a_favor_se_aplica_a_la_siguiente_cuota(world):
    await _generate(world, SEP)
    await _pay(world, 500000, "adelantado", paid_at=date(2026, 9, 5))  # sobran 1,500
    assert await _balance(world) == -150000  # saldo a favor
    await _generate(world, OCT)
    _, oct_ = await _invoices(world)
    assert oct_.paid_cents == 150000 and oct_.status == InvoiceStatus.PARTIALLY_PAID
    assert await _balance(world) == 200000


async def test_asignacion_manual_valida_importes(world):
    await _generate(world, SEP)
    (sep,) = await _invoices(world)
    with pytest.raises(PaymentError, match="supera"):
        await _pay(world, 1000, "x1", allocations=[(sep.id, 2000)])
    with pytest.raises(PaymentError, match="Importe no válido"):
        await _pay(world, 999999, "x2", allocations=[(sep.id, 400000)])
    await _pay(world, 100000, "x3", allocations=[(sep.id, 100000)])
    (sep,) = await _invoices(world)
    assert sep.paid_cents == 100000


async def test_pago_rechaza_importe_cero(world):
    with pytest.raises(PaymentError):
        await _pay(world, 0, "cero")


async def test_operaciones_quedan_auditadas(world):
    await _generate(world, SEP)
    await _pay(world, 100000, "aud")
    async with platform_session() as s:
        actions = set((await s.scalars(select(AuditLog.action))).all())
    assert {"residential.create", "invoices.generate_month", "payment.create"} <= actions


async def test_dashboard_cuadra_con_cuotas_y_pagos(world):
    for m in (SEP, OCT, NOV):
        await _generate(world, m)
    await _pay(world, 350000, "p1", paid_at=date(2026, 9, 8))
    await _pay(world, 100000, "p2", paid_at=date(2026, 11, 3))
    async with tenant_session(world["res"]) as s:
        d = await build_dashboard(s, world["res"], date(2026, 11, 6))
    k = d.kpis
    assert k.billed_month == 350000
    assert k.collected_month == 100000
    assert k.outstanding == 3 * 350000 - 450000 == await _balance(world)
    assert k.overdue == 250000  # lo que queda de octubre
    assert k.units_delinquent == 1
    assert [u.state for u in d.units] == ["overdue"]
    assert d.collected_series[-1] == 100000 and d.billed_series[-1] == 350000
