"""Configuración del residencial: métodos de pago, casos y averías, y conexión con WhatsApp."""

from __future__ import annotations

from nicegui import ui

from app.auth.service import AuthContext
from app.db.models import PaymentMethod
from app.db.session import tenant_session
from app.modules.residentials.service import (
    PAYMENT_KIND_LABELS,
    ResidentialError,
    list_payment_methods,
    save_payment_method,
)
from app.ui.components import badge, dialog_actions, dialog_card, error_label, section_header
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import MUTED, PALM


@ui.page("/configuracion")
async def settings_page() -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Configuración", "/configuracion"):
        if not require(ctx, "settings.manage") or ctx.active is None:
            return
        res = ctx.active
        async with tenant_session(res.id) as s:
            methods = await list_payment_methods(s, res.id)
        page_header("Configuración", res.name)

        with ui.column().classes("panel w-full p-5 gap-3"):
            with section_header("Métodos de pago", "Aparecen al registrar un pago y en los informes de ingresos."):
                ui.button("Añadir", icon="add", on_click=lambda: method_dialog(ctx, None)).props("flat dense") \
                    .mark("new-method")
            for m in methods:
                with ui.row().classes("w-full items-start gap-3 py-2 no-wrap").style("border-top:1px solid var(--line)"):
                    with ui.column().classes("gap-0 grow min-w-0"):
                        with ui.row().classes("items-center gap-2"):
                            ui.label(m.name).classes("font-semibold").style("" if m.is_active else f"color:{MUTED}")
                            badge(PAYMENT_KIND_LABELS[m.kind], PALM if m.is_active else MUTED)
                            if not m.is_active:
                                badge("Desactivado", MUTED)
                        if m.instructions:
                            ui.label(m.instructions).classes("text-sm muted whitespace-pre-line")
                    ui.button(icon="edit", on_click=lambda m=m: method_dialog(ctx, m)).props("flat round dense")

        from app.pages.chatbot_settings import cases_section, staff_section, whatsapp_section

        await cases_section(ctx)
        await whatsapp_section(ctx)
        await staff_section(ctx)

        if ctx.can("residentials.manage"):
            with ui.row().classes("panel w-full p-5 items-center gap-3"):
                ui.label("Nombre, dirección, moneda, día de vencimiento e instrucciones de pago del residencial:") \
                    .classes("text-sm grow")
                ui.button("Editar datos del residencial", on_click=lambda: ui.navigate.to("/residenciales")) \
                    .props("flat")


def method_dialog(ctx: AuthContext, m: PaymentMethod | None) -> None:
    res = ctx.active
    state = {"name": m.name if m else "", "kind": (m.kind.value if m else "bank_transfer"),
             "instructions": m.instructions if m else "", "active": m.is_active if m else True}
    dialog, card = dialog_card("Editar método de pago" if m else "Nuevo método de pago", "520px")
    with card:
        ui.input("Nombre", placeholder="Transferencia Banco Popular").bind_value(state, "name").classes("w-full") \
            .mark("method-name")
        ui.select({k.value: v for k, v in PAYMENT_KIND_LABELS.items()}, label="Tipo").bind_value(state, "kind") \
            .classes("w-full")
        ui.textarea("Datos para pagar (opcional)", placeholder="Cuenta corriente 000-000000-0 a nombre de…") \
            .bind_value(state, "instructions").classes("w-full").props("autogrow")
        if m:
            ui.checkbox("Activo (se puede elegir al registrar pagos)").bind_value(state, "active")
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(res.id) as s:
                    await save_payment_method(s, residential_id=res.id, actor_id=ctx.user.id, name=state["name"],
                                              kind=state["kind"], instructions=state["instructions"],
                                              is_active=state["active"], method_id=m.id if m else None)
            except ResidentialError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.navigate.reload()

        dialog_actions(dialog, "Guardar", save, "method-save")
    dialog.open()
