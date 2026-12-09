"""Informe mensual a los residentes: vista previa, PDF y envío por WhatsApp."""

from __future__ import annotations

from datetime import date

from nicegui import ui

from app.auth.service import AuthContext
from app.db.session import tenant_session
from app.lib.dates import format_date, today_in
from app.lib.money import format_money
from app.modules.communications.service import Audience, preview_audience
from app.modules.monthly_report import service as mr
from app.modules.monthly_report.service import ReportError
from app.pages.expenses_page import month_label, recent_months
from app.ui.components import back_link, dialog_actions, dialog_card, error_label
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import LINE, MANGO, PALM


@ui.page("/informe-mensual")
async def monthly_report_page(mes: str | None = None) -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Informe mensual", "/gastos"):
        if not require(ctx, "reports.read") or ctx.active is None:
            return
        res = ctx.active
        today = today_in(res.timezone)
        months = recent_months(today, 13)[1:]  # meses ya cerrados
        try:
            chosen = date.fromisoformat(mes).replace(day=1) if mes else mr.previous_month(today)
        except ValueError:
            chosen = mr.previous_month(today)
        state = {"period": chosen.isoformat()}
        back_link("Gastos", "/gastos")
        with page_header("Informe mensual a los residentes",
                         f"Qué se cobró, qué se gastó y en qué, y cómo van las obras. Se prepara el día "
                         f"{mr.report_day(res)} de cada mes con los datos del mes anterior."):
            if ctx.can("settings.manage"):
                ui.button(icon="tune", on_click=lambda: _day_dialog(ctx, body)).props("flat round") \
                    .tooltip("Día del informe")

        ui.select({m.isoformat(): month_label(m).capitalize() for m in months}, value=state["period"],
                  label="Mes del informe", on_change=lambda e: (state.update(period=e.value), body.refresh())) \
            .props("dense outlined").classes("w-56").mark("mr-month")

        @ui.refreshable
        async def body() -> None:
            period = date.fromisoformat(state["period"])
            async with tenant_session(res.id) as s:
                d = await mr.build(s, res, period)
                rep, camp = await mr.report_status(s, res.id, period)
            money = lambda c: format_money(c, res.currency)  # noqa: E731

            if camp is not None:
                with ui.row().classes("w-full items-center gap-3 rounded-xl px-4 py-3 text-sm no-wrap") \
                        .style(f"background:#E3F3EE;border:1px solid {PALM}").mark("mr-sent"):
                    ui.icon("check_circle", size="20px").style(f"color:{PALM}")
                    ui.label(f"Envío preparado el {format_date(rep.created_at)}: {camp.sent_count} de "
                             f"{camp.total_recipients} enviados.").classes("grow")
                    ui.link("Ver envío", f"/whatsapp/envios/{camp.id}").classes("font-semibold")

            with ui.element("div").classes("w-full grid gap-5 items-start lg:grid-cols-[1fr_380px]"):
                with ui.column().classes("panel w-full p-6 gap-4 min-w-0").mark("mr-preview"):
                    ui.label(f"Informe de {month_label(period)}").classes("text-xl font-bold")
                    tiles = [("Cobrado en el mes", money(d.collected_cents)),
                             ("Gastado en el mes", money(d.expenses.total_cents)),
                             ("Cuotas del mes pagadas", f"{d.collection_rate} %" if d.collection_rate is not None
                              else "—"),
                             ("Caja chica al cierre", money(d.petty_cash_cents))]
                    with ui.element("div").classes("w-full grid grid-cols-2 md:grid-cols-4 gap-4"):
                        for label, value in tiles:
                            with ui.column().classes("gap-0"):
                                ui.label(label).classes("text-xs muted")
                                ui.label(value).classes("text-lg font-bold num")
                    ui.label("En qué se gastó").classes("font-semibold pt-2")
                    if not d.expenses.by_category:
                        ui.label("No se registraron gastos este mes. Regístralos en «Gastos» antes de enviar el "
                                 "informe.").classes("text-sm").style(f"color:{MANGO}")
                    top = d.expenses.by_category[0][1] if d.expenses.by_category else 1
                    for cat, total in d.expenses.by_category:
                        pct = round(100 * total / d.expenses.total_cents) if d.expenses.total_cents else 0
                        with ui.row().classes("w-full items-center gap-3 no-wrap text-sm"):
                            ui.label(cat).classes("w-48 shrink-0 truncate")
                            with ui.element("div").classes("grow h-2.5 rounded-full overflow-hidden") \
                                    .style("background:color-mix(in srgb, #0E6B5C 12%, white)"):
                                ui.element("div").classes("h-full rounded-full") \
                                    .style(f"width:{max(2, round(100 * total / top))}%;background:{PALM}")
                            ui.label(f"{money(total)} · {pct} %").classes("w-44 shrink-0 text-right num")
                    if d.projects:
                        ui.label("Obras y proyectos").classes("font-semibold pt-2")
                        for p in d.projects:
                            with ui.row().classes("w-full justify-between text-sm gap-2") \
                                    .style(f"border-top:1px solid {LINE}"):
                                ui.label(p.name)
                                ui.label("Terminado" if p.status == "done" else
                                         f"{mr.STATUS.get(p.status, p.status).capitalize()}, {p.progress} %") \
                                    .classes("muted")
                    ui.label(f"Averías: {d.cases_opened} reportadas y {d.cases_resolved} resueltas en el mes.") \
                        .classes("text-sm pt-2")
                    ui.label("Solo lleva totales del residencial: nunca dice quién debe.").classes("text-xs muted")

                with ui.column().classes("panel w-full p-5 gap-3"):
                    ui.label("Mensaje de WhatsApp").classes("text-base font-semibold")
                    text = ui.textarea(value=mr.whatsapp_text(d)).classes("w-full") \
                        .props("outlined autogrow").mark("mr-text")
                    ui.label("{nombre} se cambia por el nombre de cada residente.").classes("text-xs muted")

                    def pdf() -> None:
                        ui.download.content(mr.to_pdf(d), f"informe_{period:%Y_%m}.pdf")

                    ui.button("Descargar PDF", icon="picture_as_pdf", on_click=pdf).props("flat") \
                        .mark("mr-pdf")
                    if ctx.can("campaigns.manage"):
                        async def send() -> None:
                            await _send_dialog(ctx, period, text.value, body)
                        ui.button("Enviar a los residentes" if camp is None else "Preparar otro envío",
                                  icon="send", on_click=send).props("unelevated").mark("mr-send")

        await body()


async def _send_dialog(ctx: AuthContext, period: date, body_text: str, refresh) -> None:
    res = ctx.active
    today = today_in(res.timezone)
    async with tenant_session(res.id) as s:
        try:
            pv = await preview_audience(s, res.id, Audience("all"), body_text, "general", today)
        except Exception as e:  # noqa: BLE001 — se muestra al usuario
            ui.notify(str(e), type="warning")
            return
    with ui.context.client.content:
        dialog, card = dialog_card("Enviar el informe", "520px")
    with card:
        n = len(pv.recipients)
        ui.label(f"{n} residente{'s' if n != 1 else ''} lo recibirá{'n' if n != 1 else ''}") \
            .classes("font-semibold").mark("mr-count")
        if pv.excluded:
            ui.label(f"{len(pv.excluded)} no lo recibirán: no autorizan avisos generales, no tienen WhatsApp o "
                     "no reciben avisos.").classes("text-xs muted")
        ui.label("Se prepara un envío desde tu WhatsApp Web, igual que los recordatorios: abres cada chat con el "
                 "mensaje escrito y pulsas enviar.").classes("text-sm muted")
        error = error_label()

        async def go() -> None:
            try:
                async with tenant_session(res.id) as s:
                    camp = await mr.prepare_send(s, residential=res, actor_id=ctx.user.id, period=period,
                                                 body=body_text, audience=Audience("all"), today=today)
                    cid = camp.id
            except ReportError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.navigate.to(f"/whatsapp/envios/{cid}")

        dialog_actions(dialog, "Preparar envío", go, marker="mr-go")
    dialog.open()


async def _day_dialog(ctx: AuthContext, refresh) -> None:
    res = ctx.active
    with ui.context.client.content:
        dialog, card = dialog_card("Día del informe", "420px")
    with card:
        ui.label("Ese día el panel recuerda que el informe del mes anterior está listo para enviar.") \
            .classes("text-sm muted")
        day = ui.number("Día del mes", value=mr.report_day(res), min=1, max=28, step=1, format="%.0f") \
            .classes("w-full").mark("mr-day")
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(res.id) as s:
                    await mr.save_report_day(s, residential=res, actor_id=ctx.user.id, day=int(day.value or 0))
            except ReportError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.notify("Guardado.", type="positive")

        dialog_actions(dialog, "Guardar", save, marker="mr-day-save")
    dialog.open()


async def due_strip(ctx: AuthContext) -> None:
    """Aviso en el panel: ya pasó el día del informe y aún no se preparó el envío."""
    res = ctx.active
    if not ctx.can("reports.read"):
        return
    async with tenant_session(res.id) as s:
        period = await mr.is_due(s, res, today_in(res.timezone))
    if period is None:
        return
    with ui.link(target=f"/informe-mensual?mes={period.isoformat()}").classes("w-full no-underline text-[inherit]") \
            .mark("mr-due"):
        with ui.row().classes("panel w-full px-6 py-4 items-center gap-4 hover:bg-[#F8FAF9]"):
            ui.icon("summarize", size="28px").style(f"color:{MANGO}")
            with ui.column().classes("gap-0 grow"):
                ui.label(f"El informe de {month_label(period)} está listo para enviar").classes("font-semibold")
                ui.label("Revísalo y envíalo a los residentes por WhatsApp.").classes("text-sm muted")
            ui.label("Ver informe").classes("text-sm font-semibold").style(f"color:{PALM}")
            ui.icon("chevron_right").style(f"color:{PALM}")

