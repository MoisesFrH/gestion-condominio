"""Panel principal: el estado de cobro del mes de un vistazo."""

from __future__ import annotations

import html
from datetime import date
from itertools import groupby

from nicegui import ui

from app.db.session import tenant_session
from app.lib.dates import format_date, month_label, today_in
from app.lib.money import format_money, format_money_short
from app.modules.dashboard.service import Activity, Dashboard, Unit, build_dashboard
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import HIBISCUS, LINE, MANGO, MUTED, PALM, STATUS_COLORS

STATE_LABELS = {
    "paid": "Al día",
    "pending": "Debe, sin vencer",
    "overdue": "Con cuotas vencidas",
    "vacant": "Desocupado",
    "maintenance": "En mantenimiento",
}


@ui.page("/")
async def dashboard_page(fecha: str | None = None) -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Panel", "/"):
        if not require(ctx, "dashboard.read"):
            return
        if ctx.active is None:
            page_header("Panel")
            _empty_residentials()
            return
        res = ctx.active
        today = today_in(res.timezone)
        as_of = _parse_as_of(fecha, today)
        historic = as_of < today
        async with tenant_session(res.id) as s:
            d = await build_dashboard(s, res.id, as_of, historic=historic)
        header = page_header(res.name, f"Situación a {format_date(as_of)}")
        with header:
            _as_of_picker(as_of, today)
        if not d.units:
            _empty_apartments()
            return
        if historic:
            with ui.row().classes("w-full items-center gap-3 rounded-xl px-4 py-3 text-sm no-wrap") \
                    .style(f"background:#FFF6E0;border:1px solid {MANGO}").mark("historic-banner"):
                ui.icon("history", size="20px").style(f"color:{MANGO}")
                ui.label(f"Estás viendo el residencial como estaba el {format_date(as_of)}: cuotas emitidas y "
                         "pagos con fecha hasta ese día. Los apartamentos y residentes son los de hoy.").classes("grow")
        _collection_hero(ctx, d, res.currency, actions=not historic)
        _to_collect(ctx, d, res.currency, actions=not historic)
        if not historic and ctx.can("cases.read"):
            await _cases_strip(res)
        if not historic:
            from app.pages.monthly_report_page import due_strip

            await due_strip(ctx)
        _kpi_strip(d, res.currency)
        _history_chart(d, res.currency)
        _activity(d, res.currency)


# ─── secciones ──────────────────────────────────────────────────────────


def _parse_as_of(text: str | None, today: date) -> date:
    """Fecha de la URL (?fecha=AAAA-MM-DD). Sin fecha, inválida o futura: hoy."""
    try:
        value = date.fromisoformat(text) if text else today
    except ValueError:
        return today
    return min(value, today) if value >= date(2000, 1, 1) else today


def _as_of_picker(as_of: date, today: date) -> None:
    """Selector de la fecha de corte del panel: recarga el panel tal como estaba ese día."""
    def go(e) -> None:
        try:
            value = date.fromisoformat((e.value or "").strip())
        except ValueError:
            return  # todavía escribiendo
        if value == as_of:
            return
        if value > today:
            ui.notify("No se puede ver una fecha futura.", type="warning")
            return
        ui.navigate.to("/" if value == today else f"/?fecha={value.isoformat()}")

    with ui.row().classes("items-center gap-2"):
        if as_of < today:
            ui.button("Volver a hoy", icon="today", on_click=lambda: ui.navigate.to("/")).props("flat") \
                .mark("back-to-today")
        ui.date_input("Fecha de corte", value=as_of.isoformat(), on_change=go) \
            .props("dense outlined").classes("w-52").mark("as-of")


def _collection_hero(ctx, d: Dashboard, currency: str, actions: bool = True) -> None:
    k = d.kpis
    with ui.column().classes("panel w-full p-6 gap-5"):
        with ui.row().classes("w-full justify-between items-start gap-6"):
            with ui.column().classes("gap-1"):
                ui.label(f"Cobro de {month_label(d.month)}").classes("text-lg font-semibold")
                rate = k.collection_rate
                ui.label(
                    f"{format_money(k.month_invoices_paid, currency)} cobrados de "
                    f"{format_money(k.billed_month, currency)} facturados"
                    if k.billed_month else "Todavía no hay cuotas emitidas este mes."
                ).classes("muted num")
            if k.billed_month:
                ui.label(f"{round((rate or 0) * 100)} %").classes(
                    "text-[44px] leading-none font-bold num tracking-tight"
                ).style(f"color:{PALM}").mark("collection-rate")
        if k.billed_month:
            _progress_bar(k.month_invoices_paid, k.billed_month)
        _interactive_map(ctx, d, currency, actions)


def _progress_bar(value: int, total: int) -> None:
    pct = min(100, round(value / total * 100)) if total else 0
    with ui.element("div").classes("w-full h-2 rounded-full overflow-hidden").style(f"background:{LINE}"):
        ui.element("div").classes("h-full rounded-full").style(f"width:{pct}%;background:{PALM}")


def _is_large(units: list[Unit]) -> bool:
    """Con muchos apartamentos el mapa grande no cabe: se usa la vista compacta por edificio."""
    return len(units) > 48 or len({u.building for u in units}) > 4


def _interactive_map(ctx, d: Dashboard, currency: str, actions: bool = True) -> None:
    """Mapa de cobro con filtros: por estado (pulsando la leyenda) y por edificio (selector o clic).

    Al elegir un edificio se abre su detalle debajo: su fachada, sus cifras y sus apartamentos.
    """
    units = d.units
    large = _is_large(units)
    buildings: list[tuple[str, list[Unit]]] = [(b, list(g)) for b, g in groupby(units, key=lambda u: u.building)]
    names = {code: (apts[0].building_name or code) for code, apts in buildings}
    st: dict = {"states": set(), "building": None, "by_debt": False}

    def visible(u: Unit) -> bool:
        return not st["states"] or u.state in st["states"]

    def set_building(code: str | None) -> None:
        st["building"] = code
        body.refresh()

    def pick(code: str | None) -> None:
        """Clic en un edificio del mapa: lo elige, o lo suelta si ya estaba elegido."""
        new = None if code == st["building"] else code
        if select.value != new:
            select.set_value(new)  # dispara set_building
        else:
            set_building(new)

    def toggle_state(state: str) -> None:
        st["states"] ^= {state}
        body.refresh()

    with ui.row().classes("w-full items-center gap-x-6 gap-y-2 flex-wrap text-sm"):
        ui.label(f"{len(buildings)} edificios, {len(units)} apartamentos" if large
                 else f"{len(units)} apartamentos").classes("muted grow")
        select = ui.select({code: names[code] for code, _ in buildings}, label="Ver un edificio",
                           with_input=True, clearable=True,
                           on_change=lambda e: set_building(e.value)) \
            .props("dense outlined options-dense").classes("w-56").mark("bldg-select")
        if large:
            ui.switch("Más deuda primero", on_change=lambda e: (st.update(by_debt=e.value), body.refresh())) \
                .props("dense").mark("by-debt")
    ui.on("bldg_pick", lambda e: pick(e.args))

    @ui.refreshable
    def body() -> None:
        if large:
            _compact_map(buildings, st, visible, currency)
        else:
            with ui.row().classes("w-full gap-8 items-end flex-wrap"):
                for code, apts in buildings:
                    dim = bool(st["building"]) and code != st["building"]
                    with ui.column().classes("gap-1.5").style("opacity:.35" if dim else ""):
                        _facade(apts, visible, currency)
                        ui.label(names[code]).classes("text-sm font-semibold pl-7 pt-1 cursor-pointer "
                                                      "hover:underline").on("click", lambda c=code: pick(c))
        _legend(units, st["states"], toggle_state)
        if st["building"]:
            apts = next(a for c, a in buildings if c == st["building"])
            _building_detail(ctx, names[st["building"]], apts, visible, currency, large,
                             on_close=lambda: select.set_value(None), actions=actions)

    body()


def _facade(apts: list[Unit], visible, currency: str) -> None:
    """Un edificio como fachada: pisos de arriba abajo, un recuadro (enlace a la ficha) por apartamento."""
    for floor, row in groupby(apts, key=lambda u: u.floor):
        with ui.row().classes("gap-1.5 items-center no-wrap"):
            ui.label(f"P{floor}").classes("text-[11px] w-5 muted num")
            for u in row:
                shown = visible(u)
                light = " light" if (u.state in ("vacant", "pending") or not shown) else ""
                color = STATUS_COLORS[u.state] if shown else LINE
                with ui.link(target=f"/apartamentos/{u.id}").classes(f"unit{light} num no-underline") \
                        .style(f"background:{color}"):
                    ui.label(u.number.split("-")[-1])
                    ui.tooltip(_unit_tip(u, currency).replace("\n", ". "))


def _unit_tip(u: Unit, currency: str) -> str:
    tip = f"{u.number}: {STATE_LABELS[u.state]}"
    if u.responsible:
        tip += f"\n{u.responsible}"
    if u.overdue:
        tip += f"\n{u.overdue_count} cuota(s) vencida(s): {format_money(u.overdue, currency)}"
    elif u.owed:
        tip += f"\nDebe {format_money(u.owed, currency)}"
    return tip


def _compact_map(buildings: list[tuple[str, list[Unit]]], st: dict, visible, currency: str) -> None:
    """Un bloque pequeño por edificio (pisos de arriba abajo), todos en una pantalla.

    Se dibuja como un único bloque HTML: con cientos de apartamentos es mucho más ligero que un
    componente por recuadro. Cada recuadro enlaza a la ficha; el nombre del edificio lo abre en detalle.
    """
    filtering = bool(st["states"])

    def tile(code: str, apts: list[Unit]) -> str:
        floors = [list(g) for _, g in groupby(apts, key=lambda u: u.floor)]
        cols = max(len(f) for f in floors)
        overdue = [u for u in apts if u.state == "overdue"]
        chosen = st["building"] == code
        dim = (filtering and not any(visible(u) for u in apts)) or (st["building"] and not chosen)
        cells = []
        for floor in floors:
            for u in floor:
                color = STATUS_COLORS[u.state] if visible(u) else LINE
                cells.append(f'<a class="cell" href="/apartamentos/{u.id}" '
                             f'title="{html.escape(_unit_tip(u, currency))}" style="background:{color}"></a>')
            cells.extend('<span></span>' for _ in range(cols - len(floor)))
        name = html.escape(apts[0].building_name or code)
        badge = (f'<span class="badge" title="Apartamentos con cuotas vencidas">{len(overdue)}</span>'
                 if overdue else "")
        classes = "bldg" + (" dim" if dim else "") + (" chosen" if chosen else "")
        return (f'<div class="{classes}">'
                f'<div class="cells" style="grid-template-columns:repeat({cols},1fr)">{"".join(cells)}</div>'
                f'<button class="lbl" type="button" title="Ver {name}" '
                f'onclick="emitEvent(\'bldg_pick\', \'{html.escape(code)}\')">'
                f'<span>{html.escape(code)}</span>{badge}</button></div>')

    items = buildings
    if st["by_debt"]:
        items = sorted(buildings, key=lambda b: -sum(u.overdue for u in b[1]))
    ui.html('<div class="bldg-grid">' + "".join(tile(c, a) for c, a in items) + "</div>",
            sanitize=False).classes("w-full").mark("compact-map")


def _legend(units: list[Unit], selected: set[str], toggle) -> None:
    """La leyenda también es el filtro: un clic deja solo ese estado; otro clic lo quita."""
    counts = {s: sum(1 for u in units if u.state == s) for s in STATE_LABELS}
    with ui.row().classes("gap-x-2 gap-y-2 flex-wrap text-sm items-center"):
        for state, label in STATE_LABELS.items():
            if counts[state] == 0 and state in ("maintenance",):
                continue
            on = state in selected
            faded = bool(selected) and not on
            with ui.row().classes("legend-chip items-center gap-2" + (" on" if on else "")) \
                    .style("opacity:.45" if faded else "") \
                    .on("click", lambda s=state: toggle(s)).mark(f"legend-{state}"):
                ui.element("span").classes("legend-dot").style(f"background:{STATUS_COLORS[state]}")
                ui.label(label).classes("muted")
                ui.label(str(counts[state])).classes("font-semibold num")
        if selected:
            ui.button("Quitar filtro", icon="close",
                      on_click=lambda: [toggle(s) for s in list(selected)]).props("flat dense size=sm")
        else:
            ui.label("Pulsa un estado para filtrar").classes("text-xs muted pl-2")


def _building_detail(ctx, name: str, apts: list[Unit], visible, currency: str, large: bool, on_close,
                     actions: bool = True) -> None:
    """Detalle de un edificio: sus cifras, su fachada y la lista de sus apartamentos."""
    billed = sum(u.month_billed for u in apts)
    paid = sum(u.month_paid for u in apts)
    overdue_units = [u for u in apts if u.overdue]
    overdue = sum(u.overdue for u in overdue_units)
    owed = sum(u.owed for u in apts)
    building_id = apts[0].building_id
    with ui.column().classes("w-full rounded-xl p-5 gap-4").style(f"background:#F6F8F7;border:1px solid {LINE}") \
            .mark("bldg-detail"):
        with ui.row().classes("w-full items-center justify-between gap-3"):
            ui.label(name).classes("text-lg font-semibold")
            with ui.row().classes("gap-2 items-center"):
                if actions and overdue_units and ctx.can("campaigns.manage"):
                    ui.button(f"Recordatorio a sus {len(overdue_units)} morosos", icon="send",
                              on_click=lambda: ui.navigate.to(
                                  f"/whatsapp/nuevo?audiencia=overdue&edificio={building_id}&plantilla=vencido")) \
                        .props("unelevated").mark("bldg-remind")
                ui.button(icon="close", on_click=on_close).props("flat round dense").tooltip("Cerrar")
        stats = [
            ("Apartamentos", str(len(apts)), None),
            ("Cobro del mes", f"{round(paid / billed * 100)} %" if billed else "—", None),
            ("Pendiente", format_money(owed, currency), None),
            ("Vencido", format_money(overdue, currency), HIBISCUS if overdue else None),
            ("Con cuotas vencidas", str(len(overdue_units)), HIBISCUS if overdue_units else None),
        ]
        with ui.row().classes("w-full gap-x-10 gap-y-3 flex-wrap"):
            for label, value, color in stats:
                with ui.column().classes("gap-0"):
                    ui.label(label).classes("text-xs muted")
                    ui.label(value).classes("text-lg font-bold num").style(f"color:{color}" if color else "")
        with ui.element("div").classes("w-full grid gap-6 items-start "
                                       + ("lg:grid-cols-[auto_1fr]" if large else "")):
            if large:
                with ui.column().classes("gap-1.5"):
                    _facade(apts, visible, currency)
            rows = [u for u in apts if visible(u)]
            with ui.column().classes("w-full gap-0 min-w-0"):
                with ui.row().classes("w-full gap-4 px-2 pb-1 text-xs muted no-wrap"):
                    ui.label("Apto.").classes("w-16 shrink-0")
                    ui.label("Responsable de pago").classes("grow")
                    ui.label("Estado").classes("w-44 shrink-0 max-sm:hidden")
                    ui.label("Pendiente").classes("w-28 shrink-0 text-right")
                    ui.label("Vencido").classes("w-28 shrink-0 text-right")
                if not rows:
                    ui.label("Ningún apartamento de este edificio con ese estado.").classes("muted text-sm p-2")
                for u in rows:
                    with ui.link(target=f"/apartamentos/{u.id}").classes(
                            "w-full no-underline text-[inherit] rounded-lg hover:bg-white"):
                        with ui.row().classes("w-full items-center gap-4 py-1.5 px-2 no-wrap text-sm") \
                                .style(f"border-top:1px solid {LINE}"):
                            ui.label(u.number).classes("font-semibold num w-16 shrink-0")
                            ui.label(u.responsible or "—").classes("grow truncate min-w-0")
                            with ui.row().classes("w-44 shrink-0 items-center gap-1.5 no-wrap max-sm:hidden"):
                                ui.element("span").classes("legend-dot").style(
                                    f"background:{STATUS_COLORS[u.state]}")
                                ui.label(STATE_LABELS[u.state]).classes("muted truncate")
                            ui.label(format_money(u.owed, currency) if u.owed else "—") \
                                .classes("num w-28 shrink-0 text-right")
                            ui.label(format_money(u.overdue, currency) if u.overdue else "—") \
                                .classes("num w-28 shrink-0 text-right font-semibold") \
                                .style(f"color:{HIBISCUS}" if u.overdue else "")


async def _cases_strip(res) -> None:
    """Casos abiertos y fuera de plazo, con acceso directo a la lista."""
    from app.modules.cases.service import case_counts, now_utc

    async with tenant_session(res.id) as s:
        c = await case_counts(s, res, now_utc())
    if not c.active:
        return
    with ui.link(target="/casos").classes("w-full no-underline text-[inherit]").mark("cases-strip"):
        with ui.row().classes("panel w-full px-6 py-4 items-center gap-4 hover:bg-[#F8FAF9]"):
            ui.icon("build_circle", size="28px").style(f"color:{HIBISCUS if c.overdue else PALM}")
            with ui.column().classes("gap-0 grow"):
                ui.label(f"{c.active} caso{'s' if c.active != 1 else ''} abierto{'s' if c.active != 1 else ''}") \
                    .classes("font-semibold")
                detail = f"{c.unanswered} sin responder"
                if c.overdue:
                    detail += f", {c.overdue} fuera de plazo"
                ui.label(detail).classes("text-sm").style(f"color:{HIBISCUS}" if c.overdue else f"color:{MUTED}")
            ui.label("Ver casos").classes("text-sm font-semibold").style(f"color:{PALM}")
            ui.icon("chevron_right").style(f"color:{PALM}")


def _to_collect(ctx, d: Dashboard, currency: str, actions: bool = True) -> None:
    """Lista de acción: los apartamentos con más deuda vencida y el atajo al recordatorio."""
    debtors = sorted((u for u in d.units if u.overdue), key=lambda u: (-u.overdue, u.number))
    if not debtors:
        return
    top = debtors[:10]
    with ui.column().classes("panel w-full p-6 gap-3"):
        with ui.row().classes("w-full items-start justify-between gap-4 flex-wrap"):
            with ui.column().classes("gap-0"):
                ui.label("A quién cobrar").classes("text-lg font-semibold")
                ui.label(f"{len(debtors)} apartamentos con cuotas vencidas"
                         + (f"; aquí los {len(top)} que más deben" if len(debtors) > len(top) else "")) \
                    .classes("muted text-sm")
            with ui.row().classes("gap-2"):
                ui.button("Informe de morosidad", icon="insights",
                          on_click=lambda: ui.navigate.to("/informes?tipo=morosidad")).props("flat")
                if actions and ctx.can("campaigns.manage"):
                    ui.button(f"Recordatorio a los {len(debtors)}", icon="send",
                              on_click=lambda: ui.navigate.to("/whatsapp/nuevo?audiencia=overdue&plantilla=vencido")) \
                        .props("unelevated").mark("remind-all")
        with ui.column().classes("w-full gap-0"):
            for u in top:
                with ui.link(target=f"/apartamentos/{u.id}").classes(
                        "w-full no-underline text-[inherit] rounded-lg hover:bg-[#F3F6F5]").mark("debtor-row"):
                    with ui.row().classes("w-full items-center gap-4 py-2 px-2 no-wrap") \
                            .style(f"border-top:1px solid {LINE}"):
                        ui.label(u.number).classes("font-semibold num w-20 shrink-0")
                        ui.label(u.responsible or "Sin responsable de pago").classes("grow truncate min-w-0")
                        ui.label(f"{u.overdue_count} cuota{'s' if u.overdue_count != 1 else ''}") \
                            .classes("text-sm muted num w-20 shrink-0 text-right")
                        ui.label(f"desde {format_date(u.overdue_since)}" if u.overdue_since else "") \
                            .classes("text-sm muted num w-36 shrink-0 text-right whitespace-nowrap max-sm:hidden")
                        ui.label(format_money(u.overdue, currency)).classes(
                            "font-semibold num w-32 shrink-0 text-right").style(f"color:{HIBISCUS}")


def _kpi_strip(d: Dashboard, currency: str) -> None:
    k = d.kpis
    items = [
        ("Pendiente de cobro", format_money(k.outstanding, currency),
         f"{format_money(k.overdue, currency)} ya vencido", HIBISCUS if k.overdue else None),
        ("Cobrado este mes", format_money(k.collected_month, currency),
         "pagos recibidos en el mes", None),
        ("Apartamentos", str(k.apartments),
         f"{k.occupied} ocupados, {k.available} disponibles"
         + (f", {k.maintenance} en mantenimiento" if k.maintenance else ""), None),
        ("Residentes", str(k.residents), "registrados y activos", None),
    ]
    with ui.element("div").classes("w-full grid grid-cols-2 lg:grid-cols-4 gap-px rounded-[14px] "
                                   "overflow-hidden").style(f"background:{LINE};border:1px solid {LINE}"):
        for label, value, note, color in items:
            with ui.column().classes("bg-white p-5 gap-1"):
                ui.label(label).classes("text-sm muted")
                ui.label(value).classes("text-lg sm:text-2xl font-bold num tracking-tight "
                                        "whitespace-nowrap") \
                    .style(f"color:{color}" if color else "")
                ui.label(note).classes("text-xs muted num")


def _history_chart(d: Dashboard, currency: str) -> None:
    with ui.column().classes("panel w-full p-6 gap-2"):
        ui.label("Facturado y cobrado, últimos 12 meses").classes("text-lg font-semibold")
        ui.label("Lo cobrado incluye pagos atrasados de meses anteriores.").classes("text-sm muted")
        to_units = [round(x / 100) for x in d.billed_series]
        collected = [round(x / 100) for x in d.collected_series]
        ui.echart({
            "textStyle": {"fontFamily": "Hanken Grotesk"},
            "grid": {"left": 8, "right": 8, "top": 36, "bottom": 8, "containLabel": True},
            "legend": {"top": 0, "right": 0, "itemWidth": 10, "itemHeight": 10, "icon": "roundRect",
                       "textStyle": {"color": MUTED}},
            "tooltip": {"trigger": "axis"},
            "xAxis": {"type": "category", "data": d.months, "axisTick": {"show": False},
                      "axisLine": {"lineStyle": {"color": LINE}}, "axisLabel": {"color": MUTED}},
            "yAxis": {"type": "value", "splitLine": {"lineStyle": {"color": "#EDF1F0"}},
                      "axisLabel": {"color": MUTED}},
            "series": [
                {"name": "Facturado", "type": "bar", "data": to_units, "barMaxWidth": 26,
                 "itemStyle": {"color": "#CFE3DE", "borderRadius": [4, 4, 0, 0]}},
                {"name": "Cobrado", "type": "line", "data": collected, "smooth": False,
                 "symbol": "circle", "symbolSize": 6, "lineStyle": {"width": 2.5, "color": PALM},
                 "itemStyle": {"color": PALM}},
            ],
        }).classes("w-full h-72")
        ui.label(f"Importes en {currency}.").classes("text-xs muted")


def _activity(d: Dashboard, currency: str) -> None:
    with ui.element("div").classes("w-full grid md:grid-cols-3 gap-6"):
        _activity_list("Últimos pagos", d.recent_payments, currency, PALM,
                       "Aún no hay pagos registrados.")
        _activity_list("Cuotas emitidas", d.recent_invoices, currency, MANGO,
                       "Aún no hay cuotas emitidas.")
        _activity_list("Residentes nuevos", d.recent_residents, currency, MUTED,
                       "Aún no hay residentes.")


def _activity_list(title: str, items: list[Activity], currency: str, color: str, empty: str) -> None:
    with ui.column().classes("panel p-5 gap-3 min-w-0"):
        ui.label(title).classes("font-semibold")
        if not items:
            ui.label(empty).classes("text-sm muted")
        for a in items:
            with ui.row().classes("w-full items-center gap-3 no-wrap"):
                ui.icon(a.icon, size="18px").style(f"color:{color}")
                with ui.column().classes("gap-0 grow min-w-0 overflow-hidden"):
                    ui.label(a.title).classes("text-sm font-medium truncate")
                    ui.label(a.detail).classes("text-xs muted truncate")
                with ui.column().classes("gap-0 items-end shrink-0"):
                    if a.amount is not None:
                        ui.label(format_money_short(a.amount, currency)).classes("text-sm num font-medium")
                    ui.label(format_date(a.when)).classes("text-xs muted num")


def _empty_residentials() -> None:
    with ui.column().classes("panel w-full p-10 items-start gap-3"):
        ui.label("Todavía no tienes acceso a ningún residencial.").classes("text-lg font-semibold")
        ui.label("Un administrador debe darte acceso, o crea uno si tienes permiso.").classes("muted")


def _empty_apartments() -> None:
    with ui.column().classes("panel w-full p-10 items-start gap-3"):
        ui.label("Este residencial aún no tiene apartamentos.").classes("text-lg font-semibold")
        ui.label(
            "Crea los edificios y apartamentos en Apartamentos, o cárgalos todos de una vez "
            "con «Importar desde Excel»."
        ).classes("muted max-w-[60ch]")
        with ui.row().classes("gap-2"):
            ui.button("Ir a Apartamentos", icon="apartment",
                      on_click=lambda: ui.navigate.to("/apartamentos")).props("unelevated")
            ui.button("Importar desde Excel", icon="upload_file",
                      on_click=lambda: ui.navigate.to("/importar")).props("flat")
