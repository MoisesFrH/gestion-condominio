"""Anulación de cuotas, reversión de pagos, cuotas puntuales, morosidad y comprobantes."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import func, select

from app.auth.permissions import ensure_rbac
from app.auth.service import create_first_admin
from app.db.enums import ApartmentStatus, InvoiceStatus, PaymentStatus
from app.db.models import (
    AccountMovement,
    Apartment,
    Building,
    Invoice,
    Payment,
    PaymentMethod,
    Residential,
)
from app.db.session import platform_session, tenant_session
from app.modules.billing.service import (
    BillingError,
    create_manual_invoices,
    generate_month,
    preview_month,
    void_invoice,
)
from app.modules.ledger.service import (
    DelinquencyFilters,
    InvoiceFilters,
    PaymentFilters,
    delinquency,
    list_invoices,
    list_payments,
)
from app.modules.payments.service import (
    PaymentError,
    PaymentRequest,
    apartment_credit_cents,
    attach_receipt,
    read_receipt,
    record_payment,
    reverse_payment,
)
from app.modules.property.service import FeeChange, set_monthly_fee

TODAY = date(2026, 11, 7)
SEP, OCT, NOV = date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1)


@pytest.fixture
async def w():
    async with platform_session() as s:
        await ensure_rbac(s)
        admin = await create_first_admin(s, name="Ana", email="ana@test.local",
                                         password="contrasena-segura", residential_name="Prueba")
        res = await s.scalar(select(Residential))
    async with tenant_session(res.id) as s:
        b = Building(residential_id=res.id, code="A", name="Torre A")
        s.add(b)
        await s.flush()
        apts = []
        for n in ("A-101", "A-102", "A-103"):
            a = Apartment(residential_id=res.id, building_id=b.id, number=n, floor=1,
                          status=ApartmentStatus.OCCUPIED)
            s.add(a)
            await s.flush()
            apts.append(a.id)
        for a in apts[:2]:  # A-103 queda sin cuota
            await set_monthly_fee(s, residential_id=res.id, actor_id=admin.id, apartment_id=a,
                                  change=FeeChange(350000, 10, SEP))
        method = await s.scalar(select(PaymentMethod.id))
    return {"res": res.id, "admin": admin.id, "apts": apts, "method": method}


async def _gen(w, *months):
    async with tenant_session(w["res"]) as s:
        for m in months:
            await generate_month(s, residential_id=w["res"], period=m, actor_user_id=w["admin"])


async def _pay(w, apt, amount, key, paid_at=date(2026, 11, 3)):
    async with tenant_session(w["res"]) as s:
        return (await record_payment(s, PaymentRequest(w["res"], apt, amount, paid_at, w["method"], key),
                                     actor_user_id=w["admin"], today=TODAY)).id


async def _balance(w, apt):
    async with tenant_session(w["res"]) as s:
        return await s.scalar(select(func.coalesce(func.sum(AccountMovement.amount_cents), 0))
                              .where(AccountMovement.apartment_id == apt))


async def test_vista_previa_del_mes(w):
    async with tenant_session(w["res"]) as s:
        p = await preview_month(s, residential_id=w["res"], period=NOV)
    assert [n for n, _ in p.to_create] == ["A-101", "A-102"] and p.total_cents == 700000
    assert p.without_fee == ["A-103"] and p.already == 0
    await _gen(w, NOV)
    async with tenant_session(w["res"]) as s:
        p = await preview_month(s, residential_id=w["res"], period=NOV)
    assert p.to_create == [] and p.already == 2


async def test_revertir_pago_reabre_las_cuotas_y_restaura_el_saldo(w):
    a = w["apts"][0]
    await _gen(w, SEP, OCT)
    pid = await _pay(w, a, 700000, "k1")
    assert await _balance(w, a) == 0
    with pytest.raises(PaymentError, match="motivo"):
        async with tenant_session(w["res"]) as s:
            await reverse_payment(s, residential_id=w["res"], actor_id=w["admin"], payment_id=pid,
                                  reason=" ", today=TODAY)
    async with tenant_session(w["res"]) as s:
        await reverse_payment(s, residential_id=w["res"], actor_id=w["admin"], payment_id=pid,
                              reason="Transferencia devuelta", today=TODAY)
    assert await _balance(w, a) == 700000
    async with tenant_session(w["res"]) as s:
        invs = (await s.scalars(select(Invoice).order_by(Invoice.period))).all()
        assert [(i.paid_cents, i.status) for i in invs if i.apartment_id == a] == [
            (0, InvoiceStatus.OVERDUE), (0, InvoiceStatus.OVERDUE)]
        assert (await s.get(Payment, pid)).status == PaymentStatus.REVERSED
    with pytest.raises(PaymentError, match="ya está revertido"):
        async with tenant_session(w["res"]) as s:
            await reverse_payment(s, residential_id=w["res"], actor_id=w["admin"], payment_id=pid,
                                  reason="otra vez", today=TODAY)


async def test_reversion_aprovecha_otro_saldo_a_favor(w):
    a = w["apts"][0]
    await _gen(w, SEP)
    p1 = await _pay(w, a, 350000, "p1", date(2026, 9, 2))
    await _pay(w, a, 350000, "p2", date(2026, 9, 3))  # duplicado: queda a favor
    async with tenant_session(w["res"]) as s:
        assert await apartment_credit_cents(s, w["res"], a) == 350000
        await reverse_payment(s, residential_id=w["res"], actor_id=w["admin"], payment_id=p1,
                              reason="Duplicado", today=TODAY)
        sep = await s.scalar(select(Invoice).where(Invoice.apartment_id == a))
        assert sep.paid_cents == 350000 and sep.status == InvoiceStatus.PAID
        assert await apartment_credit_cents(s, w["res"], a) == 0
    assert await _balance(w, a) == 0


async def test_anular_cuota(w):
    a = w["apts"][0]
    await _gen(w, NOV)
    async with tenant_session(w["res"]) as s:
        inv = await s.scalar(select(Invoice).where(Invoice.apartment_id == a))
        await void_invoice(s, residential_id=w["res"], actor_id=w["admin"], invoice_id=inv.id,
                           reason="Apartamento vacío ese mes", today=TODAY)
    assert await _balance(w, a) == 0
    await _gen(w, NOV)  # la generación no la vuelve a crear
    async with tenant_session(w["res"]) as s:
        assert await s.scalar(select(func.count()).where(Invoice.apartment_id == a)) == 1


async def test_no_se_anula_una_cuota_con_pagos(w):
    a = w["apts"][0]
    await _gen(w, NOV)
    await _pay(w, a, 100000, "parcial")
    with pytest.raises(BillingError, match="Revierte primero"):
        async with tenant_session(w["res"]) as s:
            inv = await s.scalar(select(Invoice).where(Invoice.apartment_id == a))
            await void_invoice(s, residential_id=w["res"], actor_id=w["admin"], invoice_id=inv.id,
                               reason="x", today=TODAY)


async def test_cuota_puntual_para_varios_apartamentos(w):
    async with tenant_session(w["res"]) as s:
        n = await create_manual_invoices(s, residential_id=w["res"], actor_id=w["admin"],
                                         apartment_ids=w["apts"], concept="Derrama pintura",
                                         amount_cents=150000, due_date=date(2026, 11, 30), today=TODAY)
    assert n == 3
    for a in w["apts"]:
        assert await _balance(w, a) == 150000
    with pytest.raises(BillingError, match="anterior a hoy"):
        async with tenant_session(w["res"]) as s:
            await create_manual_invoices(s, residential_id=w["res"], actor_id=w["admin"], apartment_ids=w["apts"],
                                         concept="x", amount_cents=1, due_date=date(2026, 1, 1), today=TODAY)


async def test_listados_y_morosidad(w):
    a1, a2, _ = w["apts"]
    await _gen(w, SEP, OCT, NOV)
    await _pay(w, a1, 1050000, "todo")
    await _pay(w, a2, 350000, "uno")  # A-102 paga septiembre; debe octubre (vencida) y noviembre
    async with tenant_session(w["res"]) as s:
        overdue = await list_invoices(s, w["res"], InvoiceFilters(status="overdue"), TODAY)
        assert [(i.apartment, i.period) for i in overdue] == [("A-102", OCT)]
        nov = await list_invoices(s, w["res"], InvoiceFilters(period=NOV), TODAY)
        assert len(nov) == 2
        pays = await list_payments(s, w["res"], PaymentFilters(search="a-102"))
        assert [p.amount_cents for p in pays] == [350000] and pays[0].allocated_cents == 350000
        rows = await delinquency(s, w["res"], DelinquencyFilters(), TODAY)
        assert [(r.apartment, r.overdue_cents, r.overdue_count, r.bucket) for r in rows] == [
            ("A-102", 350000, 1, "1–30 días")]
        assert rows[0].balance_cents == 700000
        assert await delinquency(s, w["res"], DelinquencyFilters(min_cents=400000), TODAY) == []
        # A fecha 15/12 también estaría vencida la de noviembre
        later = await delinquency(s, w["res"], DelinquencyFilters(as_of=date(2026, 12, 15)), TODAY)
        assert later[0].overdue_cents == 700000 and later[0].bucket == "61–90 días"


async def test_comprobante_adjunto(w, tmp_path, monkeypatch):
    from app.lib import storage
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    a = w["apts"][0]
    pid = await _pay(w, a, 1000, "rc")
    with pytest.raises(PaymentError, match="Solo se admiten"):
        async with tenant_session(w["res"]) as s:
            await attach_receipt(s, residential_id=w["res"], actor_id=w["admin"], payment_id=pid,
                                 file_name="virus.exe", content=b"x")
    async with tenant_session(w["res"]) as s:
        await attach_receipt(s, residential_id=w["res"], actor_id=w["admin"], payment_id=pid,
                             file_name="transferencia.pdf", content=b"%PDF-1.4 prueba")
        doc_id = (await s.get(Payment, pid)).receipt_document_id
        name, content = await read_receipt(s, w["res"], doc_id)
    assert name == "transferencia.pdf" and content.startswith(b"%PDF")


async def test_generar_un_mes_despues_de_su_vencimiento():
    """Generar noviembre el día 29, con cuotas que vencían el 10, no debe fallar: quedan vencidas."""
    from datetime import date

    from sqlalchemy import select

    from app.auth.permissions import ensure_rbac
    from app.auth.service import create_first_admin
    from app.db.enums import ApartmentStatus, InvoiceStatus
    from app.db.models import Apartment, Building, Invoice, MonthlyFee, Residential
    from app.db.session import platform_session, tenant_session
    from app.modules.billing.service import generate_month, mark_overdue

    async with platform_session() as s:
        await ensure_rbac(s)
        await create_first_admin(s, name="A", email="a@t.local", password="contrasena-segura", residential_name="R")
        res = await s.scalar(select(Residential))
    async with tenant_session(res.id) as s:
        b = Building(residential_id=res.id, code="A", name="Torre A")
        s.add(b)
        await s.flush()
        apt = Apartment(residential_id=res.id, building_id=b.id, number="A-1", status=ApartmentStatus.OCCUPIED)
        s.add(apt)
        await s.flush()
        s.add(MonthlyFee(residential_id=res.id, apartment_id=apt.id, amount_cents=350000, due_day=10,
                         effective_from=date(2026, 11, 1)))
        r = await generate_month(s, residential_id=res.id, period=date(2026, 11, 1), actor_user_id=None,
                                 issue_date=date(2026, 11, 29))
        await mark_overdue(s, residential_id=res.id, today=date(2026, 11, 29))
        inv = await s.scalar(select(Invoice))
    assert r.created == 1
    assert inv.issue_date == date(2026, 11, 10) and inv.due_date == date(2026, 11, 10)
    assert inv.status == InvoiceStatus.OVERDUE
