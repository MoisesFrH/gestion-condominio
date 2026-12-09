"""Piezas de interfaz reutilizables: etiquetas de estado, importes, avisos,
confirmaciones y campos de formulario."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date

from nicegui import ui

from app.lib.money import format_money
from app.ui.theme import HIBISCUS, INK, MANGO, MUTED, PALM

# Estado de pago de un apartamento: mismos colores que el mapa del panel.
PAYMENT_STATES = {
    "paid": ("Al día", PALM),
    "pending": ("Debe, sin vencer", MANGO),
    "overdue": ("Vencido", HIBISCUS),
    "none": ("Sin cuotas", MUTED),
}


def badge(text: str, color: str = MUTED, *, solid: bool = False) -> ui.label:
    """Etiqueta pequeña de estado. Por defecto, texto de color sobre fondo tenue."""
    if solid:
        style = f"background:{color};color:#fff"
    else:
        style = f"background:color-mix(in srgb, {color} 12%, white);color:{color}"
    return ui.label(text).classes("text-xs font-semibold px-2 py-0.5 rounded-md whitespace-nowrap") \
        .style(style)


def payment_badge(state: str) -> ui.label:
    label, color = PAYMENT_STATES.get(state, PAYMENT_STATES["none"])
    return badge(label, color)


def balance_label(cents: int, currency: str, *, size: str = "text-sm") -> ui.label:
    """Saldo: rojo si debe, verde si tiene saldo a favor."""
    if cents > 0:
        return ui.label(format_money(cents, currency)).classes(f"{size} num font-semibold") \
            .style(f"color:{HIBISCUS}")
    if cents < 0:
        return ui.label(f"{format_money(-cents, currency)} a favor").classes(f"{size} num font-semibold") \
            .style(f"color:{PALM}")
    return ui.label(format_money(0, currency)).classes(f"{size} num muted")


def error_label() -> ui.label:
    return ui.label().classes("text-sm").style(f"color:{HIBISCUS}").mark("form-error")


def empty_state(title: str, text: str | None = None) -> ui.column:
    with ui.column().classes("w-full items-start gap-1 py-6") as col:
        ui.label(title).classes("font-semibold")
        if text:
            ui.label(text).classes("text-sm muted max-w-[60ch]")
    return col


def section(title: str, subtitle: str | None = None) -> ui.column:
    """Panel con título. Devuelve la columna; se usa con ``with``."""
    col = ui.column().classes("panel w-full p-5 gap-3 min-w-0")
    with col:
        with ui.column().classes("gap-0"):
            ui.label(title).classes("text-base font-semibold")
            if subtitle:
                ui.label(subtitle).classes("text-sm muted")
    return col


def section_header(title: str, subtitle: str | None = None) -> ui.row:
    """Título de panel con espacio a la derecha para acciones."""
    with ui.row().classes("w-full items-start justify-between gap-3 no-wrap") as row:
        with ui.column().classes("gap-0 min-w-0"):
            ui.label(title).classes("text-base font-semibold")
            if subtitle:
                ui.label(subtitle).classes("text-sm muted")
    return row


def confirm(
    title: str, message: str, action_label: str, on_confirm: Callable[[], Awaitable[None]],
    *, danger: bool = False,
) -> None:
    with ui.dialog() as dialog, ui.card().classes("w-[440px] max-w-[95vw] p-6 gap-3"):
        ui.label(title).classes("text-lg font-bold")
        ui.label(message).classes("muted")
        error = error_label()

        async def go() -> None:
            try:
                await on_confirm()
            except Exception as e:  # errores de validación de los servicios
                error.set_text(str(e))
                return
            dialog.close()

        with ui.row().classes("w-full justify-end gap-2 pt-2"):
            ui.button("Cancelar", on_click=dialog.close).props("flat")
            ui.button(action_label, on_click=go).props(
                f"unelevated color={'negative' if danger else 'primary'}").mark("confirm-action")
    dialog.open()


def dialog_card(title: str, width: str = "560px") -> tuple[ui.dialog, ui.card]:
    dialog = ui.dialog()
    with dialog:
        card = ui.card().classes(f"w-[{width}] max-w-[95vw] p-6 gap-4")
        with card:
            ui.label(title).classes("text-xl font-bold")
    return dialog, card


def dialog_actions(dialog: ui.dialog, save_label: str, on_save, marker: str) -> None:
    with ui.row().classes("w-full justify-end gap-2"):
        ui.button("Cancelar", on_click=dialog.close).props("flat")
        ui.button(save_label, on_click=on_save).props("unelevated").mark(marker)


def date_field(label: str, value: date | None, *, marker: str | None = None) -> ui.input:
    """Campo de fecha con calendario. El valor es texto AAAA-MM-DD."""
    field = ui.date_input(label, value=value.isoformat() if value else "")
    if marker:
        field.mark(marker)
    return field


def parse_date(text: str | None) -> date | None:
    if not text:
        return None
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        raise ValueError("Fecha no válida. Usa el calendario.") from None


def back_link(text: str, target: str) -> None:
    with ui.link(target=target).classes("flex items-center gap-1 text-sm no-underline").style(f"color:{MUTED}"):
        ui.icon("arrow_back", size="16px")
        ui.label(text)


def info_row(label: str, value: str | None) -> None:
    with ui.row().classes("w-full justify-between gap-4 py-1.5 no-wrap text-sm") \
            .style("border-bottom:1px solid var(--line)"):
        ui.label(label).classes("muted shrink-0")
        ui.label(value or "—").classes("text-right").style(f"color:{INK}")
