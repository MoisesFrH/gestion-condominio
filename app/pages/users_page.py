"""Usuarios y roles del residencial."""

from __future__ import annotations

import uuid

from nicegui import ui

from app.auth.permissions import PERMISSIONS
from app.auth.service import AuthContext
from app.db.session import tenant_session
from app.lib.dates import format_date
from app.modules.users.service import (
    RoleView,
    UserAdminError,
    add_member,
    change_role,
    delete_role,
    list_members,
    list_roles,
    permission_groups,
    reset_password,
    save_role,
    set_member_active,
    suggest_password,
)
from app.ui.components import (
    badge,
    confirm,
    dialog_actions,
    dialog_card,
    error_label,
    section_header,
)
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import MANGO, MUTED, PALM


@ui.page("/usuarios")
async def users_page() -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Usuarios", "/usuarios"):
        if not require(ctx, "users.manage") or ctx.active is None:
            return
        res = ctx.active
        async with tenant_session(res.id) as s:
            members = await list_members(s, res.id)
            roles = await list_roles(s, res.id)

        with page_header("Usuarios y roles", f"Quién puede entrar al panel de {res.name} y qué puede hacer."):
            ui.button("Añadir usuario", icon="person_add", on_click=lambda: add_dialog(ctx, roles)) \
                .props("unelevated").mark("add-user")

        with ui.column().classes("panel w-full p-0 gap-0"):
            for m in members:
                with ui.row().classes("w-full items-center gap-4 px-5 py-3 no-wrap") \
                        .style("border-bottom:1px solid var(--line)"):
                    initials = "".join(p[0] for p in m.name.split()[:2]).upper()
                    ui.label(initials).classes("w-9 h-9 rounded-full flex items-center justify-center text-xs "
                                               "font-bold shrink-0").style("background:#E3ECEA;color:var(--ink)")
                    with ui.column().classes("gap-0 grow min-w-0"):
                        with ui.row().classes("items-center gap-2"):
                            ui.label(m.name).classes("font-semibold").style("" if m.active else f"color:{MUTED}")
                            if m.user_id == ctx.user.id:
                                ui.label("(tú)").classes("text-xs muted")
                        ui.label(m.email).classes("text-sm muted truncate")
                    with ui.column().classes("gap-1 items-end shrink-0"):
                        badge(m.role, PALM if m.is_platform_admin or m.role == "Administrador" else MUTED)
                        notes = []
                        if not m.active:
                            notes.append("Sin acceso")
                        elif m.must_change_password:
                            notes.append("Contraseña provisional")
                        notes.append("2FA activada" if m.totp else "Sin 2FA")
                        notes.append(f"Último acceso {format_date(m.last_login)}" if m.last_login else "Nunca ha entrado")
                        ui.label(". ".join(notes)).classes("text-xs muted") \
                            .style(f"color:{MANGO}" if not m.active or m.must_change_password else "")
                    if m.membership_id and m.user_id != ctx.user.id:
                        with ui.button(icon="more_vert").props("flat round dense").mark("user-actions"):
                            with ui.menu():
                                ui.menu_item("Cambiar rol", on_click=lambda m=m: role_dialog(ctx, m, roles))
                                if not m.is_platform_admin:
                                    ui.menu_item("Restablecer contraseña", on_click=lambda m=m: reset_dialog(ctx, m))
                                ui.menu_item("Quitar acceso" if m.active else "Devolver acceso",
                                             on_click=lambda m=m: toggle(ctx, m))
                    else:
                        ui.element("div").classes("w-8")

        ui.label("Roles").classes("text-lg font-semibold pt-4")
        ui.label("Los roles de sistema no se pueden cambiar. Crea roles personalizados para dar permisos a medida, "
                 "por ejemplo a un conserje que solo registra pagos.").classes("text-sm muted -mt-2")
        with ui.element("div").classes("w-full grid md:grid-cols-2 xl:grid-cols-3 gap-4"):
            for r in roles:
                _role_card(ctx, r)
            with ui.column().classes("panel p-5 gap-2 items-start justify-center").style("border-style:dashed"):
                ui.label("Rol personalizado").classes("font-semibold")
                ui.label("Elige exactamente qué puede ver y hacer.").classes("text-sm muted")
                ui.button("Crear rol", icon="add", on_click=lambda: role_editor(ctx, None)).props("flat") \
                    .mark("new-role")


def _role_card(ctx: AuthContext, r: RoleView) -> None:
    with ui.column().classes("panel p-5 gap-2"):
        with section_header(r.name, r.description):
            if not r.is_system:
                with ui.row().classes("gap-0 shrink-0"):
                    ui.button(icon="edit", on_click=lambda r=r: role_editor(ctx, r)).props("flat round dense size=sm")

                    async def remove(r=r) -> None:
                        async with tenant_session(ctx.active.id) as s:
                            await delete_role(s, residential_id=ctx.active.id, actor_id=ctx.user.id, role_id=r.id)
                        ui.navigate.reload()
                    ui.button(icon="delete_outline", on_click=lambda r=r, remove=remove: confirm(
                        f"Eliminar el rol «{r.name}»", "Esta acción no se puede deshacer.", "Eliminar", remove,
                        danger=True)).props("flat round dense size=sm color=negative")
        with ui.row().classes("gap-2 items-center"):
            badge("De sistema" if r.is_system else "Personalizado", MUTED)
            ui.label(f"{r.members} usuario{'s' if r.members != 1 else ''}").classes("text-xs muted")
        ui.label(", ".join(PERMISSIONS[p][1] for p in sorted(r.permissions) if p in PERMISSIONS) or "Sin permisos")\
            .classes("text-xs muted")


async def toggle(ctx: AuthContext, m) -> None:
    async def go() -> None:
        async with tenant_session(ctx.active.id) as s:
            await set_member_active(s, residential_id=ctx.active.id, actor_id=ctx.user.id,
                                    membership_id=m.membership_id, active=not m.active)
        ui.navigate.reload()
    if m.active:
        confirm(f"Quitar el acceso a {m.name}", "Se cerrarán sus sesiones abiertas. Su historial se conserva y "
                "puedes devolverle el acceso cuando quieras.", "Quitar acceso", go, danger=True)
    else:
        await go()


def add_dialog(ctx: AuthContext, roles: list[RoleView]) -> None:
    res = ctx.active
    staff = next((r for r in roles if r.key == "staff"), roles[0] if roles else None)
    state = {"name": "", "email": "", "role": staff.id.hex if staff else None, "password": suggest_password()}
    dialog, card = dialog_card("Añadir usuario", "520px")
    with card:
        ui.input("Nombre completo").bind_value(state, "name").classes("w-full").mark("new-user-name")
        ui.input("Email").bind_value(state, "email").classes("w-full").props("inputmode=email").mark("new-user-email")
        ui.select({r.id.hex: r.name for r in roles}, label="Rol").bind_value(state, "role").classes("w-full") \
            .mark("new-user-role")
        with ui.row().classes("w-full items-end gap-2 no-wrap"):
            ui.input("Contraseña provisional").bind_value(state, "password").classes("grow").mark("new-user-password")
            ui.button(icon="refresh", on_click=lambda: state.update(password=suggest_password())) \
                .props("flat round dense").tooltip("Generar otra")
        ui.label("Compártela con la persona por un canal privado. Al entrar por primera vez tendrá que cambiarla. "
                 "Si el email ya tiene cuenta (por ejemplo, en otro residencial), solo se le da acceso y conserva "
                 "su contraseña.").classes("text-xs muted")
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(res.id) as s:
                    user, created = await add_member(s, residential_id=res.id, actor_id=ctx.user.id,
                                                     name=state["name"], email=state["email"],
                                                     role_id=uuid.UUID(state["role"]), temp_password=state["password"])
            except (UserAdminError, ValueError, TypeError) as e:
                error.set_text(str(e) if isinstance(e, UserAdminError) else "Elige un rol.")
                return
            dialog.close()
            _credentials_dialog(user.name, user.email, state["password"] if created else None)

        dialog_actions(dialog, "Añadir", save, "new-user-save")
    dialog.open()


def _credentials_dialog(name: str, email: str, password: str | None) -> None:
    dialog, card = dialog_card(f"{name} ya tiene acceso", "460px")
    with card:
        if password:
            text = f"Entra en el panel con:\nEmail: {email}\nContraseña provisional: {password}"
            ui.label("Comparte estos datos. Al entrar tendrá que elegir su propia contraseña.").classes("muted -mt-2")
            ui.label(text).classes("text-sm whitespace-pre-line rounded-lg p-3 num").style("background:var(--mist)") \
                .mark("credentials")
            ui.button("Copiar", icon="content_copy", on_click=lambda: (ui.clipboard.write(text),
                                                                       ui.notify("Copiado"))).props("flat")
        else:
            ui.label("Ya tenía cuenta: entra con su email y su contraseña de siempre.").classes("muted")
        with ui.row().classes("w-full justify-end"):
            ui.button("Hecho", on_click=lambda: (dialog.close(), ui.navigate.reload())).props("unelevated") \
                .mark("credentials-done")
    dialog.open()


def role_dialog(ctx: AuthContext, m, roles: list[RoleView]) -> None:
    state = {"role": m.role_id.hex if m.role_id else None}
    dialog, card = dialog_card(f"Rol de {m.name}", "420px")
    with card:
        ui.select({r.id.hex: r.name for r in roles}, label="Rol").bind_value(state, "role").classes("w-full")
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(ctx.active.id) as s:
                    await change_role(s, residential_id=ctx.active.id, actor_id=ctx.user.id,
                                      membership_id=m.membership_id, role_id=uuid.UUID(state["role"]))
            except UserAdminError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.navigate.reload()

        dialog_actions(dialog, "Guardar", save, "role-save")
    dialog.open()


def reset_dialog(ctx: AuthContext, m) -> None:
    state = {"password": suggest_password()}
    dialog, card = dialog_card(f"Restablecer la contraseña de {m.name}", "460px")
    with card:
        ui.label("Se cerrarán sus sesiones y tendrá que cambiarla al entrar.").classes("text-sm muted -mt-2")
        ui.input("Contraseña provisional").bind_value(state, "password").classes("w-full")
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(ctx.active.id) as s:
                    await reset_password(s, residential_id=ctx.active.id, actor_id=ctx.user.id,
                                         membership_id=m.membership_id, temp_password=state["password"])
            except UserAdminError as e:
                error.set_text(str(e))
                return
            dialog.close()
            _credentials_dialog(m.name, m.email, state["password"])

        dialog_actions(dialog, "Restablecer", save, "reset-save")
    dialog.open()


def role_editor(ctx: AuthContext, r: RoleView | None) -> None:
    state = {"name": r.name if r else "", "description": r.description if r else ""}
    chosen: set[str] = set(r.permissions) if r else {"dashboard.read"}
    dialog, card = dialog_card("Editar rol" if r else "Nuevo rol", "720px")
    with card:
        with ui.row().classes("w-full gap-3 no-wrap"):
            ui.input("Nombre del rol", placeholder="Conserje").bind_value(state, "name").classes("w-56") \
                .mark("role-name")
            ui.input("Descripción (opcional)").bind_value(state, "description").classes("grow")
        with ui.element("div").classes("w-full grid sm:grid-cols-2 gap-x-6 gap-y-3 max-h-[55vh] overflow-y-auto"):
            for group, perms in permission_groups().items():
                with ui.column().classes("gap-0"):
                    ui.label(group).classes("text-sm font-semibold")
                    for key, desc in perms:
                        ui.checkbox(desc, value=key in chosen,
                                    on_change=lambda e, k=key: chosen.add(k) if e.value else chosen.discard(k)) \
                            .props("dense").mark(f"perm-{key}")
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(ctx.active.id) as s:
                    await save_role(s, residential_id=ctx.active.id, actor_id=ctx.user.id, name=state["name"],
                                    description=state["description"], permissions=set(chosen),
                                    role_id=r.id if r else None)
            except UserAdminError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.navigate.reload()

        dialog_actions(dialog, "Guardar rol", save, "role-editor-save")
    dialog.open()
