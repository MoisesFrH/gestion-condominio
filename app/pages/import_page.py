"""Importar apartamentos y residentes desde Excel."""

from __future__ import annotations

from nicegui import ui

from app.db.session import tenant_session
from app.lib.dates import today_in
from app.modules.importer.service import ImportError_, analyze, execute, template_xlsx
from app.ui.components import back_link, empty_state, error_label
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import HIBISCUS, MANGO, PALM


@ui.page("/importar")
async def import_page() -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Importar desde Excel", "/apartamentos"):
        if not (require(ctx, "apartments.write") and ctx.can("residents.write")) or ctx.active is None:
            return
        res = ctx.active
        back_link("Apartamentos", "/apartamentos")
        page_header("Importar desde Excel", "Da de alta muchos apartamentos y residentes de una vez.")
        state: dict = {"plan": None, "name": None}

        with ui.element("div").classes("w-full grid md:grid-cols-2 gap-4"):
            with ui.column().classes("panel p-5 gap-2"):
                ui.label("1. Descarga la plantilla").classes("font-semibold")
                ui.label("Tiene una hoja para apartamentos y otra para residentes, con ejemplos e instrucciones.") \
                    .classes("text-sm muted")
                ui.button("Descargar plantilla", icon="download",
                          on_click=lambda: ui.download.content(template_xlsx(), "plantilla_importacion.xlsx")) \
                    .props("flat").mark("download-template")
            with ui.column().classes("panel p-5 gap-2"):
                ui.label("2. Sube el archivo relleno").classes("font-semibold")
                ui.label("Antes de guardar verás qué se va a crear y si hay errores.").classes("text-sm muted")

                async def on_upload(e) -> None:
                    content = await e.file.read()
                    state["name"] = e.file.name
                    error.set_text("")
                    try:
                        async with tenant_session(res.id) as s:
                            state["plan"] = await analyze(s, res.id, content, today_in(res.timezone))
                    except ImportError_ as exc:
                        state["plan"] = None
                        error.set_text(str(exc))
                    upload.reset()
                    await result.refresh()

                upload = ui.upload(on_upload=on_upload, auto_upload=True, max_files=1,
                                   max_file_size=10 * 1024 * 1024, label="Archivo .xlsx") \
                    .props("accept='.xlsx' flat bordered color=grey-2 text-color=grey-9").classes("w-full") \
                    .mark("import-upload")
                error = error_label()

        @ui.refreshable
        async def result() -> None:
            plan = state["plan"]
            if plan is None:
                return
            with ui.column().classes("panel w-full p-5 gap-3"):
                ui.label(f"Resultado de revisar «{state['name']}»").classes("text-base font-semibold")
                with ui.element("div").classes("w-full grid grid-cols-2 md:grid-cols-5 gap-4"):
                    for label, value in [("Edificios nuevos", len(plan.buildings_new)),
                                         ("Apartamentos nuevos", plan.apartments_new),
                                         ("Apartamentos a actualizar", plan.apartments_updated),
                                         ("Residentes nuevos", plan.residents_new),
                                         ("Vínculos nuevos", plan.links_new)]:
                        with ui.column().classes("gap-0"):
                            ui.label(label).classes("text-xs muted")
                            ui.label(str(value)).classes("text-2xl font-bold num")
                if plan.fee_changes:
                    with ui.expansion(f"Cuotas mensuales que se fijarán ({len(plan.fee_changes)})").classes("w-full") \
                            .props("dense"):
                        for line in plan.fee_changes:
                            ui.label(line).classes("text-sm num")
                if plan.errors:
                    ui.label(f"{len(plan.errors)} error{'es' if len(plan.errors) != 1 else ''}: corrígelos en el Excel "
                             "y vuelve a subirlo. No se importará nada mientras haya errores.") \
                        .classes("font-semibold").style(f"color:{HIBISCUS}").mark("import-errors")
                    _issues(plan.errors)
                if plan.warnings:
                    ui.label("Avisos (no impiden importar)").classes("font-semibold").style(f"color:{MANGO}")
                    _issues(plan.warnings)
                if plan.ok:
                    async def go() -> None:
                        try:
                            async with tenant_session(res.id) as s:
                                r = await execute(s, res.id, ctx.user.id, plan, today_in(res.timezone))
                        except Exception as exc:  # cualquier fallo deshace toda la importación
                            ui.notify(f"No se importó nada: {exc}", type="negative", multi_line=True)
                            return
                        state["plan"] = None
                        await result.refresh()
                        with result_box:
                            with ui.column().classes("panel w-full p-5 gap-2").style(f"border-color:{PALM}"):
                                ui.label("Importación completada").classes("font-semibold").style(f"color:{PALM}") \
                                    .mark("import-done")
                                ui.label(f"{r.buildings} edificios, {r.apartments_new} apartamentos nuevos, "
                                         f"{r.apartments_updated} actualizados, {r.fees} cuotas fijadas, "
                                         f"{r.residents_new} residentes nuevos y {r.links} vínculos.").classes("text-sm")
                                with ui.row().classes("gap-2"):
                                    ui.button("Ver apartamentos", on_click=lambda: ui.navigate.to("/apartamentos")) \
                                        .props("flat")
                                    ui.button("Ver residentes", on_click=lambda: ui.navigate.to("/residentes")) \
                                        .props("flat")

                    ui.button("Importar", icon="upload", on_click=go).props("unelevated").mark("import-go")
                elif not plan.errors:
                    empty_state("El archivo no tiene datos que importar.")

        await result()
        result_box = ui.column().classes("w-full")


def _issues(items) -> None:
    rows = [{"i": n, "sheet": x.sheet, "row": x.row or "—", "msg": x.message} for n, x in enumerate(items)]
    ui.table(rows=rows, columns=[
        {"name": "sheet", "label": "Hoja", "field": "sheet", "align": "left"},
        {"name": "row", "label": "Fila", "field": "row", "align": "left"},
        {"name": "msg", "label": "Detalle", "field": "msg", "align": "left"},
    ], row_key="i", pagination=15).classes("w-full").props("flat dense")
