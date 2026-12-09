"""Quién está mirando la página: sesión, residencial activo y permisos.

Cada página protegida empieza con ``ctx = await page_context()``. Si no hay
sesión o falta la verificación en dos pasos, redirige y devuelve ``None``.
Dentro del diseño de la página, ``require(ctx, "permiso")`` muestra un aviso y
devuelve False si el usuario no tiene ese permiso.
"""

from __future__ import annotations

from nicegui import app, ui

from app.auth.permissions import FINANCIAL
from app.auth.service import AuthContext, load_context, needs_setup
from app.config import get_settings
from app.db.session import platform_session

TOKEN_KEY = "session_token"
RESIDENTIAL_KEY = "residential_id"


async def page_context(*, account_page: bool = False) -> AuthContext | None:
    token = app.storage.user.get(TOKEN_KEY)
    async with platform_session() as s:
        if await needs_setup(s):
            ui.navigate.to("/configuracion-inicial")
            return None
        ctx = await load_context(s, token, app.storage.user.get(RESIDENTIAL_KEY))
    if ctx is None:
        app.storage.user.pop(TOKEN_KEY, None)
        ui.navigate.to("/login")
        return None
    if not ctx.session.mfa_passed:
        ui.navigate.to("/login/verificacion")
        return None
    if ctx.active:
        app.storage.user[RESIDENTIAL_KEY] = str(ctx.active.id)
    if ctx.user.must_change_password and not account_page:
        ui.navigate.to("/mi-cuenta?cambiar=1")
        return None
    if get_settings().require_2fa and not ctx.user.totp_enabled and ctx.permissions & FINANCIAL:
        # En producción, quien maneja dinero debe activar 2FA antes de seguir.
        if not account_page:
            ui.navigate.to("/mi-cuenta?activar2fa=1")
            return None
    return ctx


def require(ctx: AuthContext, permission: str) -> bool:
    if ctx.can(permission):
        return True
    with ui.column().classes("w-full items-center p-16 gap-2"):
        ui.icon("lock", size="40px").classes("muted")
        ui.label("No tienes permiso para ver esta sección.").classes("text-lg font-semibold")
        ui.label("Pide acceso a un administrador del residencial.").classes("muted")
        ui.button("Volver al panel", on_click=lambda: ui.navigate.to("/")).props("flat")
    return False
