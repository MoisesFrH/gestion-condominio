"""Recorridos de interfaz: edificios, apartamentos, cuota y residentes."""

from __future__ import annotations

from nicegui.testing import User
from sqlalchemy import select

from app.db.models import Apartment, MonthlyFee, Resident
from app.db.session import platform_session
from tests.test_interfaz import _setup


async def test_alta_completa_edificio_apartamento_cuota_y_residente(user: User) -> None:
    await _setup(user)
    await user.open("/apartamentos")
    await user.should_see("Empieza creando los edificios")

    # Edificio
    user.find(marker="first-building").click()
    await user.should_see(marker="building-code")  # el diálogo se abre de forma asíncrona
    user.find(marker="building-code").type("A")
    user.find(marker="building-save").click()
    await user.should_see("Torre A")

    # Apartamento
    await user.open("/apartamentos")
    user.find(marker="new-apartment").click()
    user.find(marker="apt-number").type("A-101")
    user.find(marker="apt-save").click()
    await user.should_see("Apartamento A-101")
    await user.should_see("Este apartamento no tiene cuota configurada.")

    # Cuota mensual
    user.find(marker="fee-edit").click()
    user.find(marker="fee-amount-input").clear().type("3,500.50")
    user.find(marker="fee-save").click()
    await user.should_see(marker="fee-amount")
    await user.should_see("RD$ 3,500.50")

    # Residente nuevo vinculado desde la ficha
    user.find(marker="add-resident").click()
    await user.should_see(marker="person-name")
    user.find(marker="person-name").type("Rosa Almonte")
    user.find(marker="person-phone").type("809 555 0199")
    user.find(marker="add-save").click()
    await user.should_not_see(marker="person-name")  # el diálogo se cerró: guardado
    await user.should_see("Contacto principal")
    await user.should_see("Puede consultar sus finanzas")  # el primero queda como responsable

    async with platform_session() as s:
        apt = await s.scalar(select(Apartment))
        fee = await s.scalar(select(MonthlyFee))
        r = await s.scalar(select(Resident))
    assert apt.status.value == "occupied"  # pasa a ocupado al vincular a alguien
    assert fee.amount_cents == 350050
    assert r.whatsapp_phone == "+18095550199" and r.whatsapp_opt_in

    # Perfil del residente
    await user.open(f"/residentes/{r.id}")
    await user.should_see("Propietario de A-101")
    await user.should_see("Todavía no se le ha enviado ningún mensaje desde la plataforma.")


async def test_errores_de_validacion_se_muestran(user: User) -> None:
    await _setup(user)
    await user.open("/residentes")
    user.find(marker="new-resident").click()
    await user.should_see(marker="person-name")
    user.find(marker="person-name").type("Sin Teléfono Válido")
    user.find(marker="person-phone").type("12345")
    user.find(marker="resident-save").click()
    await user.should_see("no es válido")


async def test_filtro_de_residentes(user: User) -> None:
    await _setup(user)
    async with platform_session() as s:
        from app.db.models import Residential
        res = await s.scalar(select(Residential))
        s.add_all([Resident(residential_id=res.id, full_name="Ana Pérez"),
                   Resident(residential_id=res.id, full_name="Luis Díaz")])
    await user.open("/residentes")
    await user.should_see("2 residentes")
    user.find(marker="res-search").type("luis")
    await user.should_see("1 residente")
    await user.should_not_see("Ana Pérez")


async def test_personal_no_ve_botones_de_edicion(user: User) -> None:
    """El rol «personal» puede consultar pero no crear apartamentos ni residentes."""
    from app.auth.service import add_membership, hash_password
    from app.db.models import Residential
    from app.db.models import User as DbUser

    await _setup(user)
    async with platform_session() as s:
        res = await s.scalar(select(Residential))
        staff = DbUser(name="Pedro", email="pedro@test.local", password_hash=hash_password("contrasena-segura"))
        s.add(staff)
        await s.flush()
        await add_membership(s, user_id=staff.id, residential_id=res.id, role_key="staff")
    user.find(marker="user-menu").click()
    user.find(marker="logout").click()
    await user.should_see("Iniciar sesión")
    user.find(marker="login-email").type("pedro@test.local")
    user.find(marker="login-password").type("contrasena-segura")
    user.find(marker="login-submit").click()
    await user.should_see(marker="residential-select")
    await user.open("/residentes")
    await user.should_see("Residentes")
    await user.should_not_see(marker="new-resident")
    await user.open("/residenciales")
    await user.should_see("No tienes permiso para ver esta sección.")

