"""Configuración inicial, inicio de sesión y verificación en dos pasos."""

from __future__ import annotations

from fastapi import Request
from nicegui import app, ui

from app.auth.service import (
    AuthError,
    authenticate,
    create_first_admin,
    get_session,
    needs_setup,
    start_session,
    verify_second_factor,
)
from app.db.models import User
from app.db.session import platform_session
from app.ui.context import TOKEN_KEY
from app.ui.theme import apply_page_theme


def _auth_frame(title: str, subtitle: str) -> ui.column:
    apply_page_theme()
    ui.page_title(f"{title} | Condominios")
    with ui.column().classes("w-full min-h-screen items-center justify-center px-4 py-10"):
        with ui.row().classes("items-center gap-2 mb-6"):
            ui.icon("holiday_village", size="30px").classes("text-primary")
            ui.label("Condominios").classes("text-xl font-bold tracking-tight")
        with ui.column().classes("panel w-full max-w-[420px] p-8 gap-4") as box:
            ui.label(title).classes("text-2xl font-bold tracking-tight")
            ui.label(subtitle).classes("muted -mt-2")
    return box


def _error_label() -> ui.label:
    return ui.label().classes("text-sm").style("color:var(--hibiscus)").mark("form-error")


@ui.page("/configuracion-inicial")
async def setup_page() -> None:
    async with platform_session() as s:
        if not await needs_setup(s):
            ui.navigate.to("/login")
            return
    box = _auth_frame("Configuración inicial",
                      "Crea tu usuario de administrador y el primer residencial.")
    with box:
        name = ui.input("Tu nombre").classes("w-full").mark("setup-name")
        email = ui.input("Email").classes("w-full").mark("setup-email")
        pwd = ui.input("Contraseña (mínimo 10 caracteres)", password=True,
                       password_toggle_button=True).classes("w-full").mark("setup-password")
        res = ui.input("Nombre del residencial").classes("w-full").mark("setup-residential")
        error = _error_label()

        async def submit() -> None:
            error.set_text("")
            try:
                async with platform_session() as s:
                    user = await create_first_admin(s, name=name.value, email=email.value,
                                                     password=pwd.value,
                                                     residential_name=res.value)
                    token = await start_session(s, user)
            except AuthError as e:
                error.set_text(str(e))
                return
            app.storage.user[TOKEN_KEY] = token
            ui.navigate.to("/")

        ui.button("Crear y entrar", on_click=submit).classes("w-full mt-2").props("unelevated") \
            .mark("setup-submit")


@ui.page("/login")
async def login_page(request: Request) -> None:
    async with platform_session() as s:
        if await needs_setup(s):
            ui.navigate.to("/configuracion-inicial")
            return
        if await get_session(s, app.storage.user.get(TOKEN_KEY)):
            ui.navigate.to("/")
            return
    box = _auth_frame("Iniciar sesión", "Accede al panel de administración.")
    with box:
        email = ui.input("Email").classes("w-full").mark("login-email")
        pwd = ui.input("Contraseña", password=True, password_toggle_button=True) \
            .classes("w-full").mark("login-password")
        error = _error_label()

        async def submit() -> None:
            error.set_text("")
            try:
                async with platform_session() as s:
                    user: User = await authenticate(s, email.value or "", pwd.value or "")
                    token = await start_session(
                        s, user, ip=request.client.host if request.client else None,
                        user_agent=request.headers.get("user-agent"),
                    )
                    needs_code = user.totp_enabled
            except AuthError as e:
                error.set_text(str(e))
                return
            app.storage.user[TOKEN_KEY] = token
            ui.navigate.to("/login/verificacion" if needs_code else "/")

        pwd.on("keydown.enter", submit)
        ui.button("Entrar", on_click=submit).classes("w-full mt-2").props("unelevated") \
            .mark("login-submit")


@ui.page("/login/verificacion")
async def second_factor_page() -> None:
    token = app.storage.user.get(TOKEN_KEY)
    async with platform_session() as s:
        session = await get_session(s, token)
    if session is None:
        ui.navigate.to("/login")
        return
    if session.mfa_passed:
        ui.navigate.to("/")
        return
    box = _auth_frame("Verificación en dos pasos",
                      "Escribe el código de 6 dígitos de tu app de autenticación.")
    with box:
        code = ui.input("Código").props('inputmode=numeric maxlength=6 autocomplete=one-time-code') \
            .classes("w-full").mark("totp-code")
        error = _error_label()

        async def submit() -> None:
            try:
                async with platform_session() as s:
                    await verify_second_factor(s, token, code.value or "")
            except AuthError as e:
                error.set_text(str(e))
                return
            ui.navigate.to("/")

        code.on("keydown.enter", submit)
        ui.button("Verificar", on_click=submit).classes("w-full mt-2").props("unelevated") \
            .mark("totp-submit")
        ui.button("Usar otra cuenta", on_click=lambda: (app.storage.user.pop(TOKEN_KEY, None),
                                                       ui.navigate.to("/login"))).props("flat")
