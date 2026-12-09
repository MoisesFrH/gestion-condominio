"""Edificios, apartamentos, cuota mensual, residentes y sus vínculos."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select

from app.auth.permissions import ensure_rbac
from app.auth.service import create_first_admin
from app.db.enums import ApartmentStatus, RecordStatus
from app.db.models import (
    ApartmentResident,
    AuditLog,
    MonthlyFee,
    PaymentMethod,
    Resident,
    Residential,
)
from app.db.session import platform_session, tenant_session
from app.lib import crypto
from app.modules.billing.service import generate_month
from app.modules.ledger.service import build_statement
from app.modules.payments.service import PaymentRequest, record_payment
from app.modules.property.service import (
    ApartmentData,
    ApartmentFilters,
    BuildingData,
    FeeChange,
    PropertyError,
    can_delete_apartment,
    delete_apartment,
    delete_building,
    fee_history,
    list_apartments,
    save_apartment,
    save_building,
    set_monthly_fee,
)
from app.modules.residents.service import (
    LinkData,
    ResidentData,
    ResidentError,
    ResidentFilters,
    end_link,
    find_by_document,
    link_resident,
    links,
    list_residents,
    mask_document,
    normalize_phone,
    save_resident,
    set_resident_status,
    update_link,
)

TODAY = date(2026, 11, 7)


@pytest.fixture
async def ctx():
    async with platform_session() as s:
        await ensure_rbac(s)
        admin = await create_first_admin(s, name="Ana", email="ana@test.local",
                                         password="contrasena-segura", residential_name="Prueba")
        res = await s.scalar(select(Residential))
        return {"res": res.id, "admin": admin.id}


async def _building(c, code="A"):
    async with tenant_session(c["res"]) as s:
        return (await save_building(s, residential_id=c["res"], actor_id=c["admin"],
                                    data=BuildingData(code=code, floors=3))).id


async def _apartment(c, building_id, number="A-101", floor=1, status="available"):
    async with tenant_session(c["res"]) as s:
        return (await save_apartment(s, residential_id=c["res"], actor_id=c["admin"],
                                     data=ApartmentData(building_id=str(building_id), number=number,
                                                        floor=floor, status=status))).id


async def _resident(c, name="Luis Pérez", phone="809 555 0101", **kw):
    async with tenant_session(c["res"]) as s:
        return (await save_resident(s, residential_id=c["res"], actor_id=c["admin"],
                                    data=ResidentData(full_name=name, phone=phone, **kw))).id


# ─── edificios y apartamentos ───────────────────────────────────────────


async def test_edificio_codigo_unico_y_nombre_por_defecto(ctx):
    bid = await _building(ctx, "A")
    async with tenant_session(ctx["res"]) as s:
        from app.db.models import Building
        assert (await s.get(Building, bid)).name == "Torre A"
    with pytest.raises(PropertyError, match="Ya existe un edificio"):
        await _building(ctx, "a")


async def test_no_se_borra_edificio_con_apartamentos(ctx):
    bid = await _building(ctx)
    await _apartment(ctx, bid)
    with pytest.raises(PropertyError, match="tiene 1 apartamento"):
        async with tenant_session(ctx["res"]) as s:
            await delete_building(s, residential_id=ctx["res"], actor_id=ctx["admin"], building_id=bid)


async def test_numero_de_apartamento_unico(ctx):
    bid = await _building(ctx)
    await _apartment(ctx, bid, "A-101")
    with pytest.raises(PropertyError, match="Ya existe el apartamento"):
        await _apartment(ctx, bid, "a-101")


async def test_no_acepta_edificio_de_otro_residencial(ctx):
    async with platform_session() as s:
        other = Residential(name="Otro", slug="otro")
        s.add(other)
        await s.flush()
        from app.db.models import Building
        b = Building(residential_id=other.id, code="Z", name="Z")
        s.add(b)
    with pytest.raises(PropertyError, match="Edificio no válido"):
        await _apartment(ctx, b.id)


async def test_cambio_de_cuota_respeta_lo_ya_emitido(ctx):
    apt = await _apartment(ctx, await _building(ctx), status="occupied")
    async with tenant_session(ctx["res"]) as s:
        await set_monthly_fee(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                              change=FeeChange(350000, 10, date(2026, 9, 1)))
        await generate_month(s, residential_id=ctx["res"], period=date(2026, 9, 1), actor_user_id=None)
        await generate_month(s, residential_id=ctx["res"], period=date(2026, 10, 1), actor_user_id=None)
    with pytest.raises(PropertyError, match="Ya se emitieron cuotas"):
        async with tenant_session(ctx["res"]) as s:
            await set_monthly_fee(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                                  change=FeeChange(400000, 10, date(2026, 10, 1)))
    async with tenant_session(ctx["res"]) as s:
        await set_monthly_fee(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                              change=FeeChange(400000, 15, date(2026, 11, 20)))
        await generate_month(s, residential_id=ctx["res"], period=date(2026, 11, 1), actor_user_id=None)
        hist = await fee_history(s, apt)
        st = await build_statement(s, ctx["res"], [apt], TODAY)
    assert [(f.amount_cents, f.effective_from, f.effective_to) for f in hist] == [
        (400000, date(2026, 11, 1), None), (350000, date(2026, 9, 1), date(2026, 10, 1))]
    assert [i.amount_cents for i in st.invoices] == [400000, 350000, 350000]
    assert st.invoices[0].due_date == date(2026, 11, 15)


async def test_cuota_futura_sin_emitir_se_reemplaza(ctx):
    apt = await _apartment(ctx, await _building(ctx))
    async with tenant_session(ctx["res"]) as s:
        await set_monthly_fee(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                              change=FeeChange(300000, 10, date(2026, 12, 1)))
        await set_monthly_fee(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                              change=FeeChange(320000, 10, date(2026, 12, 1)))
        active = (await s.scalars(select(MonthlyFee).where(MonthlyFee.is_active.is_(True)))).all()
    assert [f.amount_cents for f in active] == [320000]


async def test_apartamento_con_historial_no_se_puede_borrar(ctx):
    apt = await _apartment(ctx, await _building(ctx))
    async with tenant_session(ctx["res"]) as s:
        assert await can_delete_apartment(s, apt)
        await set_monthly_fee(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                              change=FeeChange(100000, 10, date(2026, 11, 1)))
        await generate_month(s, residential_id=ctx["res"], period=date(2026, 11, 1), actor_user_id=None)
    with pytest.raises(PropertyError, match="cuotas o pagos"):
        async with tenant_session(ctx["res"]) as s:
            await delete_apartment(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt)


async def test_lista_de_apartamentos_con_filtros_y_estado_de_pago(ctx):
    bid = await _building(ctx)
    a1 = await _apartment(ctx, bid, "A-101", 1, "occupied")
    a2 = await _apartment(ctx, bid, "A-201", 2, "occupied")
    await _apartment(ctx, bid, "A-202", 2)
    r = await _resident(ctx, "Carmen Núñez")
    async with tenant_session(ctx["res"]) as s:
        for apt in (a1, a2):
            await set_monthly_fee(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                                  change=FeeChange(350000, 10, date(2026, 10, 1)))
        await generate_month(s, residential_id=ctx["res"], period=date(2026, 10, 1), actor_user_id=None)
        await record_payment(s, PaymentRequest(ctx["res"], a1, 350000, date(2026, 10, 5),
                                               await s.scalar(select(PaymentMethod.id)),
                                               "k"), actor_user_id=ctx["admin"], today=TODAY)
        await link_resident(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=a2,
                            resident_id=r, data=LinkData(is_primary_contact=True), today=TODAY)
        rows = await list_apartments(s, ctx["res"], ApartmentFilters(), TODAY)
        by_num = {x.number: x for x in rows}
        assert by_num["A-101"].payment_state == "paid" and by_num["A-101"].balance_cents == 0
        assert by_num["A-201"].payment_state == "overdue" and by_num["A-201"].balance_cents == 350000
        assert by_num["A-202"].payment_state == "none" and by_num["A-202"].fee_cents is None
        assert by_num["A-201"].residents == ["Carmen Núñez"]
        assert [x.number for x in await list_apartments(s, ctx["res"], ApartmentFilters(floor=2), TODAY)] \
            == ["A-201", "A-202"]
        assert [x.number for x in await list_apartments(s, ctx["res"], ApartmentFilters(search="carmen"), TODAY)] \
            == ["A-201"]
        assert [x.number for x in await list_apartments(s, ctx["res"], ApartmentFilters(payment="overdue"), TODAY)] \
            == ["A-201"]
        assert [x.number for x in await list_apartments(s, ctx["res"], ApartmentFilters(status="available"), TODAY)] \
            == ["A-202"]


# ─── residentes ─────────────────────────────────────────────────────────


def test_telefonos_se_normalizan():
    assert normalize_phone("809-555-0101", "DO") == "+18095550101"
    assert normalize_phone("(829) 555 0101", "DO") == "+18295550101"
    assert normalize_phone("+34 612 34 56 78", "DO") == "+34612345678"
    with pytest.raises(ResidentError, match="no es válido"):
        normalize_phone("12345", "DO")


async def test_whatsapp_no_se_puede_repetir(ctx):
    await _resident(ctx, "Luis", "8095550101")
    with pytest.raises(ResidentError, match="ya está registrado para Luis"):
        await _resident(ctx, "Otro", "+1 809 555 0101")


async def test_autorizaciones_exigen_contacto(ctx):
    with pytest.raises(ResidentError, match="hace falta un email"):
        await _resident(ctx, "Sin email", email_opt_in=True)
    rid = await _resident(ctx, "Con WhatsApp", whatsapp_opt_in=True)
    async with tenant_session(ctx["res"]) as s:
        r = await s.get(Resident, rid)
        assert r.whatsapp_opt_in and r.whatsapp_opt_in_at and r.whatsapp_opt_in_source == "panel"


async def test_documento_se_guarda_cifrado_y_se_puede_buscar(ctx):
    rid = await _resident(ctx, document_id="001-1234567-8")
    async with tenant_session(ctx["res"]) as s:
        r = await s.get(Resident, rid)
        assert "1234567" not in (r.document_id_enc or "")
        assert crypto.decrypt(r.document_id_enc) == "00112345678"
        assert mask_document(r).endswith("5678") and mask_document(r).startswith("•")
        assert (await find_by_document(s, ctx["res"], "001 1234567 8")).id == rid


async def test_vinculos_un_responsable_de_pago_y_mudanza(ctx):
    bid = await _building(ctx)
    apt = await _apartment(ctx, bid)
    owner = await _resident(ctx, "Dueña", "8095550101")
    tenant = await _resident(ctx, "Inquilino", "8095550102")
    async with tenant_session(ctx["res"]) as s:
        l1 = await link_resident(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                                 resident_id=owner, today=TODAY,
                                 data=LinkData("owner", True, True, True, True))
        l2 = await link_resident(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                                 resident_id=tenant, today=TODAY,
                                 data=LinkData("tenant", is_billing_responsible=True))
        assert not l1.is_billing_responsible and l2.is_billing_responsible
        assert l2.can_view_financials  # el responsable de pago siempre puede ver sus finanzas
        from app.db.models import Apartment
        assert (await s.get(Apartment, apt)).status == ApartmentStatus.OCCUPIED
    with pytest.raises(ResidentError, match="ya está vinculado"):
        async with tenant_session(ctx["res"]) as s:
            await link_resident(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                                resident_id=tenant, today=TODAY, data=LinkData("tenant"))
    async with tenant_session(ctx["res"]) as s:
        await end_link(s, residential_id=ctx["res"], actor_id=ctx["admin"], link_id=l2.id, today=TODAY)
        current = await links(s, ctx["res"], apartment_id=apt, include_past=False)
        everything = await links(s, ctx["res"], apartment_id=apt)
    assert [lv.resident for lv in current] == ["Dueña"]
    assert len(everything) == 2 and everything[-1].end_date == TODAY
    # Vuelve a mudarse: se reabre el mismo vínculo
    async with tenant_session(ctx["res"]) as s:
        again = await link_resident(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                                    resident_id=tenant, today=TODAY, data=LinkData("tenant"))
        assert again.id == l2.id and again.end_date is None
        await update_link(s, residential_id=ctx["res"], actor_id=ctx["admin"], link_id=again.id,
                          data=LinkData("tenant", can_view_financials=True))
        assert again.can_view_financials and not again.is_billing_responsible


async def test_desactivar_residente_cierra_sus_vinculos(ctx):
    apt = await _apartment(ctx, await _building(ctx))
    rid = await _resident(ctx)
    async with tenant_session(ctx["res"]) as s:
        await link_resident(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                            resident_id=rid, today=TODAY, data=LinkData())
        await set_resident_status(s, residential_id=ctx["res"], actor_id=ctx["admin"],
                                  resident_id=rid, active=False, today=TODAY)
        link = await s.scalar(select(ApartmentResident))
        assert link.end_date == TODAY
        rows_active = await list_residents(s, ctx["res"], ResidentFilters())
        rows_all = await list_residents(s, ctx["res"], ResidentFilters(status=None))
    assert rows_active == [] and rows_all[0].status == RecordStatus.INACTIVE
    with pytest.raises(ResidentError, match="inactivo"):
        async with tenant_session(ctx["res"]) as s:
            await link_resident(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                                resident_id=rid, today=TODAY, data=LinkData())


async def test_busqueda_de_residentes(ctx):
    bid = await _building(ctx)
    apt = await _apartment(ctx, bid, "A-305", 3)
    rid = await _resident(ctx, "Rosa Almonte", "8295557788", email="rosa@ejemplo.com")
    await _resident(ctx, "Pedro Díaz", "8095550000")
    async with tenant_session(ctx["res"]) as s:
        await link_resident(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                            resident_id=rid, today=TODAY, data=LinkData("tenant"))
        names = lambda rows: [r.full_name for r in rows]  # noqa: E731
        assert names(await list_residents(s, ctx["res"], ResidentFilters(search="almonte"))) == ["Rosa Almonte"]
        assert names(await list_residents(s, ctx["res"], ResidentFilters(search="a-305"))) == ["Rosa Almonte"]
        assert names(await list_residents(s, ctx["res"], ResidentFilters(search="7788"))) == ["Rosa Almonte"]
        assert names(await list_residents(s, ctx["res"], ResidentFilters(relation="tenant"))) == ["Rosa Almonte"]
        assert names(await list_residents(s, ctx["res"], ResidentFilters(building_id=str(bid)))) == ["Rosa Almonte"]


async def test_todo_queda_auditado(ctx):
    apt = await _apartment(ctx, await _building(ctx))
    rid = await _resident(ctx)
    async with tenant_session(ctx["res"]) as s:
        await link_resident(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                            resident_id=rid, today=TODAY, data=LinkData())
        await set_monthly_fee(s, residential_id=ctx["res"], actor_id=ctx["admin"], apartment_id=apt,
                              change=FeeChange(100000, 10, TODAY))
        actions = set((await s.scalars(select(AuditLog.action))).all())
    assert {"building.create", "apartment.create", "resident.create", "apartment_resident.link",
            "monthly_fee.set"} <= actions
