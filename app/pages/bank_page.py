"""Conciliación bancaria: subir el estado de cuenta, revisar qué depósito es de quién y registrar los pagos."""

from __future__ import annotations

import uuid

from nicegui import ui

from app.db.session import tenant_session
from app.lib.dates import format_date, today_in
from app.lib.money import format_money
from app.modules.bank import service as bank
from app.modules.bank.service import StatementError
from app.ui.components import back_link, badge, empty_state, error_label
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import HIBISCUS, MANGO, MUTED, PALM

CONFIDENCE = {
    "high": ("Seguro", PALM),
    "medium": ("Probable", "#2A78D6"),
    "low": ("Revisar", MANGO),
    "none": ("Sin identificar", HIBISCUS),
    "done": ("Ya registrado", MUTED),
}


@ui.page("/cuotas/conciliacion")
async def reconciliation_page() -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Conciliación bancaria", "/cuotas"):
        if not require(ctx, "payments.create") or ctx.active is None:
            return
        res = ctx.active
        back_link("Cuotas y pagos", "/cuotas")
        with page_header("Conciliación bancaria",
                         "Sube el estado de cuenta del banco: el sistema reconoce los depósitos de los residentes "
                         "y los registra como pagos."):
            if "(DEMO)" in res.name:
                async def sample() -> None:
                    try:
                        async with tenant_session(res.id) as s:
                            data = await bank.demo_statement_pdf(s, res, today_in(res.timezone))
                    except StatementError as e:
                        ui.notify(str(e), type="warning")
                        return
                    ui.download.content(data, "estado_de_cuenta_prueba.pdf")

                ui.button("Estado de cuenta de prueba", icon="download", on_click=sample) \
                    .props("flat").mark("bank-sample")

        state: dict = {"rec": None, "name": "", "pick": {}, "apt": {}, "result": None}

        with ui.column().classes("panel w-full p-5 gap-2"):
            ui.label("Estado de cuenta en PDF (el que descargas de la banca en línea) o CSV.").classes("text-sm muted")

            async def on_upload(e) -> None:
                data = await e.file.read()
                state["name"] = e.file.name
                state["result"] = None
                error.set_text("")
                try:
                    movements = bank.parse_statement(data, e.file.name)
                    async with tenant_session(res.id) as s:
                        rec = await bank.match_deposits(s, res.id, movements, today_in(res.timezone))
                except StatementError as exc:
                    state["rec"] = None
                    error.set_text(str(exc))
                    upload.reset()
                    await area.refresh()
                    return
                state["rec"] = rec
                state["pick"] = {i: m.confidence in ("high", "medium") for i, m in enumerate(rec.matches)}
                state["apt"] = {i: (m.apartment_id.hex if m.apartment_id else None) for i, m in enumerate(rec.matches)}
                upload.reset()
                await area.refresh()

            upload = ui.upload(on_upload=on_upload, auto_upload=True, max_files=1, max_file_size=10 * 1024 * 1024,
                               label="Estado de cuenta (.pdf o .csv)") \
                .props("accept='.pdf,.csv' flat bordered color=grey-2 text-color=grey-9").classes("w-full sim-upload") \
                .mark("bank-upload")
            error = error_label()

        @ui.refreshable
        async def area() -> None:
            rec: bank.Reconciliation | None = state["rec"]
            if state["result"]:
                r = state["result"]
                with ui.column().classes("panel w-full p-5 gap-2").mark("bank-result"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("check_circle", size="28px").style(f"color:{PALM}")
                        ui.label(f"{r.created} pago{'s' if r.created != 1 else ''} registrado"
                                 f"{'s' if r.created != 1 else ''} por {format_money(r.total_cents, res.currency)}") \
                            .classes("text-lg font-semibold")
                    ui.label(f"{len(r.apartments)} apartamento{'s' if len(r.apartments) != 1 else ''} actualizado"
                             f"{'s' if len(r.apartments) != 1 else ''}. Cada pago se aplicó a sus cuotas más "
                             "antiguas.").classes("text-sm muted")
                    with ui.row().classes("gap-2"):
                        ui.button("Ver el panel", icon="space_dashboard", on_click=lambda: ui.navigate.to("/")) \
                            .props("unelevated")
                        ui.button("Ver pagos", on_click=lambda: ui.navigate.to("/cuotas")).props("flat")
                return
            if rec is None:
                return
            if not rec.matches:
                empty_state("El estado de cuenta no tiene depósitos.",
                            f"Encontré {rec.debits} cargo{'s' if rec.debits != 1 else ''} y ningún depósito.")
                return
            apts = sorted(rec.apartments.values(), key=lambda c: c.number)
            options = {c.id.hex: f"{c.number} · {c.holder or 'sin residente'}" for c in apts}

            counts: dict[str, int] = {}
            for m in rec.matches:
                counts[m.confidence] = counts.get(m.confidence, 0) + 1
            with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                ui.label(f"{state['name']}: {len(rec.matches)} depósitos"
                         + (f" del {format_date(rec.period[0])} al {format_date(rec.period[1])}" if rec.period else "")
                         + (f" · {rec.debits} cargos ignorados" if rec.debits else "")).classes("font-semibold")
                for key in ("high", "medium", "low", "none", "done"):
                    if counts.get(key):
                        label, color = CONFIDENCE[key]
                        badge(f"{counts[key]} {label.lower()}", color)

            with ui.column().classes("panel w-full p-0 gap-0 overflow-x-auto"):
                for i, m in enumerate(rec.matches):
                    mv = m.movement
                    with ui.row().classes("w-full items-center gap-4 px-4 py-3 no-wrap min-w-[880px]") \
                            .style("border-bottom:1px solid var(--line)").mark("bank-row"):
                        ui.checkbox(value=state["pick"][i],
                                    on_change=lambda e, i=i: state["pick"].__setitem__(i, e.value)) \
                            .props("dense").set_enabled(m.confidence != "done")
                        with ui.column().classes("gap-0 w-[92px] shrink-0"):
                            ui.label(format_date(mv.day)).classes("text-sm num")
                        with ui.column().classes("gap-0 min-w-0 overflow-hidden").style("flex: 1 1 0"):
                            ui.label(mv.description).classes("text-sm font-medium truncate w-full") \
                                .tooltip(mv.description)
                            ui.label(m.reason).classes("text-xs muted truncate w-full")
                        ui.label(format_money(mv.amount_cents, res.currency)) \
                            .classes("text-sm font-semibold num w-[130px] text-right shrink-0")
                        with ui.column().classes("gap-0 w-[280px] shrink-0"):
                            ui.select(options, value=state["apt"][i], with_input=True, clearable=True,
                                      label="Apartamento",
                                      on_change=lambda e, i=i: _choose(state, i, e.value)) \
                                .props("dense outlined").classes("w-full").set_enabled(m.confidence != "done")
                            cand = rec.apartments.get(m.apartment_id) if m.apartment_id else None
                            if cand is not None:
                                owes = cand.balance_cents
                                ui.label(f"Debe {format_money(owes, res.currency)}" if owes > 0 else "Está al día") \
                                    .classes("text-xs muted num")
                        label, color = CONFIDENCE[m.confidence]
                        with ui.element("div").classes("w-[120px] shrink-0 flex justify-end"):
                            badge(label, color)

            go_error = error_label()

            async def apply() -> None:
                items = []
                for i, m in enumerate(rec.matches):
                    if not state["pick"].get(i) or m.confidence == "done":
                        continue
                    apt = state["apt"].get(i)
                    if not apt:
                        go_error.set_text(f"Elige el apartamento del depósito del {format_date(m.movement.day)} "
                                          f"({format_money(m.movement.amount_cents, res.currency)}) o desmárcalo.")
                        return
                    apt_id = uuid.UUID(apt)
                    rid = m.resident_id if m.apartment_id == apt_id else None
                    items.append((m.movement, apt_id, rid))
                if not items:
                    go_error.set_text("Marca al menos un depósito.")
                    return
                try:
                    async with tenant_session(res.id) as s:
                        result = await bank.apply_deposits(s, residential_id=res.id, actor_id=ctx.user.id,
                                                           items=items, filename=state["name"],
                                                           today=today_in(res.timezone))
                except Exception as e:  # noqa: BLE001 — se muestra al usuario
                    go_error.set_text(str(e))
                    return
                state["result"], state["rec"] = result, None
                ui.notify("Pagos registrados.", type="positive")
                await area.refresh()

            with ui.row().classes("w-full justify-end items-center gap-3"):
                ui.label("Los marcados se registran como pago por transferencia, con la fecha del banco.") \
                    .classes("text-xs muted")
                ui.button("Registrar pagos marcados", icon="task_alt", on_click=apply) \
                    .props("unelevated").mark("bank-apply")

        await area()


def _choose(state: dict, i: int, value) -> None:
    state["apt"][i] = value
    if value:
        state["pick"][i] = True
