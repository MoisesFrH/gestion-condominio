"""Informes: elegir informe, ajustar parámetros, ver el resultado y descargarlo en Excel o PDF."""

from __future__ import annotations

import uuid
from datetime import date

from nicegui import ui
from sqlalchemy import select

from app.db.models import Apartment
from app.db.session import tenant_session
from app.lib.dates import add_months, first_of_month, month_label, today_in
from app.lib.money import to_cents
from app.modules.property.service import list_buildings
from app.modules.reports import service as R
from app.modules.reports.charts import echart_options
from app.modules.reports.export import fmt, kind_of, to_pdf, to_xlsx
from app.modules.residents.service import resident_options
from app.ui.components import date_field, empty_state, error_label, parse_date
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import MUTED


@ui.page("/informes")
async def reports_page(tipo: str = "ingresos") -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Informes", "/informes"):
        if not require(ctx, "reports.read") or ctx.active is None:
            return
        res = ctx.active
        today = today_in(res.timezone)
        kind = tipo if tipo in R.REPORTS else "ingresos"
        async with tenant_session(res.id) as s:
            apartments = {a.id.hex: a.number for a in (await s.scalars(select(Apartment).where(
                Apartment.residential_id == res.id).order_by(Apartment.number))).all()}
            residents = await resident_options(s, res.id)
            buildings = {b.id.hex: b.name for b in await list_buildings(s, res.id)}

        page_header("Informes", "Consulta los datos y descárgalos en Excel o PDF.")
        with ui.element("div").classes("w-full grid lg:grid-cols-[240px_1fr] gap-6 items-start"):
            with ui.column().classes("gap-1"):
                for key, (title, desc) in R.REPORTS.items():
                    active = key == kind
                    with ui.link(target=f"/informes?tipo={key}").classes(
                            "w-full no-underline rounded-lg px-3 py-2 " + ("bg-white" if active else "")) \
                            .style("border:1px solid var(--line)" if active else "border:1px solid transparent"):
                        ui.label(title).classes("text-sm font-semibold").style("color:var(--ink)")
                        ui.label(desc).classes("text-xs").style(f"color:{MUTED}")

            with ui.column().classes("gap-4 min-w-0"):
                months = {add_months(first_of_month(today), -i).isoformat():
                          month_label(add_months(first_of_month(today), -i)).capitalize() for i in range(0, 25)}
                p = {
                    "from": date(today.year, 1, 1).isoformat(), "to": today.isoformat(),
                    "apartment": None, "resident": None, "building": None, "min": "",
                    "year": today.year, "a": add_months(first_of_month(today), -1).isoformat(),
                    "b": first_of_month(today).isoformat(),
                }
                current: dict = {"report": None}

                with ui.row().classes("panel w-full p-4 gap-3 items-end flex-wrap"):
                    if kind == "ingresos":
                        d_from = date_field("Desde", date.fromisoformat(p["from"]))
                        d_to = date_field("Hasta", today)
                        for el in (d_from, d_to):
                            el.classes("w-44")
                    elif kind == "estado_cuenta":
                        ui.select(apartments, label="Apartamento", with_input=True).bind_value(p, "apartment") \
                            .classes("w-56").mark("rep-apartment")
                    elif kind == "pagos_residente":
                        ui.select(residents, label="Residente", with_input=True).bind_value(p, "resident") \
                            .classes("w-80")
                    elif kind == "morosidad":
                        if len(buildings) > 1:
                            ui.select(buildings, label="Edificio", clearable=True).bind_value(p, "building") \
                                .classes("w-44")
                        ui.input(f"Deuda mínima ({res.currency})").bind_value(p, "min").classes("w-44")
                    elif kind == "anual":
                        ui.select({y: str(y) for y in range(today.year, today.year - 6, -1)}, label="Año") \
                            .bind_value(p, "year").classes("w-32")
                    elif kind == "comparativa":
                        ui.select(months, label="Mes A").bind_value(p, "a").classes("w-48")
                        ui.select(months, label="Mes B").bind_value(p, "b").classes("w-48")
                    else:
                        ui.label("Situación a la fecha de hoy.").classes("text-sm muted")
                    ui.button("Ver informe", icon="refresh", on_click=lambda: result.refresh()).props("unelevated") \
                        .mark("rep-run")
                    ui.space()
                    xlsx_btn = ui.button("Excel", icon="table_view", on_click=lambda: download("xlsx")) \
                        .props("flat").mark("rep-xlsx")
                    pdf_btn = ui.button("PDF", icon="picture_as_pdf", on_click=lambda: download("pdf")) \
                        .props("flat").mark("rep-pdf")
                error = error_label()

                async def build() -> R.Report:
                    async with tenant_session(res.id) as s:
                        if kind == "ingresos":
                            return await R.income_report(s, res, parse_date(d_from.value) or today,
                                                         parse_date(d_to.value) or today)
                        if kind == "pendientes":
                            return await R.pending_report(s, res, today)
                        if kind == "morosidad":
                            return await R.delinquency_report(s, res, today, p["building"],
                                                              to_cents(p["min"]) if p["min"] else 0)
                        if kind == "estado_cuenta":
                            if not p["apartment"]:
                                raise R.ReportError("Elige un apartamento.")
                            return await R.statement_report(s, res, uuid.UUID(p["apartment"]), today)
                        if kind == "pagos_residente":
                            if not p["resident"]:
                                raise R.ReportError("Elige un residente.")
                            return await R.resident_payments_report(s, res, uuid.UUID(p["resident"]), today)
                        if kind == "anual":
                            return await R.annual_report(s, res, int(p["year"]))
                        if kind == "comparativa":
                            return await R.compare_report(s, res, date.fromisoformat(p["a"]),
                                                          date.fromisoformat(p["b"]), today)
                        return await R.occupancy_report(s, res, today)

                @ui.refreshable
                async def result() -> None:
                    error.set_text("")
                    current["report"] = None
                    try:
                        rep = await build()
                    except (R.ReportError, ValueError) as e:
                        empty_state(str(e) if "Importe" not in str(e) else "Revisa la deuda mínima.")
                        xlsx_btn.disable()
                        pdf_btn.disable()
                        return
                    current["report"] = rep
                    xlsx_btn.enable()
                    pdf_btn.enable()
                    with ui.column().classes("panel w-full p-5 gap-3"):
                        ui.label(rep.title).classes("text-lg font-semibold").mark("rep-title")
                        ui.label(rep.subtitle).classes("text-sm muted -mt-2")
                        if rep.summary:
                            with ui.row().classes("gap-x-8 gap-y-2 flex-wrap"):
                                for label, value in rep.summary:
                                    with ui.column().classes("gap-0"):
                                        ui.label(label).classes("text-xs muted")
                                        ui.label(value).classes("font-semibold num")
                        if rep.charts:
                            with ui.element("div").classes("grid gap-4 w-full grid-cols-1 "
                                                         + ("xl:grid-cols-2" if len(rep.charts) > 1 else "")) \
                                    .mark("rep-charts"):
                                for ch in rep.charts:
                                    with ui.column().classes("gap-1 w-full rounded-lg p-3") \
                                            .style("border:1px solid var(--line)"):
                                        unit = f" ({rep.currency})" if ch.unit == "money" else ""
                                        ui.label(ch.title + unit).classes("text-sm font-semibold")
                                        height = max(220, 34 * len(ch.categories) + 40) if ch.kind == "hbar" else 280
                                        ui.echart(echart_options(ch, rep.currency)).classes("w-full") \
                                            .style(f"height:{height}px")
                                        if ch.note:
                                            ui.label(ch.note).classes("text-xs muted")
                        if not rep.rows:
                            empty_state("Sin datos para este informe.")
                        else:
                            rows = [{"_i": n, **{c.key: fmt(r.get(c.key), kind_of(c, r), rep.currency)
                                                 for c in rep.columns}} for n, r in enumerate(rep.rows)]
                            if rep.totals:
                                rows.append({"_i": -1, **{c.key: fmt(rep.totals.get(c.key),
                                                                     c.kind if c.kind != "auto" else "text", rep.currency)
                                                          for c in rep.columns}})
                            t = ui.table(rows=rows, columns=[
                                {"name": c.key, "label": c.label, "field": c.key,
                                 "align": "right" if c.kind in ("money", "int", "pct", "auto") else "left"}
                                for c in rep.columns], row_key="_i", pagination={"rowsPerPage": 50}) \
                                .classes("w-full").props("flat dense")
                            t.add_slot("body", """
                                <q-tr :props="props" :class="props.row._i === -1 ? 'font-bold' : ''"
                                      :style="props.row._i === -1 ? 'border-top:2px solid var(--ink)' : ''">
                                  <q-td v-for="col in props.cols" :key="col.name" :props="props" class="num">
                                    {{ col.value }}</q-td></q-tr>""")
                        for note in rep.notes:
                            ui.label(note).classes("text-xs muted")

                async def download(fmt_: str) -> None:
                    rep: R.Report | None = current["report"]
                    if rep is None:
                        return
                    if fmt_ == "xlsx":
                        ui.download.content(to_xlsx(rep, res.name), f"{rep.file_stem}.xlsx")
                    else:
                        ui.download.content(to_pdf(rep, res.name), f"{rep.file_stem}.pdf")

                # Si falta elegir apartamento o residente, el propio informe lo indica.
                await result()
