"""Alta y configuración de residenciales."""

from __future__ import annotations

import uuid

from nicegui import ui

from app.auth.service import AuthContext
from app.db.models import Residential
from app.db.session import platform_session
from app.modules.residentials.service import (
    CURRENCIES,
    TIMEZONES,
    ResidentialData,
    ResidentialError,
    create_residential,
    update_residential,
)
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell


@ui.page("/residenciales")
async def residentials_page() -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Residenciales", "/residenciales"):
        if not require(ctx, "residentials.manage"):
            return
        with page_header("Residenciales", "Los residenciales que administras desde esta cuenta."):
            ui.button("Nuevo residencial", icon="add",
                      on_click=lambda: _open_form(ctx, None)).props("unelevated") \
                .mark("new-residential")
        rows = [
            {"id": str(r.id), "name": r.name + (" (demo)" if r.is_demo and "DEMO" not in r.name else ""),
             "city": r.city or "—", "currency": r.currency, "due": f"Día {r.default_due_day}"}
            for r in ctx.residentials
        ]
        if not rows:
            ui.label("Aún no hay residenciales. Crea el primero.").classes("muted")
            return
        table = ui.table(
            rows=rows,
            columns=[
                {"name": "name", "label": "Nombre", "field": "name", "align": "left", "sortable": True},
                {"name": "city", "label": "Ciudad", "field": "city", "align": "left"},
                {"name": "currency", "label": "Moneda", "field": "currency", "align": "left"},
                {"name": "due", "label": "Vencimiento", "field": "due", "align": "left"},
                {"name": "actions", "label": "", "field": "id", "align": "right"},
            ],
            row_key="id",
        ).classes("panel-flat w-full").props("flat")
        table.add_slot("body-cell-actions", """
            <q-td :props="props" class="text-right">
              <q-btn flat dense no-caps color="primary" label="Editar"
                     @click="$parent.$emit('edit', props.row.id)" />
            </q-td>""")
        by_id = {str(r.id): r for r in ctx.residentials}
        table.on("edit", lambda e: _open_form(ctx, by_id.get(e.args)))


def _open_form(ctx: AuthContext, r: Residential | None) -> None:
    data = ResidentialData(
        name=r.name if r else "",
        legal_name=r.legal_name if r else None,
        tax_id=r.tax_id if r else None,
        address=r.address if r else None,
        city=r.city if r else None,
        currency=r.currency if r else "DOP",
        timezone=r.timezone if r else "America/Santo_Domingo",
        default_due_day=r.default_due_day if r else 10,
        payment_instructions=r.payment_instructions if r else None,
        contact_info=r.contact_info if r else None,
    )
    with ui.dialog() as dialog, ui.card().classes("w-[640px] max-w-[95vw] p-6 gap-4"):
        ui.label("Editar residencial" if r else "Nuevo residencial").classes("text-xl font-bold")
        with ui.element("div").classes("w-full grid sm:grid-cols-2 gap-x-4 gap-y-2"):
            ui.input("Nombre").bind_value(data, "name").classes("sm:col-span-2").mark("res-name")
            ui.input("Razón social").bind_value(data, "legal_name")
            ui.input("RNC / identificación fiscal").bind_value(data, "tax_id")
            ui.input("Dirección").bind_value(data, "address").classes("sm:col-span-2")
            ui.input("Ciudad").bind_value(data, "city")
            ui.number("Día de vencimiento de la cuota", min=1, max=28, precision=0) \
                .bind_value(data, "default_due_day", forward=lambda v: int(v or 10))
            ui.select(CURRENCIES, label="Moneda").bind_value(data, "currency")
            ui.select(TIMEZONES, label="Zona horaria").bind_value(data, "timezone")
            ui.textarea("Cómo pagar (lo usará el chatbot)").bind_value(data, "payment_instructions") \
                .classes("sm:col-span-2").props("autogrow")
            ui.textarea("Contacto de administración").bind_value(data, "contact_info") \
                .classes("sm:col-span-2").props("autogrow")
        error = ui.label().classes("text-sm").style("color:var(--hibiscus)")

        async def save() -> None:
            try:
                async with platform_session() as s:
                    if r is None:
                        await create_residential(s, actor=ctx.user, name=data.name, data=data)
                    else:
                        await update_residential(s, actor=ctx.user, residential_id=uuid.UUID(str(r.id)),
                                                 data=data)
            except ResidentialError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.notify("Residencial guardado", type="positive")
            ui.navigate.reload()

        with ui.row().classes("w-full justify-end gap-2"):
            ui.button("Cancelar", on_click=dialog.close).props("flat")
            ui.button("Guardar", on_click=save).props("unelevated").mark("res-save")
    dialog.open()
