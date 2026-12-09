"""Usuarios, sesiones, bloqueo por intentos, 2FA y permisos."""

from __future__ import annotations

import pyotp
import pytest
from sqlalchemy import select

from app.auth.permissions import ensure_rbac
from app.auth.service import (
    AuthError,
    add_membership,
    authenticate,
    create_first_admin,
    enable_totp,
    load_context,
    logout,
    needs_setup,
    start_session,
    verify_second_factor,
)
from app.db.models import Residential, User
from app.db.session import platform_session

PWD = "contrasena-segura"


async def _admin() -> User:
    async with platform_session() as s:
        await ensure_rbac(s)
        return await create_first_admin(s, name="Ana", email="Ana@Test.local", password=PWD,
                                        residential_name="Residencial Uno")


async def test_configuracion_inicial_solo_una_vez():
    async with platform_session() as s:
        assert await needs_setup(s)
    await _admin()
    with pytest.raises(AuthError, match="ya se realizó"):
        await _admin()


async def test_contrasena_corta_rechazada():
    async with platform_session() as s:
        await ensure_rbac(s)
        with pytest.raises(AuthError, match="10 caracteres"):
            await create_first_admin(s, name="A", email="a@b.co", password="corta",
                                     residential_name="R")


async def test_login_y_contexto_de_superadmin():
    await _admin()
    async with platform_session() as s:
        user = await authenticate(s, "ana@test.local", PWD)  # email sin distinguir mayúsculas
        token = await start_session(s, user)
    async with platform_session() as s:
        ctx = await load_context(s, token, None)
    assert ctx and ctx.active and ctx.active.name == "Residencial Uno"
    assert ctx.can("residentials.manage") and ctx.can("payments.create")
    async with platform_session() as s:
        await logout(s, token)
    async with platform_session() as s:
        assert await load_context(s, token, None) is None


async def test_bloqueo_tras_cinco_intentos_fallidos():
    await _admin()
    for _ in range(5):
        with pytest.raises(AuthError, match="incorrectos"):
            async with platform_session() as s:
                await authenticate(s, "ana@test.local", "mala-contrasena")
    with pytest.raises(AuthError, match="Demasiados intentos"):
        async with platform_session() as s:
            await authenticate(s, "ana@test.local", PWD)  # ni con la buena


async def test_email_inexistente_mismo_mensaje():
    await _admin()
    with pytest.raises(AuthError, match="Email o contraseña incorrectos"):
        async with platform_session() as s:
            await authenticate(s, "nadie@test.local", PWD)


async def test_dos_pasos_exige_codigo_antes_de_entrar():
    admin = await _admin()
    secret = pyotp.random_base32()
    async with platform_session() as s:
        await enable_totp(s, await s.get(User, admin.id), secret, pyotp.TOTP(secret).now())
    async with platform_session() as s:
        user = await authenticate(s, "ana@test.local", PWD)
        token = await start_session(s, user)
    async with platform_session() as s:
        ctx = await load_context(s, token, None)
        assert ctx and not ctx.session.mfa_passed
    with pytest.raises(AuthError, match="Código incorrecto"):
        async with platform_session() as s:
            await verify_second_factor(s, token, "000000")
    async with platform_session() as s:
        await verify_second_factor(s, token, pyotp.TOTP(secret).now())
    async with platform_session() as s:
        assert (await load_context(s, token, None)).session.mfa_passed
    async with platform_session() as s:
        stored = await s.get(User, admin.id)
        assert stored.totp_secret_enc and secret not in stored.totp_secret_enc  # guardado cifrado


async def test_personal_solo_ve_su_residencial_y_sus_permisos():
    await _admin()
    async with platform_session() as s:
        res = await s.scalar(select(Residential))
        staff = User(name="Pedro", email="pedro@test.local",
                     password_hash=(await s.get(User, (await s.scalar(select(User.id))))).password_hash)
        s.add(staff)
        await s.flush()
        await add_membership(s, user_id=staff.id, residential_id=res.id, role_key="staff")
        other = Residential(name="Otro", slug="otro")
        s.add(other)
    async with platform_session() as s:
        token = await start_session(s, await authenticate(s, "pedro@test.local", PWD))
    async with platform_session() as s:
        ctx = await load_context(s, token, str(other.id))  # pide uno ajeno
    assert [r.name for r in ctx.residentials] == ["Residencial Uno"]
    assert ctx.active.name == "Residencial Uno"
    assert ctx.can("payments.create") and not ctx.can("payments.reverse")
    assert not ctx.can("residentials.manage")
