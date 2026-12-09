"""Mi cuenta: contraseña y verificación en dos pasos."""

from __future__ import annotations

import segno
from nicegui import ui

from app.auth.service import (
    AuthError,
    change_password,
    disable_totp,
    enable_totp,
    new_totp_secret,
    totp_uri,
)
from app.db.models import User
from app.db.session import platform_session
from app.ui.context import page_context
from app.ui.layout import page_header, shell


@ui.page("/mi-cuenta")
async def account_page(activar2fa: str | None = None, cambiar: str | None = None) -> None:
    ctx = await page_context(account_page=True)
    if ctx is None:
        return
    with shell(ctx, "Mi cuenta", "/mi-cuenta"):
        page_header("Mi cuenta", ctx.user.email)
        if ctx.user.must_change_password:
            with ui.row().classes("panel w-full p-4 items-center gap-3").style("border-color:var(--mango)"):
                ui.icon("key", size="22px").style("color:var(--mango)")
                ui.label("Estás usando una contraseña provisional. Cámbiala para poder usar la aplicación.") \
                    .mark("must-change")
        if activar2fa and not ctx.user.totp_enabled:
            with ui.row().classes("panel w-full p-4 items-center gap-3").style("border-color:var(--mango)"):
                ui.icon("shield", size="22px").style("color:var(--mango)")
                ui.label("Para gestionar pagos debes activar la verificación en dos pasos.")
        with ui.element("div").classes("w-full grid lg:grid-cols-2 gap-6 items-start"):
            _password_card(ctx.user)
            _two_factor_card(ctx.user)


def _password_card(user: User) -> None:
    with ui.column().classes("panel p-6 gap-3"):
        ui.label("Contraseña").classes("text-lg font-semibold")
        current = ui.input("Contraseña actual", password=True).classes("w-full").mark("pwd-current")
        new = ui.input("Nueva contraseña (mínimo 10 caracteres)", password=True,
                       password_toggle_button=True).classes("w-full").mark("pwd-new")
        error = ui.label().classes("text-sm").style("color:var(--hibiscus)")

        async def save() -> None:
            error.set_text("")
            try:
                async with platform_session() as s:
                    db_user = await s.get(User, user.id)
                    await change_password(s, db_user, current.value or "", new.value or "")
            except AuthError as e:
                error.set_text(str(e))
                return
            current.set_value("")
            new.set_value("")
            ui.notify("Contraseña cambiada", type="positive")
            if user.must_change_password:
                ui.navigate.to("/")

        ui.button("Cambiar contraseña", on_click=save).props("unelevated").mark("pwd-save")


def _two_factor_card(user: User) -> None:
    with ui.column().classes("panel p-6 gap-3"):
        ui.label("Verificación en dos pasos").classes("text-lg font-semibold")
        if user.totp_enabled:
            ui.label("Activada. Al iniciar sesión se te pedirá un código de tu app de autenticación.") \
                .classes("muted")
            code = ui.input("Código actual para desactivarla").props("inputmode=numeric maxlength=6")
            error = ui.label().classes("text-sm").style("color:var(--hibiscus)")

            async def disable() -> None:
                try:
                    async with platform_session() as s:
                        await disable_totp(s, await s.get(User, user.id), code.value or "")
                except AuthError as e:
                    error.set_text(str(e))
                    return
                ui.notify("Verificación en dos pasos desactivada")
                ui.navigate.reload()

            ui.button("Desactivar", on_click=disable).props("flat color=negative")
            return

        ui.label("Protege tu cuenta con un código de Google Authenticator, Microsoft Authenticator "
                 "u otra app similar.").classes("muted")
        secret = new_totp_secret()
        qr = segno.make(totp_uri(secret, user.email), error="m")
        with ui.row().classes("items-center gap-6 no-wrap"):
            ui.image(qr.svg_data_uri(scale=4, dark="#17302B")).classes("w-40 h-40 shrink-0")
            with ui.column().classes("gap-1 min-w-0"):
                ui.label("1. Escanea el código con la app.").classes("text-sm")
                ui.label("2. Si no puedes escanearlo, escribe esta clave:").classes("text-sm")
                ui.label(secret).classes("text-sm font-semibold num break-all select-all")
        code = ui.input("3. Código de 6 dígitos que muestra la app") \
            .props("inputmode=numeric maxlength=6").classes("w-full").mark("totp-setup-code")
        error = ui.label().classes("text-sm").style("color:var(--hibiscus)")

        async def enable() -> None:
            try:
                async with platform_session() as s:
                    await enable_totp(s, await s.get(User, user.id), secret, code.value or "")
            except AuthError as e:
                error.set_text(str(e))
                return
            ui.notify("Verificación en dos pasos activada", type="positive")
            ui.navigate.reload()

        ui.button("Activar", on_click=enable).props("unelevated").mark("totp-setup-submit")
