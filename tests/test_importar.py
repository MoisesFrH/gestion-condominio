"""Importación desde Excel: validación, coincidencias, todo o nada y reimportación."""

from __future__ import annotations

import io
from datetime import date

import pytest
from nicegui.testing import User
from openpyxl import Workbook, load_workbook
from sqlalchemy import func, select

from app.auth.permissions import ensure_rbac
from app.auth.service import create_first_admin
from app.db.models import Apartment, ApartmentResident, Building, MonthlyFee, Resident, Residential
from app.db.session import platform_session, tenant_session
from app.modules.billing.service import generate_month
from app.modules.importer.service import (
    APT_COLUMNS,
    RES_COLUMNS,
    ImportError_,
    analyze,
    execute,
    template_xlsx,
)
from tests.test_interfaz import _setup

TODAY = date(2026, 11, 7)


def xlsx(apts: list[list], residents: list[list]) -> bytes:
    wb = Workbook()
    a = wb.active
    a.title = "Apartamentos"
    a.append(APT_COLUMNS)
    for r in apts:
        a.append(r)
    r_ = wb.create_sheet("Residentes")
    r_.append(RES_COLUMNS)
    for r in residents:
        r_.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


GOOD = xlsx(
    [["A", "A-101", 1, 95, "Ocupado", 3500, 10], ["A", "A-102", 1, 110, None, "4,200.50", None],
     ["B", "B-101", 1, None, "Disponible", None, None]],
    [["A-101", "María Pérez", "Propietario", "809 555 0100", None, "maria@ej.com", "001-0000000-1",
      None, None, None, None, "Sí", "No"],
     ["A-101", "José Pérez", "Familiar autorizado", "829 555 0101", None, None, None, None, None, None, None, "Sí", None],
     ["A-102", "Luis Díaz", "Inquilino", "8095550102", None, None, None, None, None, None, None, None, None],
     ["A-102", "María Pérez", "Propietario", "+1 809 555 0100", None, None, None, "No", "No", "Sí", "Sí", "Sí", "No"]],
)


@pytest.fixture
async def w():
    async with platform_session() as s:
        await ensure_rbac(s)
        admin = await create_first_admin(s, name="Ana", email="ana@test.local", password="contrasena-segura",
                                         residential_name="Las Palmas")
        res = await s.scalar(select(Residential))
    return {"res": res.id, "admin": admin.id}


async def _analyze(w, content):
    async with tenant_session(w["res"]) as s:
        return await analyze(s, w["res"], content, TODAY)


async def _run(w, content):
    plan = await _analyze(w, content)
    async with tenant_session(w["res"]) as s:
        return plan, await execute(s, w["res"], w["admin"], plan, TODAY)


def test_plantilla_tiene_las_hojas():
    wb = load_workbook(io.BytesIO(template_xlsx()))
    assert wb.sheetnames == ["Instrucciones", "Apartamentos", "Residentes"]
    assert [c.value for c in wb["Residentes"][1]] == RES_COLUMNS


async def test_la_plantilla_de_ejemplo_se_importa(w):
    plan, r = await _run(w, template_xlsx())
    assert plan.ok and (r.apartments_new, r.residents_new, r.links) == (2, 2, 2)


async def test_importacion_completa(w):
    plan = await _analyze(w, GOOD)
    assert plan.ok, plan.errors
    assert plan.buildings_new == ["A", "B"] and plan.apartments_new == 3
    assert plan.residents_new == 3  # María aparece dos veces con el mismo WhatsApp
    assert len(plan.fee_changes) == 2
    async with tenant_session(w["res"]) as s:
        r = await execute(s, w["res"], w["admin"], plan, TODAY)
    assert (r.buildings, r.apartments_new, r.fees, r.residents_new, r.links) == (2, 3, 2, 3, 4)
    async with tenant_session(w["res"]) as s:
        apts = {a.number: a for a in (await s.scalars(select(Apartment))).all()}
        assert apts["A-102"].status.value == "occupied"  # tiene residentes y no se indicó estado
        assert apts["B-101"].status.value == "available"
        fees = {f.apartment_id: f for f in (await s.scalars(select(MonthlyFee))).all()}
        assert fees[apts["A-102"].id].amount_cents == 420050 and fees[apts["A-102"].id].due_day == 10
        links = (await s.execute(select(Apartment.number, Resident.full_name, ApartmentResident)
                                 .join(Apartment, Apartment.id == ApartmentResident.apartment_id)
                                 .join(Resident, Resident.id == ApartmentResident.resident_id))).all()
        by = {(n, name): lk for n, name, lk in links}
        # Primer residente sin columnas Sí/No → contacto principal y responsable de pago
        assert by[("A-101", "María Pérez")].is_billing_responsible and by[("A-101", "María Pérez")].can_view_financials
        assert not by[("A-101", "José Pérez")].is_billing_responsible
        assert by[("A-102", "Luis Díaz")].is_billing_responsible
        assert not by[("A-102", "María Pérez")].is_billing_responsible and by[("A-102", "María Pérez")].can_view_financials
        luis = await s.scalar(select(Resident).where(Resident.full_name == "Luis Díaz"))
        assert not luis.whatsapp_opt_in  # columna vacía → sin autorización


async def test_reimportar_no_duplica(w):
    await _run(w, GOOD)
    plan, r = await _run(w, GOOD)
    assert (plan.apartments_new, plan.residents_new, plan.links_new) == (0, 0, 0)
    assert (r.apartments_new, r.residents_new, r.links, r.fees) == (0, 0, 0, 0)
    async with tenant_session(w["res"]) as s:
        assert await s.scalar(select(func.count()).select_from(Resident)) == 3
        assert await s.scalar(select(func.count()).select_from(Building)) == 2


async def test_cambio_de_cuota_con_mes_ya_emitido_va_al_mes_siguiente(w):
    await _run(w, GOOD)
    async with tenant_session(w["res"]) as s:
        await generate_month(s, residential_id=w["res"], period=TODAY, actor_user_id=w["admin"])
    plan = await _analyze(w, xlsx([["A", "A-101", 1, 95, "Ocupado", 3800, 10]], []))
    assert plan.fee_changes == ["A-101: RD$ 3,800.00 desde diciembre 2026"]
    async with tenant_session(w["res"]) as s:
        await execute(s, w["res"], w["admin"], plan, TODAY)


async def test_errores_fila_a_fila(w):
    bad = xlsx(
        [["A", "A-101", "uno", None, "Alquilado", -5, 40], [None, "A-102"], ["A", "A-101"]],
        [["Z-999", "Nadie"], ["A-101", "Pepe", "Primo"], ["A-101", "Ana", None, "123"],
         ["A-101", "Eva", None, None, None, None, None, None, None, None, None, "Sí"],
         ["A-101", "Uno", None, "8095550001", None, None, None, None, "Sí"],
         ["A-101", "Dos", None, "8095550002", None, None, None, None, "Sí"],
         ["A-101", "Tres", None, "8095550003", None, None, None, "Quizás"]],
    )
    plan = await _analyze(w, bad)
    msgs = [(i.sheet, i.row, i.message) for i in plan.errors]
    text = "\n".join(m for *_, m in msgs)
    assert "El piso debe ser un número." in text and "Estado no válido" in text
    assert "importe mayor que cero" in text and "entre 1 y 28" in text
    assert "Faltan el edificio" in text and "está repetido" in text
    assert "Z-999 no existe" in text and "Relación no válida" in text and "no es válido" in text
    assert "Autoriza WhatsApp pero no tiene número" in text
    assert "más de un responsable de pago" in text and "Escribe Sí o No en: Contacto principal" in text
    assert not plan.ok
    with pytest.raises(ImportError_):
        async with tenant_session(w["res"]) as s:
            await execute(s, w["res"], w["admin"], plan, TODAY)
    async with tenant_session(w["res"]) as s:
        assert await s.scalar(select(func.count()).select_from(Apartment)) == 0  # nada guardado


async def test_archivo_que_no_es_excel(w):
    with pytest.raises(ImportError_, match="No se pudo leer"):
        await _analyze(w, b"esto no es un excel")


async def test_importar_desde_la_pantalla(user: User) -> None:
    await _setup(user)
    await user.open("/importar")
    await user.should_see("Importar desde Excel")
    upload = user.find(marker="import-upload").elements.pop()
    from nicegui.elements.upload_files import SmallFileUpload
    from nicegui.events import UploadEventArguments
    for handler in upload._upload_handlers:
        await handler(UploadEventArguments(sender=upload, client=upload.client,
                                           file=SmallFileUpload("residencial.xlsx", "", GOOD)))
    await user.should_see(marker="import-go")
    await user.should_see("Apartamentos nuevos")
    user.find(marker="import-go").click()
    await user.should_see(marker="import-done")
    await user.should_see("3 apartamentos nuevos")
