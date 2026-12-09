"""Lectura del gas: el mes en una tabla, la toma desde el celular, el cobro y el aviso a los residentes."""

from __future__ import annotations

import uuid
from datetime import date, timedelta

from fastapi import Response
from nicegui import app, ui
from sqlalchemy import select

from app.auth.service import AuthContext, load_context
from app.db.models import Apartment, GasRound
from app.db.session import platform_session, tenant_session
from app.lib import storage
from app.lib.dates import first_of_month, format_date, today_in
from app.lib.money import format_money, to_cents
from app.modules.communications.service import Audience, preview_audience
from app.modules.gas import service as gas
from app.modules.gas.service import NOTICE_TEXT, GasConfig, GasError
from app.pages.expenses_page import month_label
from app.ui.components import (
    back_link,
    badge,
    dialog_actions,
    dialog_card,
    empty_state,
    error_label,
)
from app.ui.context import RESIDENTIAL_KEY, TOKEN_KEY, page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import HIBISCUS, LINE, MANGO, MUTED, PALM

STATES = {
    "pending": ("Pendiente", MUTED),
    "no_number": ("Falta el número", MANGO),
    "alert": ("Revisar", HIBISCUS),
    "first": ("Primera lectura", "#2A78D6"),
    "ready": ("Lista", PALM),
    "billed": ("Cobrada", PALM),
}
FILTERS = {"all": "Todos", "pending": "Pendientes", "review": "Revisar", "ready": "Listos", "billed": "Cobrados"}
FILTER_STATES = {"pending": {"pending"}, "review": {"alert", "no_number", "first"}, "ready": {"ready"},
                 "billed": {"billed"}}


def _cents(text) -> int | None:
    text = (str(text or "")).strip()
    if not text:
        return None
    try:
        return to_cents(text)
    except ValueError:
        return None


@ui.page("/gas")
async def gas_page(mes: str | None = None) -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Gas", "/gas"):
        if not require(ctx, "gas.read") or ctx.active is None:
            return
        res = ctx.active
        today = today_in(res.timezone)
        cfg = gas.gas_config(res)
        async with tenant_session(res.id) as s:
            periods = list((await s.scalars(select(GasRound.period).where(GasRound.residential_id == res.id)
                                            .order_by(GasRound.period.desc()))).all())
        current = first_of_month(today)
        if current not in periods:
            periods.insert(0, current)
        try:
            chosen = first_of_month(date.fromisoformat(mes)) if mes else current
        except ValueError:
            chosen = current
        f = {"period": chosen.isoformat(), "filter": "all"}

        with page_header("Gas", "Lecturas mensuales del contador de gas de cada apartamento, su cobro y el "
                                "aviso a los residentes."):
            with ui.row().classes("gap-2"):
                if ctx.can("settings.manage"):
                    ui.button(icon="tune", on_click=lambda: config_dialog(ctx)).props("flat round") \
                        .tooltip("Configuración del gas").mark("gas-config")
                if ctx.can("gas.manage"):
                    ui.button("Tomar lecturas", icon="photo_camera",
                              on_click=lambda: ui.navigate.to("/gas/tomar")).props("unelevated").mark("gas-take")
        if not cfg.enabled:
            with ui.row().classes("w-full items-center gap-3 rounded-xl px-4 py-3 text-sm no-wrap") \
                    .style(f"background:#FFF6E0;border:1px solid {MANGO}"):
                ui.icon("info", size="20px").style(f"color:{MANGO}")
                ui.label("El gas no está activado en el chatbot: los residentes no ven «Mi lectura de gas» y el "
                         "número del lector no puede mandar fotos por WhatsApp. Las lecturas desde el celular sí "
                         "funcionan. Actívalo con el botón de configuración.").classes("grow")

        ui.select({p.isoformat(): month_label(p).capitalize() for p in periods}, value=f["period"], label="Mes",
                  on_change=lambda e: (f.update(period=e.value), body.refresh())) \
            .props("dense outlined").classes("w-56").mark("gas-month")

        @ui.refreshable
        async def body() -> None:
            period = date.fromisoformat(f["period"])
            async with tenant_session(res.id) as s:
                rnd = await gas.get_round(s, res.id, period)
                view = await gas.round_view(s, res, rnd) if rnd else None
            if view is None:
                empty_state(f"Aún no hay lecturas de {month_label(period)}.",
                            "Toma las lecturas desde el celular con «Tomar lecturas», o pide al lector que mande "
                            "las fotos por WhatsApp con el apartamento y la lectura escritos.")
                return
            rnd = view.round
            cur = res.currency
            total = len(view.rows)
            with_reading = sum(1 for r in view.rows if r.reading is not None and r.reading.reading is not None)
            billed_rows = [r for r in view.rows if r.state == "billed"]
            billed_total = sum(r.amount_cents or 0 for r in billed_rows)
            to_bill = view.to_bill
            tiles = [
                ("Lecturas", f"{with_reading} de {total}", f"{view.count('pending')} pendientes"),
                ("Para revisar", str(view.count("alert", "no_number", "first")), "Alertas, sin número o primera"),
                ("Consumo del mes", f"{gas.fmt_qty(view.total_consumption)} {rnd.unit}",
                 f"Precio: {format_money(rnd.price_cents, cur)} por unidad" if rnd.price_cents else "Sin precio"),
                ("Cobrado", format_money(billed_total, cur),
                 f"Listo para cobrar: {format_money(sum(r.amount_cents for r in to_bill), cur)}"),
            ]
            with ui.element("div").classes("panel w-full grid grid-cols-2 lg:grid-cols-4 overflow-hidden"):
                for i, (label, value, hint) in enumerate(tiles):
                    with ui.column().classes("gap-1 p-5").style("border-left:1px solid var(--line)" if i else ""):
                        ui.label(label).classes("text-sm muted")
                        ui.label(value).classes("text-[24px] leading-none font-bold num").mark(f"gas-tile-{i}")
                        ui.label(hint).classes("text-xs muted")

            by_person: dict[str, int] = {}
            for r in view.rows:
                if r.reading is not None and r.reading.reading is not None:
                    who = r.reading.reported_by or "Sin indicar"
                    by_person[who] = by_person.get(who, 0) + 1
            if by_person:
                with ui.row().classes("w-full items-center gap-2 flex-wrap text-sm").mark("gas-by-person"):
                    ui.label("Tomadas por:").classes("muted")
                    for who, n in sorted(by_person.items(), key=lambda kv: -kv[1]):
                        ui.label(f"{who} · {n}").classes("rounded-full px-3 py-0.5") \
                            .style("background:var(--mist)")

            with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                ui.toggle(FILTERS, value=f["filter"], on_change=lambda e: (f.update(filter=e.value), body.refresh())) \
                    .props("no-caps unelevated toggle-color=primary").mark("gas-filter")
                ui.element("div").classes("grow")
                if ctx.can("gas.manage") and ctx.can("invoices.write"):
                    ui.button("Cambiar precio", icon="sell", on_click=lambda: price_dialog(ctx, rnd, body)) \
                        .props("flat no-caps").mark("gas-price")
                if ctx.can("invoices.write") and to_bill:
                    ui.button(f"Cobrar {len(to_bill)} lectura{'s' if len(to_bill) != 1 else ''}", icon="request_quote",
                              on_click=lambda: bill_dialog(ctx, view, body)).props("unelevated").mark("gas-bill")
                if ctx.can("campaigns.manage") and billed_rows:
                    ui.button("Avisar a los residentes", icon="send",
                              on_click=lambda: notice_dialog(ctx, rnd)).props("flat no-caps").mark("gas-notice")
            if rnd.notice_campaign_id:
                ui.link("Ver el último aviso enviado", f"/whatsapp/envios/{rnd.notice_campaign_id}") \
                    .classes("text-sm")

            wanted = FILTER_STATES.get(f["filter"])
            rows = [r for r in view.rows if wanted is None or r.state in wanted]
            if not rows:
                empty_state("No hay apartamentos con este filtro.")
                return
            with ui.column().classes("panel w-full p-2 gap-0 overflow-x-auto"):
                with ui.row().classes("w-full gap-3 px-3 py-2 text-xs muted no-wrap min-w-[860px]"):
                    for text, cls in [("Apartamento", "w-48"), ("Anterior", "w-28 text-right"),
                                      ("Actual", "w-28 text-right"), ("Consumo", "w-28 text-right"),
                                      ("Monto", "w-32 text-right"), ("Foto", "w-14"), ("Estado", "grow")]:
                        ui.label(text).classes(f"{cls} shrink-0")
                for row in rows:
                    _row(ctx, res, rnd, row, body)

        await body()


def _row(ctx, res, rnd: GasRound, row: gas.Row, refresh) -> None:
    r = row.reading
    label, color = STATES[row.state]
    clickable = ctx.can("gas.manage")
    with ui.row().classes("w-full items-center gap-3 px-3 py-2.5 no-wrap min-w-[860px] rounded-lg"
                          + (" cursor-pointer hover:bg-[#F3F6F5]" if clickable else "")) \
            .style(f"border-top:1px solid {LINE}").mark("gas-row") as line:
        with ui.column().classes("gap-0 w-48 shrink-0 min-w-0"):
            ui.label(row.number).classes("font-semibold num")
            ui.label(row.holder or "—").classes("text-xs muted truncate")
        ui.label(gas.fmt_qty(row.previous)).classes("w-28 shrink-0 text-right num text-sm")
        ui.label(gas.fmt_qty(r.reading) if r else "—").classes("w-28 shrink-0 text-right num text-sm font-semibold")
        qty = row.consumption
        ui.label(f"{gas.fmt_qty(qty)}" if qty is not None else "—").classes("w-28 shrink-0 text-right num text-sm") \
            .style(f"color:{HIBISCUS}" if qty is not None and qty < 0 else "")
        ui.label(format_money(row.amount_cents, res.currency) if row.amount_cents else "—") \
            .classes("w-32 shrink-0 text-right num text-sm")
        with ui.element("div").classes("w-14 shrink-0"):
            if r and r.photo_document_id:
                ui.image(f"/gas/foto/{r.photo_document_id}").classes("w-10 h-10 rounded-md") \
                    .props("fit=cover").style(f"border:1px solid {LINE}")
        with ui.column().classes("gap-0 grow min-w-0"):
            badge(label, color)
            if row.alerts and row.state != "billed":
                ui.label(row.alerts[0]).classes("text-xs truncate").style(f"color:{color}")
            elif row.state == "first":
                ui.label("Sin lectura anterior: no se cobra. Ponla al editar.").classes("text-xs muted truncate")
            elif row.notes:
                ui.label(row.notes[0]).classes("text-xs muted truncate")
    if clickable:
        line.on("click", lambda _e, row=row: reading_dialog(ctx, rnd, row, refresh))


# ═══ Diálogos ═══════════════════════════════════════════════════════════


async def reading_dialog(ctx: AuthContext, rnd: GasRound, row: gas.Row, refresh) -> None:
    res = ctx.active
    r = row.reading
    billed = row.state == "billed"
    state = {"photo": None}
    with ui.context.client.content:
        dialog, card = dialog_card(f"Gas de {row.number} · {month_label(rnd.period)}", "520px")
    with card:
        if r and r.photo_document_id:
            ui.image(f"/gas/foto/{r.photo_document_id}").classes("w-full max-h-[360px] rounded-lg") \
                .props("fit=contain").style("background:#000")
        if r and r.reported_by:
            ui.label(f"Tomada por {r.reported_by}" + (" por WhatsApp" if r.source == "whatsapp" else "")) \
                .classes("text-xs muted")
        for a in row.alerts:
            ui.label(a).classes("text-sm").style(f"color:{HIBISCUS}")
        with ui.row().classes("w-full gap-3 no-wrap"):
            prev = ui.input("Lectura anterior", value=gas.fmt_qty(row.previous) if row.previous is not None else "") \
                .props("inputmode=decimal").classes("grow").mark("gr-previous")
            cur = ui.input("Lectura actual", value=gas.fmt_qty(r.reading) if r and r.reading is not None else "") \
                .props("inputmode=decimal").classes("grow").mark("gr-reading")
        if billed:
            prev.disable()
            cur.disable()
            ui.label("Ya se cobró. Para corregirla, anula su cargo en el apartamento.").classes("text-xs muted")

        async def on_photo(e) -> None:
            state["photo"] = gas.Photo(e.file.name, await e.file.read())
            note.set_text(f"Foto nueva: {e.file.name}")

        if not billed:
            ui.upload(label="Cambiar o añadir la foto", auto_upload=True, max_files=1, on_upload=on_photo) \
                .props("accept=image/* flat bordered").classes("w-full sim-upload")
        note = ui.label("").classes("text-xs muted")
        error = error_label()

        async def save() -> None:
            try:
                reading = gas.parse_quantity(cur.value)
                previous = gas.parse_quantity(prev.value)
                async with tenant_session(res.id) as s:
                    await gas.record_reading(s, res=res, period=rnd.period, apartment_id=row.apartment_id,
                                             reading=reading, previous=previous, photo=state["photo"],
                                             reported_by=ctx.user.name, actor_id=ctx.user.id)
            except GasError as e:
                error.set_text(str(e))
                return
            dialog.close()
            await refresh.refresh()

        if billed:
            with ui.row().classes("w-full justify-end"):
                ui.button("Cerrar", on_click=dialog.close).props("flat")
        else:
            dialog_actions(dialog, "Guardar", save, marker="gr-save")
    dialog.open()


async def price_dialog(ctx: AuthContext, rnd: GasRound, refresh) -> None:
    res = ctx.active
    with ui.context.client.content:
        dialog, card = dialog_card(f"Precio del gas · {month_label(rnd.period)}", "420px")
    with card:
        price = ui.input(f"Precio por unidad ({rnd.unit})",
                         value=f"{rnd.price_cents / 100:,.2f}" if rnd.price_cents else "") \
            .props(f'prefix="{res.currency}"').classes("w-full").mark("gas-price-input")
        error = error_label()

        async def save() -> None:
            cents = _cents(price.value)
            if cents is None:
                error.set_text("Escribe el precio.")
                return
            try:
                async with tenant_session(res.id) as s:
                    await gas.set_price(s, residential_id=res.id, actor_id=ctx.user.id, round_id=rnd.id,
                                        price_cents=cents)
            except GasError as e:
                error.set_text(str(e))
                return
            dialog.close()
            await refresh.refresh()

        dialog_actions(dialog, "Guardar", save, marker="gas-price-save")
    dialog.open()


async def bill_dialog(ctx: AuthContext, view: gas.RoundView, refresh) -> None:
    res = ctx.active
    rnd = view.round
    rows = view.to_bill
    total = sum(r.amount_cents for r in rows)
    waiting = view.count("alert", "no_number", "first")
    today = today_in(res.timezone)
    due_days = gas.gas_config(res).due_days
    with ui.context.client.content:
        dialog, card = dialog_card("Cobrar el gas", "480px")
    with card:
        ui.label(f"Se cargará el gas de {month_label(rnd.period)} a {len(rows)} apartamento"
                 f"{'s' if len(rows) != 1 else ''} por {format_money(total, res.currency)} en total.") \
            .classes("font-semibold").mark("bill-summary")
        ui.label(f"Vence el {format_date(today + timedelta(days=due_days))}. "
                 "Cada cargo aparece en el estado de cuenta del apartamento.").classes("text-sm muted")
        if waiting:
            ui.label(f"{waiting} lectura{'s' if waiting != 1 else ''} para revisar no se cobra"
                     f"{'n' if waiting != 1 else ''} todavía.").classes("text-sm").style(f"color:{MANGO}")
        error = error_label()

        async def go() -> None:
            try:
                async with tenant_session(res.id) as s:
                    result = await gas.bill_round(s, res=res, actor_id=ctx.user.id, round_id=rnd.id, today=today)
            except GasError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.notify(f"{result.billed} cargos de gas creados por {format_money(result.total_cents, res.currency)}.",
                      type="positive")
            await refresh.refresh()

        dialog_actions(dialog, "Cobrar", go, marker="bill-go")
    dialog.open()


async def notice_dialog(ctx: AuthContext, rnd: GasRound) -> None:
    res = ctx.active
    today = today_in(res.timezone)
    state = {"text": NOTICE_TEXT}
    with ui.context.client.content:
        dialog, card = dialog_card("Avisar a los residentes", "600px")
    with card:
        ui.label("Cada residente recibe la lectura de su apartamento. Se envía desde tu WhatsApp Web, como los "
                 "recordatorios. Solo a quien puede ver las cuentas del apartamento.").classes("text-sm muted")
        ui.textarea("Mensaje").bind_value(state, "text").classes("w-full").props("autogrow outlined") \
            .mark("notice-text")
        info = ui.label("").classes("font-semibold").mark("notice-count")
        error = error_label()

        async def count() -> None:
            try:
                async with tenant_session(res.id) as s:
                    extra = await gas.notice_values(s, res, rnd)
                    pv = await preview_audience(s, res.id, Audience("apartments", apartment_ids=[a.hex for a in extra]),
                                                state["text"], "billing", today, extra)
                n = len(pv.recipients)
                info.set_text(f"{n} residente{'s' if n != 1 else ''} lo recibirá{'n' if n != 1 else ''}"
                              + (f" · {len(pv.excluded)} no" if pv.excluded else ""))
            except Exception as e:  # noqa: BLE001 — se muestra al usuario
                info.set_text(str(e))

        async def go() -> None:
            try:
                async with tenant_session(res.id) as s:
                    camp = await gas.send_notice(s, res=res, actor_id=ctx.user.id, round_id=rnd.id,
                                                 body=state["text"], today=today)
                    cid = camp.id
            except GasError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.navigate.to(f"/whatsapp/envios/{cid}")

        await count()
        dialog_actions(dialog, "Preparar envío", go, marker="notice-go")
    dialog.open()


async def config_dialog(ctx: AuthContext) -> None:
    res = ctx.active
    cfg = gas.gas_config(res)
    with ui.context.client.content:
        dialog, card = dialog_card("Configuración del gas", "520px")
    with card:
        enabled = ui.switch("Activado: «Mi lectura de gas» en el chatbot y fotos del lector por WhatsApp",
                            value=cfg.enabled).mark("cfg-gas-enabled")
        with ui.row().classes("w-full gap-3 no-wrap"):
            unit = ui.input("Unidad", value=cfg.unit, placeholder="galones").classes("grow").mark("cfg-gas-unit")
            price = ui.input("Precio por unidad", value=f"{cfg.price_cents / 100:,.2f}" if cfg.price_cents else "") \
                .props(f'prefix="{res.currency}"').classes("grow").mark("cfg-gas-price")
        due = ui.number("Días para pagar el cargo", value=cfg.due_days, min=0, max=60, step=1, format="%.0f") \
            .classes("w-full")
        readers = ui.textarea("Empleados que mandan las lecturas por WhatsApp (nombre y teléfono, uno por línea)",
                              value="\n".join(r.line() for r in cfg.readers),
                              placeholder="Ramón Pérez, +1 809 555 0150") \
            .classes("w-full").props("autogrow").mark("cfg-gas-readers")
        ui.label("Cada lectura que manden queda con su nombre. Escriben al número del personal (Configuración → "
                 "WhatsApp) o, si no hay, al de los residentes.").classes("text-xs muted")
        ui.label("El precio se propone al empezar cada mes; puedes cambiarlo en ese mes antes de cobrar.") \
            .classes("text-xs muted")
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(res.id) as s:
                    await gas.save_gas_config(s, residential=res, actor_id=ctx.user.id, cfg=GasConfig(
                        enabled=enabled.value, unit=unit.value, price_cents=_cents(price.value) or 0,
                        due_days=int(due.value or 0), readers=(readers.value or "").splitlines()))
            except GasError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.navigate.reload()

        dialog_actions(dialog, "Guardar", save, marker="cfg-gas-save")
    dialog.open()


# ═══ Tomar lecturas desde el celular ════════════════════════════════════


@ui.page("/gas/tomar")
async def take_readings_page() -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Tomar lecturas", "/gas"):
        if not require(ctx, "gas.manage") or ctx.active is None:
            return
        res = ctx.active
        today = today_in(res.timezone)
        period = first_of_month(today)
        back_link("Gas", "/gas")
        page_header("Tomar lecturas", f"{month_label(period).capitalize()}. Elige el apartamento, toma la foto del "
                                      "contador y escribe el número.")
        state: dict = {"apt": None, "photo": None, "last": ""}

        async def pending() -> tuple[dict[str, str], list[str]]:
            async with tenant_session(res.id) as s:
                apts = (await s.execute(select(Apartment.id, Apartment.number).where(
                    Apartment.residential_id == res.id).order_by(Apartment.number))).all()
                rnd = await gas.get_round(s, res.id, period)
                view = await gas.round_view(s, res, rnd) if rnd else None
            done = {r.apartment_id for r in view.rows if r.reading and r.reading.reading is not None} if view else set()
            options = {a.hex: n + ("  ✓" if a in done else "") for a, n in apts}
            todo = [a.hex for a, _ in apts if a not in done]
            return options, todo

        options, todo = await pending()
        state["apt"] = todo[0] if todo else None

        with ui.column().classes("panel w-full max-w-[520px] p-5 gap-4"):
            progress = ui.label(f"Faltan {len(todo)} de {len(options)}").classes("text-sm muted").mark("take-progress")
            apt = ui.select(options, label="Apartamento", with_input=True, value=state["apt"]) \
                .bind_value(state, "apt").classes("w-full").mark("take-apt")

            async def on_photo(e) -> None:
                state["photo"] = gas.Photo(e.file.name, await e.file.read())
                shot.set_text("Foto lista")

            upload = ui.upload(label="Foto del contador", auto_upload=True, max_files=1, on_upload=on_photo) \
                .props("accept=image/* capture=environment flat bordered").classes("w-full sim-upload") \
                .mark("take-photo")
            shot = ui.label("").classes("text-xs").style(f"color:{PALM}")
            reading = ui.input("Lectura del contador").props("inputmode=decimal outlined") \
                .classes("w-full text-lg").mark("take-reading")
            error = error_label()
            last = ui.label("").classes("text-sm").mark("take-last")

            async def save() -> None:
                if not state["apt"]:
                    error.set_text("Elige el apartamento.")
                    return
                try:
                    value = gas.parse_quantity(reading.value)
                    if value is None and state["photo"] is None:
                        error.set_text("Escribe la lectura o toma la foto.")
                        return
                    async with tenant_session(res.id) as s:
                        r = await gas.record_reading(s, res=res, period=period, apartment_id=uuid.UUID(state["apt"]),
                                                     reading=value, photo=state["photo"], source="web",
                                                     reported_by=ctx.user.name, actor_id=ctx.user.id)
                        qty = gas.consumption(r)
                except GasError as e:
                    error.set_text(str(e))
                    return
                error.set_text("")
                name = options[state["apt"]].replace("  ✓", "")
                msg = f"Guardado {name}: {gas.fmt_qty(r.reading)}"
                if qty is not None:
                    msg += f" · consumo {gas.fmt_qty(qty)}"
                    if qty < 0:
                        msg += " · ¡menor que la anterior, revisa!"
                last.set_text(msg)
                last.style(f"color:{HIBISCUS if qty is not None and qty < 0 else PALM}")
                new_options, new_todo = await pending()
                options.clear()
                options.update(new_options)
                apt.set_options(new_options, value=new_todo[0] if new_todo else None)
                progress.set_text(f"Faltan {len(new_todo)} de {len(new_options)}")
                reading.set_value("")
                state["photo"] = None
                shot.set_text("")
                upload.reset()

            ui.button("Guardar y seguir", icon="check", on_click=save).props("unelevated size=lg") \
                .classes("w-full").mark("take-save")


# ═══ Historial en la ficha del apartamento ══════════════════════════════


async def apartment_gas_panel(ctx: AuthContext, apartment_id: uuid.UUID) -> None:
    if not ctx.can("gas.read"):
        return
    res = ctx.active
    async with tenant_session(res.id) as s:
        items = await gas.apartment_history(s, res.id, apartment_id, limit=6)
    if not items:
        return
    with ui.column().classes("panel w-full p-5 gap-2").mark("apt-gas"):
        with ui.row().classes("w-full items-center justify-between"):
            ui.label("Gas").classes("text-base font-semibold")
            ui.link("Ver lecturas", "/gas").classes("text-sm")
        for h in items:
            r = h.reading
            with ui.row().classes("w-full items-center gap-3 text-sm no-wrap pt-2") \
                    .style(f"border-top:1px solid {LINE}"):
                if r.photo_document_id:
                    with ui.link(target=f"/gas/foto/{r.photo_document_id}", new_tab=True):
                        ui.image(f"/gas/foto/{r.photo_document_id}").classes("w-10 h-10 rounded-md") \
                            .props("fit=cover")
                with ui.column().classes("gap-0 grow min-w-0"):
                    ui.label(month_label(h.period).capitalize()).classes("font-semibold")
                    ui.label(f"Lectura {gas.fmt_qty(r.reading)} · consumo "
                             f"{gas.fmt_qty(h.consumption)} {h.unit}").classes("text-xs muted num")
                ui.label(format_money(h.amount_cents, res.currency) if h.amount_cents else "—") \
                    .classes("num shrink-0")
                if r.invoice_id:
                    badge("Cobrado", PALM)


# ═══ Fotos (solo con sesión y permiso) ══════════════════════════════════


@app.get("/gas/foto/{document_id}")
async def gas_photo(document_id: str) -> Response:
    try:
        doc_id = uuid.UUID(document_id)
    except ValueError:
        return Response(status_code=404)
    async with platform_session() as s:
        ctx = await load_context(s, app.storage.user.get(TOKEN_KEY), app.storage.user.get(RESIDENTIAL_KEY))
    if ctx is None or ctx.active is None or not ctx.session.mfa_passed or not ctx.can("gas.read"):
        return Response("No autorizado.", status_code=403)
    try:
        async with tenant_session(ctx.active.id) as s:
            doc = await gas.photo_of(s, ctx.active.id, doc_id)
        content = storage.read(doc.storage_key)
    except (GasError, storage.StorageError, FileNotFoundError):
        return Response(status_code=404)
    return Response(content, media_type=doc.mime_type,
                    headers={"Cache-Control": "private, max-age=3600",
                             "Content-Disposition": f'inline; filename="{doc.file_name}"'})
