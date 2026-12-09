"""Usuarios y roles, métodos de pago y auditoría."""

from __future__ import annotations

import pytest
from nicegui.testing import User
from sqlalchemy import select

from app.auth.permissions import ensure_rbac
from app.auth.service import (
    AuthError,
    authenticate,
    change_password,
    create_first_admin,
    load_context,
    start_session,
)
from app.db.models import Residential
from app.db.models import User as DbUser
from app.db.session import platform_session, tenant_session
from app.modules.audit_log.service import AuditFilters, list_audit
from app.modules.residentials.service import (
    ResidentialError,
    list_payment_methods,
    save_payment_method,
)
from app.modules.users.service import (
    UserAdminError,
    add_member,
    change_role,
    delete_role,
    list_members,
    list_roles,
    reset_password,
    save_role,
    set_member_active,
)
from tests.test_interfaz import _setup


@pytest.fixture
async def w():
    async with platform_session() as s:
        await ensure_rbac(s)
        admin = await create_first_admin(s, name="Ana", email="ana@test.local", password="contrasena-segura",
                                         residential_name="Las Palmas")
        res = await s.scalar(select(Residential))
    return {"res": res.id, "admin": admin.id}


async def _roles(w):
    async with tenant_session(w["res"]) as s:
        return {r.key: r for r in await list_roles(s, w["res"])}


async def _login(email, pwd, residential=None):
    async with platform_session() as s:
        token = await start_session(s, await authenticate(s, email, pwd))
    async with platform_session() as s:
        return await load_context(s, token, residential)


async def test_alta_de_personal_con_contrasena_provisional(w):
    roles = await _roles(w)
    async with tenant_session(w["res"]) as s:
        user, created = await add_member(s, residential_id=w["res"], actor_id=w["admin"], name="Pedro",
                                         email="Pedro@Test.local", role_id=roles["staff"].id,
                                         temp_password="provisional-123")
    assert created
    ctx = await _login("pedro@test.local", "provisional-123")
    assert ctx.user.must_change_password and ctx.can("payments.create") and not ctx.can("users.manage")
    async with platform_session() as s:
        u = await s.get(DbUser, user.id)
        with pytest.raises(AuthError, match="distinta"):
            await change_password(s, u, "provisional-123", "provisional-123")
        await change_password(s, u, "provisional-123", "mi-clave-definitiva")
    ctx = await _login("pedro@test.local", "mi-clave-definitiva")
    assert not ctx.user.must_change_password


async def test_email_existente_solo_recibe_acceso(w):
    roles = await _roles(w)
    async with platform_session() as s:
        other = Residential(name="Otro", slug="otro")
        s.add(other)
    async with tenant_session(w["res"]) as s:
        await add_member(s, residential_id=w["res"], actor_id=w["admin"], name="Pedro", email="p@test.local",
                         role_id=roles["staff"].id, temp_password="provisional-123")
        with pytest.raises(UserAdminError, match="ya tiene acceso"):
            await add_member(s, residential_id=w["res"], actor_id=w["admin"], name="Pedro", email="p@test.local",
                             role_id=roles["staff"].id, temp_password="x")
    async with tenant_session(other.id) as s:
        _, created = await add_member(s, residential_id=other.id, actor_id=w["admin"], name="", email="p@test.local",
                                      role_id=roles["admin"].id, temp_password=None)
    assert not created
    ctx = await _login("p@test.local", "provisional-123", str(other.id))
    assert ctx.active.name == "Otro" and ctx.can("payments.reverse")  # admin en «Otro»
    ctx = await _login("p@test.local", "provisional-123", str(w["res"]))
    assert not ctx.can("payments.reverse")  # personal en «Las Palmas»


async def test_rol_personalizado(w):
    async with tenant_session(w["res"]) as s:
        with pytest.raises(UserAdminError, match="superadministrador"):
            await save_role(s, residential_id=w["res"], actor_id=w["admin"], name="X",
                            permissions={"residentials.manage"})
        role = await save_role(s, residential_id=w["res"], actor_id=w["admin"], name="Conserje",
                               permissions={"dashboard.read", "payments.read", "payments.create"})
        user, _ = await add_member(s, residential_id=w["res"], actor_id=w["admin"], name="Juan",
                                   email="juan@test.local", role_id=role.id, temp_password="provisional-123")
        with pytest.raises(UserAdminError, match="Hay usuarios"):
            await delete_role(s, residential_id=w["res"], actor_id=w["admin"], role_id=role.id)
        with pytest.raises(UserAdminError, match="Ya existe un rol"):
            await save_role(s, residential_id=w["res"], actor_id=w["admin"], name="administrador",
                            permissions={"dashboard.read"})
    ctx = await _login("juan@test.local", "provisional-123")
    assert ctx.permissions == {"dashboard.read", "payments.read", "payments.create"}
    roles = await _roles(w)
    async with tenant_session(w["res"]) as s:
        member = next(m for m in await list_members(s, w["res"]) if m.email == "juan@test.local")
        await change_role(s, residential_id=w["res"], actor_id=w["admin"], membership_id=member.membership_id,
                          role_id=roles["staff"].id)
        await delete_role(s, residential_id=w["res"], actor_id=w["admin"], role_id=role.id)


async def test_quitar_acceso_cierra_sesiones_y_restablecer(w):
    roles = await _roles(w)
    async with tenant_session(w["res"]) as s:
        await add_member(s, residential_id=w["res"], actor_id=w["admin"], name="Luis", email="luis@test.local",
                         role_id=roles["staff"].id, temp_password="provisional-123")
        member = next(m for m in await list_members(s, w["res"]) if m.email == "luis@test.local")
    async with platform_session() as s:
        token = await start_session(s, await authenticate(s, "luis@test.local", "provisional-123"))
    async with tenant_session(w["res"]) as s:
        await set_member_active(s, residential_id=w["res"], actor_id=w["admin"],
                                membership_id=member.membership_id, active=False)
        admin_member = next(m for m in await list_members(s, w["res"]) if m.email == "ana@test.local")
        assert admin_member.is_platform_admin
    async with platform_session() as s:
        assert await load_context(s, token, None) is None  # sesión revocada
    async with tenant_session(w["res"]) as s:
        await set_member_active(s, residential_id=w["res"], actor_id=w["admin"],
                                membership_id=member.membership_id, active=True)
        await reset_password(s, residential_id=w["res"], actor_id=w["admin"], membership_id=member.membership_id,
                             temp_password="otra-provisional")
    ctx = await _login("luis@test.local", "otra-provisional")
    assert ctx.user.must_change_password


async def test_metodos_de_pago(w):
    async with tenant_session(w["res"]) as s:
        m = await save_payment_method(s, residential_id=w["res"], actor_id=w["admin"], name="Transferencia BHD",
                                      kind="bank_transfer", instructions="Cuenta 123")
        with pytest.raises(ResidentialError, match="Ya existe"):
            await save_payment_method(s, residential_id=w["res"], actor_id=w["admin"], name="transferencia bhd",
                                      kind="bank_transfer", instructions=None)
        for x in await list_payment_methods(s, w["res"]):
            if x.id != m.id:
                await save_payment_method(s, residential_id=w["res"], actor_id=w["admin"], name=x.name,
                                          kind=x.kind.value, instructions=None, is_active=False, method_id=x.id)
        with pytest.raises(ResidentialError, match="al menos un"):
            await save_payment_method(s, residential_id=w["res"], actor_id=w["admin"], name=m.name,
                                      kind="bank_transfer", instructions=None, is_active=False, method_id=m.id)


async def test_auditoria_describe_los_cambios(w):
    async with tenant_session(w["res"]) as s:
        await save_payment_method(s, residential_id=w["res"], actor_id=w["admin"], name="Zelle", kind="other",
                                  instructions=None)
        rows = await list_audit(s, w["res"], AuditFilters(area="Configuración"), "DOP", include_platform=False)
    assert rows[0].action == "Guardó un método de pago" and rows[0].who == "Ana"
    assert "Nombre: Zelle" in rows[0].details


async def test_pantallas_de_administracion(user: User) -> None:
    await _setup(user)
    await user.open("/usuarios")
    await user.should_see("Usuarios y roles")
    user.find(marker="add-user").click()
    await user.should_see(marker="new-user-name")
    user.find(marker="new-user-name").type("Marta Gómez")
    user.find(marker="new-user-email").type("marta@test.local")
    user.find(marker="new-user-save").click()
    await user.should_see(marker="credentials")
    user.find(marker="credentials-done").click()
    await user.should_see("Marta Gómez")
    await user.should_see("Contraseña provisional")
    await user.open("/configuracion")
    await user.should_see("Métodos de pago")
    await user.should_see("Transferencia bancaria")
    await user.open("/auditoria")
    await user.should_see("registros")  # las filas de la tabla se comprueban en test_auditoria_describe_los_cambios


async def test_contrasena_provisional_obliga_a_cambiarla(user: User) -> None:
    await _setup(user)
    async with platform_session() as s:
        u = await s.scalar(select(DbUser))
        u.must_change_password = True
    await user.open("/apartamentos")
    await user.should_see(marker="must-change")
    user.find(marker="pwd-current").type("contrasena-segura")
    user.find(marker="pwd-new").type("contrasena-nueva-1")
    user.find(marker="pwd-save").click()
    await user.should_see(marker="residential-select")
    await user.open("/apartamentos")
    await user.should_not_see(marker="must-change")
