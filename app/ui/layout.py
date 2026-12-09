"""Estructura común de las páginas del panel: barra lateral, selector de
residencial y menú de usuario."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from nicegui import app, ui

from app.auth.service import AuthContext, logout
from app.db.session import platform_session
from app.ui.context import RESIDENTIAL_KEY, TOKEN_KEY
from app.ui.theme import apply_page_theme

# (ruta, icono, texto, permiso). Ruta None → sección aún no disponible.
NAV = [
    ("/", "space_dashboard", "Panel", "dashboard.read"),
    ("/apartamentos", "apartment", "Apartamentos", "apartments.read"),
    ("/residentes", "group", "Residentes", "residents.read"),
    ("/cuotas", "receipt_long", "Cuotas y pagos", "invoices.read"),
    ("/casos", "build_circle", "Casos", "cases.read"),
    ("/proyectos", "construction", "Proyectos", "projects.read"),
    ("/gastos", "receipt_long", "Gastos", "expenses.read"),
    ("/gas", "local_fire_department", "Gas", "gas.read"),
    ("/whatsapp", "chat", "WhatsApp", "inbox.read"),
    ("/informes", "insights", "Informes", "reports.read"),
    None,  # separador: administración
    ("/usuarios", "manage_accounts", "Usuarios", "users.manage"),
    ("/configuracion", "settings", "Configuración", "settings.manage"),
    ("/auditoria", "history", "Auditoría", "audit.read"),
    ("/residenciales", "domain", "Residenciales", "residentials.manage"),
]


@contextmanager
def shell(ctx: AuthContext, title: str, path: str) -> Iterator[ui.column]:
    apply_page_theme()
    ui.page_title(f"{title} | Condominios")

    with ui.left_drawer().props("width=248 breakpoint=900").classes("p-0") as drawer, \
            ui.column().classes("w-full h-full gap-0 px-3 py-4"):
        with ui.row().classes("items-center gap-2 px-2 pb-4"):
            ui.icon("holiday_village", size="26px").style("color:#7FD1BE")
            ui.label("Condominios").classes("text-lg font-bold text-white tracking-tight")
        _residential_selector(ctx)
        with ui.column().classes("w-full gap-1 mt-4"):
            for i, item in enumerate(NAV):
                if item is None:
                    if not any(x and (not x[3] or ctx.can(x[3])) for x in NAV[i + 1:]):
                        break
                    ui.element("div").classes("h-px w-full my-2").style("background:rgba(255,255,255,.08)")
                    continue
                route, icon, label, perm = item
                if perm and not ctx.can(perm):
                    continue
                if route is None:
                    with ui.element("div").classes("nav-item soon w-full"):
                        ui.icon(icon, size="20px")
                        ui.label(label).classes("grow")
                        ui.label("Pronto").classes("text-[11px] opacity-80")
                else:
                    active = " active" if route == path or (route != "/" and path.startswith(route)) else ""
                    with ui.link(target=route).classes(f"nav-item w-full{active}"):
                        ui.icon(icon, size="20px")
                        ui.label(label)
        ui.space()
        _user_menu(ctx)

    # En pantallas pequeñas la barra lateral se oculta: botón para abrirla.
    with ui.header().classes("md:hidden bg-transparent px-4 py-2"):
        ui.button(icon="menu", on_click=drawer.toggle).props("flat round color=secondary")

    with ui.column().classes("w-full max-w-[1240px] mx-auto px-4 md:px-8 pb-12 gap-6") as content:
        yield content


def _residential_selector(ctx: AuthContext) -> None:
    if not ctx.residentials:
        ui.label("Sin residenciales").classes("text-sm px-2").style("color:#9DB3AE")
        return
    options = {str(r.id): r.name for r in ctx.residentials}

    def change(e) -> None:
        app.storage.user[RESIDENTIAL_KEY] = e.value
        ui.navigate.reload()

    ui.select(options, value=str(ctx.active.id) if ctx.active else None, on_change=change) \
        .props('dense outlined dark options-dense color=white label-color="grey-4" '
               'popup-content-class="text-[--ink]"') \
        .classes("w-full").mark("residential-select")


def _user_menu(ctx: AuthContext) -> None:
    async def do_logout() -> None:
        async with platform_session() as s:
            await logout(s, app.storage.user.get(TOKEN_KEY))
        app.storage.user.pop(TOKEN_KEY, None)
        ui.navigate.to("/login")

    with ui.row().classes("w-full items-center gap-2 px-2 pt-3 border-t border-white/10 no-wrap"):
        initials = "".join(p[0] for p in ctx.user.name.split()[:2]).upper()
        ui.label(initials).classes("w-8 h-8 rounded-full flex items-center justify-center "
                                   "text-xs font-bold").style("background:#2C4A44;color:#E6EEEC")
        with ui.column().classes("gap-0 grow min-w-0"):
            ui.label(ctx.user.name).classes("text-sm text-white font-medium truncate")
            ui.label(ctx.user.email).classes("text-xs truncate").style("color:#9DB3AE")
        with ui.button(icon="more_vert").props("flat round dense color=white").mark("user-menu"):
            with ui.menu():
                ui.menu_item("Mi cuenta", on_click=lambda: ui.navigate.to("/mi-cuenta"))
                ui.menu_item("Cerrar sesión", on_click=do_logout).mark("logout")


def page_header(title: str, subtitle: str | None = None) -> ui.row:
    with ui.row().classes("w-full items-end justify-between gap-4 pt-2") as row:
        with ui.column().classes("gap-1"):
            ui.label(title).classes("text-[28px] leading-tight font-bold tracking-tight")
            if subtitle:
                ui.label(subtitle).classes("muted")
    return row
