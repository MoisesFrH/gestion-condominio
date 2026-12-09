"""Apartamentos: lista con filtros, edificios y ficha de cada apartamento."""

from __future__ import annotations

import uuid
from datetime import date

from nicegui import ui

from app.auth.service import AuthContext
from app.db.enums import ApartmentStatus, InvoiceStatus
from app.db.models import Apartment, Building, Residential
from app.db.session import tenant_session
from app.lib.dates import add_months, first_of_month, format_date, month_label, today_in
from app.lib.money import format_money, to_cents
from app.modules.ledger.service import (
    INVOICE_STATUS_LABELS,
    MOVEMENT_LABELS,
    Statement,
    build_statement,
)
from app.modules.property.service import (
    APARTMENT_STATUS_LABELS,
    ApartmentData,
    ApartmentFilters,
    BuildingData,
    FeeChange,
    PropertyError,
    can_delete_apartment,
    current_fee,
    delete_apartment,
    delete_building,
    fee_history,
    floors_in_use,
    list_apartments,
    list_buildings,
    save_apartment,
    save_building,
    set_monthly_fee,
    stop_monthly_fee,
)
from app.modules.residents.service import (
    RELATION_LABELS,
    LinkData,
    LinkView,
    ResidentData,
    ResidentError,
    display_phone,
    end_link,
    link_resident,
    links,
    resident_options,
    save_resident,
    update_link,
)
from app.ui.components import (
    PAYMENT_STATES,
    back_link,
    badge,
    balance_label,
    confirm,
    date_field,
    dialog_actions,
    dialog_card,
    empty_state,
    error_label,
    info_row,
    parse_date,
    section_header,
)
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import HIBISCUS, MANGO, MUTED, PALM

STATUS_COLORS = {
    ApartmentStatus.OCCUPIED: PALM,
    ApartmentStatus.AVAILABLE: MUTED,
    ApartmentStatus.MAINTENANCE: MANGO,
}
INVOICE_COLORS = {
    InvoiceStatus.PENDING: MANGO, InvoiceStatus.PARTIALLY_PAID: MANGO, InvoiceStatus.PAID: PALM,
    InvoiceStatus.OVERDUE: HIBISCUS, InvoiceStatus.VOID: MUTED,
}


def status_badge(status: ApartmentStatus) -> None:
    badge(APARTMENT_STATUS_LABELS[status], STATUS_COLORS[status])


# ═══ Lista ══════════════════════════════════════════════════════════════


@ui.page("/apartamentos")
async def apartments_page() -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Apartamentos", "/apartamentos"):
        if not require(ctx, "apartments.read") or ctx.active is None:
            return
        res = ctx.active
        can_write = ctx.can("apartments.write")
        async with tenant_session(res.id) as s:
            buildings = await list_buildings(s, res.id)
            floors = await floors_in_use(s, res.id)

        with page_header("Apartamentos", "Busca por número o por nombre de residente."):
            if can_write:
                with ui.row().classes("gap-2"):
                    if ctx.can("residents.write"):
                        ui.button("Importar desde Excel", icon="upload_file",
                                  on_click=lambda: ui.navigate.to("/importar")).props("flat").mark("go-import")
                    ui.button("Edificios", icon="domain",
                              on_click=lambda: buildings_dialog(ctx)).props("flat").mark("buildings")
                    ui.button("Nuevo apartamento", icon="add",
                              on_click=lambda: apartment_dialog(ctx, None, buildings)) \
                        .props("unelevated").mark("new-apartment")

        if not buildings:
            with ui.column().classes("panel w-full p-8 gap-3 items-start"):
                ui.label("Empieza creando los edificios o torres del residencial.").classes("font-semibold")
                ui.label("Después podrás añadir los apartamentos de cada uno.").classes("muted")
                if can_write:
                    with ui.row().classes("gap-2"):
                        ui.button("Crear edificio", icon="add", on_click=lambda: buildings_dialog(ctx)) \
                            .props("unelevated").mark("first-building")
                        if ctx.can("residents.write"):
                            ui.button("Importar desde Excel", icon="upload_file",
                                      on_click=lambda: ui.navigate.to("/importar")).props("flat")
            return

        filters = ApartmentFilters()
        @ui.refreshable
        async def table_area() -> None:
            async with tenant_session(res.id) as s:
                rows = await list_apartments(s, res.id, filters, today_in(res.timezone))
            if not rows:
                empty_state("No hay apartamentos con estos filtros.",
                            "Cambia o quita algún filtro." if any(vars(filters).values())
                            else "Añade el primero con «Nuevo apartamento».")
                return
            ui.label(f"{len(rows)} apartamento{'s' if len(rows) != 1 else ''}").classes("text-sm muted")
            table = ui.table(
                rows=[{
                    "id": str(r.id), "number": r.number, "building": r.building,
                    "floor": r.floor if r.floor is not None else "—",
                    "status": APARTMENT_STATUS_LABELS[r.status], "status_color": STATUS_COLORS[r.status],
                    "residents": ", ".join(r.residents) or "—",
                    "fee": format_money(r.fee_cents, res.currency) if r.fee_cents else "—",
                    "balance": r.balance_cents,
                    "balance_text": (format_money(r.balance_cents, res.currency) if r.balance_cents > 0
                                     else f"{format_money(-r.balance_cents, res.currency)} a favor"
                                     if r.balance_cents < 0 else "—"),
                    "pay": PAYMENT_STATES[r.payment_state][0], "pay_color": PAYMENT_STATES[r.payment_state][1],
                } for r in rows],
                columns=[
                    {"name": "number", "label": "Apto.", "field": "number", "align": "left", "sortable": True},
                    {"name": "building", "label": "Torre", "field": "building", "align": "left", "sortable": True},
                    {"name": "floor", "label": "Piso", "field": "floor", "align": "left", "sortable": True},
                    {"name": "status", "label": "Estado", "field": "status", "align": "left"},
                    {"name": "residents", "label": "Residentes", "field": "residents", "align": "left"},
                    {"name": "fee", "label": "Cuota", "field": "fee", "align": "right"},
                    {"name": "balance", "label": "Saldo", "field": "balance", "align": "right", "sortable": True},
                    {"name": "pay", "label": "Pagos", "field": "pay", "align": "left"},
                ],
                row_key="id",
                pagination={"rowsPerPage": 25, "sortBy": None},
            ).classes("panel-flat w-full").props("flat")
            table.add_slot("body-cell-number", """
                <q-td :props="props"><a :href="'/apartamentos/' + props.row.id"
                   class="font-semibold no-underline" style="color:var(--ink)">{{ props.value }}</a></q-td>""")
            badge_slot = """
                <q-td :props="props"><span class="text-xs font-semibold px-2 py-0.5 rounded-md"
                  :style="{color: props.row.%s, background: 'color-mix(in srgb, ' + props.row.%s + ' 12%%, white)'}">
                  {{ props.value }}</span></q-td>"""
            table.add_slot("body-cell-status", badge_slot % ("status_color", "status_color"))
            table.add_slot("body-cell-pay", badge_slot % ("pay_color", "pay_color"))
            table.add_slot("body-cell-residents", """
                <q-td :props="props"><div class="truncate max-w-[260px]">{{ props.value }}</div></q-td>""")
            table.add_slot("body-cell-balance", f"""
                <q-td :props="props" class="num">
                  <span :style="{{color: props.row.balance > 0 ? '{HIBISCUS}' : props.row.balance < 0 ? '{PALM}' : '{MUTED}',
                                 fontWeight: props.row.balance ? 600 : 400}}">{{{{ props.row.balance_text }}}}</span>
                </q-td>""")
            table.on("rowClick", lambda e: ui.navigate.to(f"/apartamentos/{e.args[1]['id']}"))
            table.classes("cursor-pointer")

        with ui.row().classes("w-full gap-3 items-center flex-wrap"):
            ui.input(placeholder="Buscar apartamento o residente", on_change=lambda: table_area.refresh()) \
                .props("dense outlined clearable debounce=300").classes("w-72") \
                .bind_value(filters, "search").mark("apt-search")
            ui.select({b.id.hex: b.name for b in buildings}, label="Edificio", clearable=True,
                      on_change=lambda: table_area.refresh()).props("dense outlined") \
                .classes("w-40").bind_value(filters, "building_id")
            ui.select({f: f"Piso {f}" for f in floors}, label="Piso", clearable=True,
                      on_change=lambda: table_area.refresh()).props("dense outlined") \
                .classes("w-32").bind_value(filters, "floor")
            ui.select({s.value: APARTMENT_STATUS_LABELS[s] for s in ApartmentStatus}, label="Estado",
                      clearable=True, on_change=lambda: table_area.refresh()).props("dense outlined") \
                .classes("w-40").bind_value(filters, "status")
            ui.select({k: v[0] for k, v in PAYMENT_STATES.items()}, label="Pagos", clearable=True,
                      on_change=lambda: table_area.refresh()).props("dense outlined") \
                .classes("w-44").bind_value(filters, "payment")

        await table_area()


# ═══ Edificios ══════════════════════════════════════════════════════════


async def buildings_dialog(ctx: AuthContext) -> None:
    res = ctx.active
    dialog, card = dialog_card("Edificios", "620px")
    with card:
        ui.label("Torres, bloques o edificios del residencial.").classes("muted -mt-3")

        @ui.refreshable
        async def listing() -> None:
            async with tenant_session(res.id) as s:
                items = await list_buildings(s, res.id)
            if not items:
                ui.label("Aún no hay edificios.").classes("text-sm muted")
            for b in items:
                with ui.row().classes("w-full items-center gap-3 py-2 no-wrap") \
                        .style("border-bottom:1px solid var(--line)"):
                    ui.label(b.code).classes("w-14 font-bold num")
                    with ui.column().classes("gap-0 grow"):
                        ui.label(b.name)
                        if b.floors:
                            ui.label(f"{b.floors} pisos").classes("text-xs muted")
                    ui.button(icon="edit", on_click=lambda b=b: edit(b)).props("flat round dense")
                    ui.button(icon="delete_outline", on_click=lambda b=b: remove(b)) \
                        .props("flat round dense color=negative")

        form = BuildingData()
        editing: dict[str, uuid.UUID | None] = {"id": None}

        def edit(b: Building) -> None:
            form.code, form.name, form.floors, form.notes = b.code, b.name, b.floors, b.notes
            editing["id"] = b.id
            save_btn.text = "Guardar cambios"

        def remove(b: Building) -> None:
            async def go() -> None:
                async with tenant_session(res.id) as s:
                    await delete_building(s, residential_id=res.id, actor_id=ctx.user.id, building_id=b.id)
                ui.notify("Edificio eliminado")
                await listing.refresh()
            confirm(f"Eliminar {b.name}", "Esta acción no se puede deshacer.", "Eliminar", go, danger=True)

        async def save() -> None:
            error.set_text("")
            try:
                async with tenant_session(res.id) as s:
                    await save_building(s, residential_id=res.id, actor_id=ctx.user.id, data=form,
                                        building_id=editing["id"])
            except PropertyError as e:
                error.set_text(str(e))
                return
            ui.notify("Edificio guardado", type="positive")
            form.code, form.name, form.floors, form.notes = "", "", None, None
            editing["id"] = None
            save_btn.text = "Añadir edificio"
            await listing.refresh()

        with ui.column().classes("w-full gap-0"):
            await listing()
        with ui.row().classes("w-full gap-3 items-start no-wrap"):
            ui.input("Código", placeholder="A").bind_value(form, "code").classes("w-24").mark("building-code")
            ui.input("Nombre", placeholder="Torre A").bind_value(form, "name").classes("grow")
            ui.number("Pisos", min=1, max=200, precision=0).bind_value(
                form, "floors", forward=lambda v: int(v) if v else None).classes("w-24")
        error = error_label()
        with ui.row().classes("w-full justify-end gap-2"):
            ui.button("Cerrar", on_click=lambda: (dialog.close(), ui.navigate.reload())).props("flat")
            save_btn = ui.button("Añadir edificio", on_click=save).props("unelevated").mark("building-save")
    dialog.open()


# ═══ Alta y edición de apartamento ══════════════════════════════════════


def apartment_dialog(ctx: AuthContext, apt: Apartment | None, buildings: list[Building]) -> None:
    res = ctx.active
    data = ApartmentData(
        building_id=apt.building_id.hex if apt else (buildings[0].id.hex if len(buildings) == 1 else None),
        number=apt.number if apt else "", floor=apt.floor if apt else None,
        area_sqm=float(apt.area_sqm) if apt and apt.area_sqm else None,
        status=(apt.status if apt else ApartmentStatus.AVAILABLE).value,
        joined_at=apt.joined_at if apt else None, notes=apt.notes if apt else None,
    )
    dialog, card = dialog_card(f"Editar {apt.number}" if apt else "Nuevo apartamento")
    with card:
        with ui.element("div").classes("w-full grid sm:grid-cols-2 gap-x-4 gap-y-2"):
            ui.select({b.id.hex: b.name for b in buildings}, label="Edificio").bind_value(data, "building_id") \
                .mark("apt-building")
            ui.input("Número", placeholder="A-101").bind_value(data, "number").mark("apt-number")
            ui.number("Piso", precision=0).bind_value(data, "floor", forward=lambda v: int(v) if v is not None else None)
            ui.number("Metros cuadrados (opcional)", min=0, precision=2).bind_value(data, "area_sqm")
            ui.select({s.value: APARTMENT_STATUS_LABELS[s] for s in ApartmentStatus}, label="Estado") \
                .bind_value(data, "status")
            joined = date_field("Fecha de incorporación", data.joined_at)
            ui.textarea("Observaciones").bind_value(data, "notes").classes("sm:col-span-2").props("autogrow")
        error = error_label()

        async def save() -> None:
            error.set_text("")
            try:
                data.joined_at = parse_date(joined.value)
                async with tenant_session(res.id) as s:
                    saved = await save_apartment(s, residential_id=res.id, actor_id=ctx.user.id, data=data,
                                                 apartment_id=apt.id if apt else None)
            except (PropertyError, ValueError) as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.notify("Apartamento guardado", type="positive")
            ui.navigate.to(f"/apartamentos/{saved.id}") if apt is None else ui.navigate.reload()

        dialog_actions(dialog, "Guardar", save, "apt-save")
    dialog.open()


# ═══ Ficha del apartamento ══════════════════════════════════════════════


@ui.page("/apartamentos/{apartment_id}")
async def apartment_detail_page(apartment_id: str) -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Apartamento", "/apartamentos"):
        if not require(ctx, "apartments.read") or ctx.active is None:
            return
        res = ctx.active
        today = today_in(res.timezone)
        try:
            apt_uuid = uuid.UUID(apartment_id)
        except ValueError:
            apt_uuid = None
        async with tenant_session(res.id) as s:
            apt = await s.get(Apartment, apt_uuid) if apt_uuid else None
            if apt is None or apt.residential_id != res.id:
                back_link("Apartamentos", "/apartamentos")
                empty_state("Este apartamento no existe en el residencial seleccionado.")
                return
            building = await s.get(Building, apt.building_id)
            buildings = await list_buildings(s, res.id)
            people = await links(s, res.id, apartment_id=apt.id)
            fees = await fee_history(s, apt.id)
            statement = await build_statement(s, res.id, [apt.id], today)
            deletable = await can_delete_apartment(s, apt.id)

        can_write = ctx.can("apartments.write")
        can_people = ctx.can("residents.write")
        can_money = ctx.can("invoices.read") or ctx.can("payments.read")

        back_link("Apartamentos", "/apartamentos")
        with page_header(f"Apartamento {apt.number}",
                         f"{building.name}, piso {apt.floor}" if apt.floor is not None else building.name):
            with ui.row().classes("items-center gap-2"):
                status_badge(apt.status)
                if ctx.can("payments.create"):
                    from app.pages.billing_page import payment_dialog
                    ui.button("Registrar pago", icon="payments",
                              on_click=lambda: payment_dialog(ctx, apt.id)).props("unelevated").mark("apt-pay")
                if ctx.can("inbox.reply"):
                    ui.button("WhatsApp", icon="chat",
                              on_click=lambda: ui.navigate.to(f"/whatsapp/nuevo?apartamento={apt.id.hex}")) \
                        .props("flat")
                if can_write:
                    ui.button("Editar", icon="edit", on_click=lambda: apartment_dialog(ctx, apt, buildings)) \
                        .props("flat").mark("apt-edit")
                    if deletable:
                        async def remove() -> None:
                            async with tenant_session(res.id) as s:
                                await delete_apartment(s, residential_id=res.id, actor_id=ctx.user.id,
                                                       apartment_id=apt.id)
                            ui.navigate.to("/apartamentos")
                        ui.button(icon="delete_outline",
                                  on_click=lambda: confirm(f"Eliminar {apt.number}",
                                                           "Solo es posible porque no tiene cuotas ni pagos.",
                                                           "Eliminar", remove, danger=True)) \
                            .props("flat round color=negative").tooltip("Eliminar apartamento")

        if can_money:
            _statement_summary(statement, res, today)

        with ui.element("div").classes("w-full grid lg:grid-cols-[1fr_1.35fr] gap-6 items-start"):
            with ui.column().classes("gap-6 min-w-0"):
                _details_panel(apt, building)
                _fee_panel(ctx, apt, fees, today, can_write)
                from app.pages.gas_page import apartment_gas_panel

                await apartment_gas_panel(ctx, apt.id)
            _residents_panel(ctx, apt, people, today, can_people)

        if can_money:
            _statement_tabs(statement, res)


def _statement_summary(st: Statement, res: Residential, today: date) -> None:
    cur = res.currency
    overdue_note = (f"{st.overdue_count} cuota{'s' if st.overdue_count != 1 else ''} sin pagar"
                    if st.overdue_count else "Nada vencido")
    items = [
        ("Facturado", format_money(st.billed_cents, cur), "Total de cuotas emitidas", None),
        ("Pagado", format_money(st.paid_cents, cur), "Total de pagos recibidos", None),
        ("Vencido", format_money(st.overdue_cents, cur), overdue_note, HIBISCUS if st.overdue_cents else None),
        ("Próximo vencimiento", format_date(st.next_due.due_date) if st.next_due else "—",
         format_money(st.next_due.open_cents, cur) if st.next_due else "Nada pendiente", None),
    ]
    with ui.element("div").classes("w-full grid grid-cols-2 lg:grid-cols-5 gap-px rounded-[14px] overflow-hidden") \
            .style("background:var(--line);border:1px solid var(--line)"):
        with ui.column().classes("bg-white p-4 gap-1 min-w-0"):
            ui.label("Saldo").classes("text-sm muted")
            balance_label(st.balance_cents, cur, size="text-lg sm:text-xl").mark("apt-balance")
            ui.label("Cuotas emitidas menos pagos").classes("text-xs muted")
        for n, (label, value, note, color) in enumerate(items):
            last = " col-span-2 lg:col-span-1" if n == len(items) - 1 else ""
            with ui.column().classes(f"bg-white p-4 gap-1 min-w-0{last}"):
                ui.label(label).classes("text-sm muted")
                ui.label(value).classes("text-lg sm:text-xl font-semibold num whitespace-nowrap") \
                    .style(f"color:{color}" if color else "")
                ui.label(note).classes("text-xs muted num")


def _details_panel(apt: Apartment, building: Building) -> None:
    with ui.column().classes("panel w-full p-5 gap-2"):
        ui.label("Datos").classes("text-base font-semibold")
        info_row("Edificio", building.name)
        info_row("Piso", str(apt.floor) if apt.floor is not None else None)
        info_row("Superficie", f"{apt.area_sqm:g} m²" if apt.area_sqm else None)
        info_row("Estado", APARTMENT_STATUS_LABELS[apt.status])
        info_row("En el residencial desde", format_date(apt.joined_at))
        if apt.notes:
            ui.label(apt.notes).classes("text-sm pt-2 whitespace-pre-line")


def _fee_panel(ctx: AuthContext, apt: Apartment, fees, today: date, can_write: bool) -> None:
    res = ctx.active
    current = current_fee(fees, today)
    upcoming = [f for f in fees if f.is_active and f.effective_from > first_of_month(today)]
    with ui.column().classes("panel w-full p-5 gap-3"):
        with section_header("Cuota mensual", "Se genera automáticamente cada mes."):
            if can_write:
                ui.button("Cambiar" if current or upcoming else "Configurar",
                          on_click=lambda: fee_dialog(ctx, apt, current or (upcoming[0] if upcoming else None), today)) \
                    .props("flat dense").mark("fee-edit")
        if current:
            ui.label(format_money(current.amount_cents, res.currency)).classes("text-2xl font-bold num") \
                .mark("fee-amount")
            ui.label(f"{current.concept}. Vence el día {current.due_day} de cada mes.").classes("text-sm muted")
        elif not upcoming:
            empty_state("Este apartamento no tiene cuota configurada.",
                        "Mientras no la tenga, no se le generarán cuotas.")
        for f in upcoming:
            ui.label(f"A partir de {month_label(f.effective_from)}: "
                     f"{format_money(f.amount_cents, res.currency)} (día {f.due_day})").classes("text-sm") \
                .style(f"color:{MANGO}")
        past = [f for f in fees if f.is_active and f is not current and f not in upcoming]
        if past:
            with ui.expansion("Historial de cuotas").classes("w-full text-sm").props("dense"):
                for f in past:
                    until = f" a {month_label(f.effective_to)}" if f.effective_to else ""
                    ui.label(f"{month_label(f.effective_from)}{until}: {format_money(f.amount_cents, res.currency)}") \
                        .classes("text-sm muted num")
        if current and can_write:
            async def stop() -> None:
                async with tenant_session(res.id) as s:
                    await stop_monthly_fee(s, residential_id=res.id, actor_id=ctx.user.id,
                                           apartment_id=apt.id, last_month=today)
                ui.notify("No se generarán más cuotas a partir del próximo mes")
                ui.navigate.reload()
            ui.button("Dejar de facturar", on_click=lambda: confirm(
                "Dejar de facturar este apartamento",
                f"Se mantendrá la cuota de {month_label(first_of_month(today))} y no se generarán más a partir "
                "del mes siguiente. Las cuotas ya emitidas no cambian.", "Dejar de facturar", stop)) \
                .props("flat dense color=grey-8").classes("self-start")


def fee_dialog(ctx: AuthContext, apt: Apartment, base, today: date) -> None:
    res = ctx.active
    this_month = first_of_month(today)
    months = {add_months(this_month, i).isoformat(): month_label(add_months(this_month, i))
              for i in range(-3, 13)}
    state = {
        "amount": f"{base.amount_cents / 100:.2f}" if base else "",
        "due_day": base.due_day if base else res.default_due_day,
        "from": this_month.isoformat() if not base else add_months(this_month, 1).isoformat(),
        "concept": base.concept if base else "Cuota de mantenimiento",
    }
    dialog, card = dialog_card(f"Cuota mensual de {apt.number}", "480px")
    with card:
        ui.label("Las cuotas ya emitidas no cambian. El nuevo importe se aplica desde el mes que elijas.") \
            .classes("text-sm muted -mt-2")
        ui.input(f"Importe ({res.currency})", placeholder="3500.00").bind_value(state, "amount") \
            .props("inputmode=decimal").classes("w-full").mark("fee-amount-input")
        with ui.row().classes("w-full gap-3 no-wrap"):
            ui.number("Día de vencimiento", min=1, max=28, precision=0).bind_value(state, "due_day") \
                .classes("w-40")
            ui.select(months, label="Desde").bind_value(state, "from").classes("grow").mark("fee-from")
        ui.input("Concepto").bind_value(state, "concept").classes("w-full")
        error = error_label()

        async def save() -> None:
            try:
                cents = to_cents(state["amount"] or "")
                async with tenant_session(res.id) as s:
                    await set_monthly_fee(s, residential_id=res.id, actor_id=ctx.user.id, apartment_id=apt.id,
                                          change=FeeChange(cents, int(state["due_day"] or 0),
                                                           date.fromisoformat(state["from"]), state["concept"]))
            except (PropertyError, ValueError) as e:
                error.set_text(str(e) if not str(e).startswith("Importe no válido") else
                               "Escribe el importe con números, por ejemplo 3500 o 3500.50.")
                return
            dialog.close()
            ui.notify("Cuota guardada", type="positive")
            ui.navigate.reload()

        dialog_actions(dialog, "Guardar cuota", save, "fee-save")
    dialog.open()


# ─── residentes del apartamento ─────────────────────────────────────────


def _residents_panel(ctx: AuthContext, apt: Apartment, people: list[LinkView], today: date,
                     can_write: bool) -> None:
    current = [p for p in people if p.end_date is None]
    past = [p for p in people if p.end_date is not None]
    with ui.column().classes("panel w-full p-5 gap-3 min-w-0"):
        with section_header("Residentes y contactos",
                            "Quién vive aquí y qué puede consultar cada uno."):
            if can_write:
                ui.button("Añadir", icon="person_add", on_click=lambda: add_resident_dialog(ctx, apt, today)) \
                    .props("flat dense").mark("add-resident")
        if not current:
            empty_state("Nadie vinculado a este apartamento.",
                        "Añade al propietario, al inquilino o a los familiares autorizados.")
        for p in current:
            _person_row(ctx, p, today, can_write)
        if past:
            with ui.expansion(f"Residentes anteriores ({len(past)})").classes("w-full text-sm").props("dense"):
                for p in past:
                    with ui.row().classes("w-full justify-between py-1 text-sm no-wrap"):
                        ui.link(p.resident, f"/residentes/{p.resident_id}").classes("no-underline")
                        ui.label(f"{RELATION_LABELS[p.relation]}, {format_date(p.start_date)} a "
                                 f"{format_date(p.end_date)}").classes("muted num")


def _person_row(ctx: AuthContext, p: LinkView, today: date, can_write: bool) -> None:
    with ui.row().classes("w-full items-start gap-3 py-3 no-wrap").style("border-top:1px solid var(--line)"):
        with ui.column().classes("gap-1 grow min-w-0"):
            with ui.row().classes("items-center gap-2"):
                ui.link(p.resident, f"/residentes/{p.resident_id}").classes("font-semibold no-underline") \
                    .style("color:var(--ink)")
                badge(RELATION_LABELS[p.relation], PALM if p.relation.value == "owner" else MUTED)
            ui.label(display_phone(p.phone)).classes("text-sm muted num")
            with ui.row().classes("gap-x-4 gap-y-1 text-xs flex-wrap"):
                for on, text in [(p.is_primary_contact, "Contacto principal"),
                                 (p.is_billing_responsible, "Responsable de pago"),
                                 (p.can_view_financials, "Puede consultar sus finanzas"),
                                 (p.receives_communications, "Recibe avisos")]:
                    if on:
                        with ui.row().classes("items-center gap-1"):
                            ui.icon("check", size="14px").style(f"color:{PALM}")
                            ui.label(text)
        if can_write:
            with ui.button(icon="more_vert").props("flat round dense"):
                with ui.menu():
                    ui.menu_item("Cambiar permisos", on_click=lambda: link_dialog(ctx, p))
                    async def leave() -> None:
                        async with tenant_session(ctx.active.id) as s:
                            await end_link(s, residential_id=ctx.active.id, actor_id=ctx.user.id,
                                           link_id=p.id, today=today)
                        ui.notify(f"{p.resident} ya no figura en {p.apartment}")
                        ui.navigate.reload()
                    ui.menu_item("Ya no vive aquí", on_click=lambda: confirm(
                        f"{p.resident} deja {p.apartment}",
                        "Se guardará en el historial con la fecha de hoy. Sus datos y pagos anteriores se conservan.",
                        "Confirmar", leave))


def _link_fields(data: LinkData) -> None:
    ui.select({r.value: RELATION_LABELS[r] for r in RELATION_LABELS}, label="Relación con el apartamento") \
        .bind_value(data, "relation").classes("w-full").mark("link-relation")
    with ui.column().classes("gap-0"):
        ui.checkbox("Contacto principal").bind_value(data, "is_primary_contact")
        ui.checkbox("Responsable de pago").bind_value(data, "is_billing_responsible").mark("link-billing")
        ui.checkbox("Puede consultar saldos y cuotas (chatbot y portal)") \
            .bind_value(data, "can_view_financials").mark("link-financials")
        ui.checkbox("Recibe avisos y recordatorios").bind_value(data, "receives_communications")
    ui.label("Solo puede haber un responsable de pago por apartamento; al marcar uno, se desmarca el anterior. "
             "El responsable de pago siempre puede consultar sus finanzas.").classes("text-xs muted")


def link_dialog(ctx: AuthContext, p: LinkView) -> None:
    data = LinkData(p.relation.value, p.is_primary_contact, p.is_billing_responsible, p.can_view_financials,
                    p.receives_communications)
    dialog, card = dialog_card(f"{p.resident} en {p.apartment}", "480px")
    with card:
        _link_fields(data)
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(ctx.active.id) as s:
                    await update_link(s, residential_id=ctx.active.id, actor_id=ctx.user.id, link_id=p.id, data=data)
            except ResidentError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.navigate.reload()

        dialog_actions(dialog, "Guardar", save, "link-save")
    dialog.open()


async def add_resident_dialog(ctx: AuthContext, apt: Apartment, today: date) -> None:
    res = ctx.active
    async with tenant_session(res.id) as s:
        options = await resident_options(s, res.id)
        is_first = not await links(s, res.id, apartment_id=apt.id, include_past=False)
    link = LinkData(is_primary_contact=is_first, is_billing_responsible=is_first,
                    can_view_financials=is_first)
    person = ResidentData(whatsapp_opt_in=True)
    mode = {"value": "new" if not options else "existing", "resident": None}

    dialog, card = dialog_card(f"Añadir residente a {apt.number}", "600px")
    with card:
        if options:
            ui.toggle({"existing": "Ya registrado", "new": "Persona nueva"}).bind_value(mode, "value") \
                .props("no-caps unelevated toggle-color=primary").mark("add-mode")
        with ui.column().classes("w-full gap-2").bind_visibility_from(mode, "value", value="existing"):
            ui.select(options, label="Residente", with_input=True).bind_value(mode, "resident") \
                .classes("w-full").mark("add-existing")
        with ui.element("div").classes("w-full grid sm:grid-cols-2 gap-x-4 gap-y-2") \
                .bind_visibility_from(mode, "value", value="new"):
            _person_fields(person)
        ui.separator()
        _link_fields(link)
        error = error_label()

        async def save() -> None:
            error.set_text("")
            try:
                async with tenant_session(res.id) as s:
                    if mode["value"] == "new":
                        r = await save_resident(s, residential_id=res.id, actor_id=ctx.user.id, data=person)
                        rid = r.id
                    else:
                        if not mode["resident"]:
                            raise ResidentError("Elige un residente de la lista.")
                        rid = uuid.UUID(mode["resident"])
                    await link_resident(s, residential_id=res.id, actor_id=ctx.user.id, apartment_id=apt.id,
                                        resident_id=rid, data=link, today=today)
            except ResidentError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.notify("Residente añadido", type="positive")
            ui.navigate.reload()

        dialog_actions(dialog, "Añadir", save, "add-save")
    dialog.open()


def _person_fields(person: ResidentData, *, show_document: bool = True) -> None:
    """Campos de datos personales (compartidos con la ficha del residente)."""
    ui.input("Nombre completo").bind_value(person, "full_name").classes("sm:col-span-2").mark("person-name")
    ui.input("Teléfono", placeholder="809 555 0100").bind_value(person, "phone") \
        .props("inputmode=tel").mark("person-phone")
    ui.input("Email").bind_value(person, "email").props("inputmode=email").mark("person-email")
    with ui.column().classes("sm:col-span-2 gap-1"):
        ui.checkbox("El WhatsApp es el mismo número").bind_value(person, "same_whatsapp")
        ui.input("Número de WhatsApp").bind_value(person, "whatsapp_phone").props("inputmode=tel") \
            .classes("w-full").bind_visibility_from(person, "same_whatsapp", backward=lambda v: not v)
    if show_document:
        ui.input("Documento de identidad (opcional)").bind_value(person, "document_id")
    with ui.column().classes("sm:col-span-2 gap-0"):
        ui.label("Autoriza recibir").classes("text-sm muted pt-1")
        ui.checkbox("Mensajes de WhatsApp (recordatorios y avisos)").bind_value(person, "whatsapp_opt_in")
        ui.checkbox("Emails").bind_value(person, "email_opt_in")
        ui.checkbox("Avisos generales no relacionados con pagos").bind_value(person, "marketing_opt_in")


# ─── estado de cuenta ───────────────────────────────────────────────────


def _statement_tabs(st: Statement, res: Residential) -> None:
    with ui.column().classes("panel w-full p-5 gap-2"):
        ui.label("Estado de cuenta").classes("text-base font-semibold")
        with ui.tabs().props("dense no-caps align=left active-color=primary indicator-color=primary") \
                .classes("text-[--muted]") as tabs:
            t_inv = ui.tab("Cuotas")
            t_pay = ui.tab("Pagos")
            t_mov = ui.tab("Movimientos")
        with ui.tab_panels(tabs, value=t_inv).classes("w-full bg-transparent"):
            with ui.tab_panel(t_inv).classes("p-0"):
                if not st.invoices:
                    empty_state("Aún no hay cuotas emitidas para este apartamento.")
                else:
                    t = ui.table(rows=[{
                        "id": str(i.id), "number": i.number, "concept": i.concept,
                        "due": format_date(i.due_date), "amount": format_money(i.amount_cents, res.currency),
                        "paid": format_money(i.paid_cents, res.currency),
                        "open": format_money(i.open_cents, res.currency) if i.open_cents else "—",
                        "status": "Vencida" if i.overdue else INVOICE_STATUS_LABELS[i.status],
                        "color": HIBISCUS if i.overdue else INVOICE_COLORS[i.status],
                    } for i in st.invoices], columns=[
                        {"name": "number", "label": "Nº", "field": "number", "align": "left"},
                        {"name": "concept", "label": "Concepto", "field": "concept", "align": "left"},
                        {"name": "due", "label": "Vence", "field": "due", "align": "left"},
                        {"name": "amount", "label": "Importe", "field": "amount", "align": "right"},
                        {"name": "paid", "label": "Pagado", "field": "paid", "align": "right"},
                        {"name": "open", "label": "Pendiente", "field": "open", "align": "right"},
                        {"name": "status", "label": "Estado", "field": "status", "align": "left"},
                    ], row_key="id", pagination=12).classes("w-full").props("flat dense")
                    t.add_slot("body-cell-status", """
                        <q-td :props="props"><span class="text-xs font-semibold px-2 py-0.5 rounded-md"
                          :style="{color: props.row.color, background: 'color-mix(in srgb, ' + props.row.color + ' 12%, white)'}">
                          {{ props.value }}</span></q-td>""")
            with ui.tab_panel(t_pay).classes("p-0"):
                if not st.payments:
                    empty_state("Aún no hay pagos registrados.")
                else:
                    ui.table(rows=[{
                        "id": str(p.id), "date": format_date(p.paid_at), "method": p.method,
                        "ref": p.reference or "—",
                        "amount": format_money(p.amount_cents, res.currency) + (" (revertido)" if p.reversed else ""),
                    } for p in st.payments], columns=[
                        {"name": "date", "label": "Fecha", "field": "date", "align": "left"},
                        {"name": "method", "label": "Método", "field": "method", "align": "left"},
                        {"name": "ref", "label": "Referencia", "field": "ref", "align": "left"},
                        {"name": "amount", "label": "Importe", "field": "amount", "align": "right"},
                    ], row_key="id", pagination=12).classes("w-full").props("flat dense")
            with ui.tab_panel(t_mov).classes("p-0"):
                if not st.movements:
                    empty_state("Sin movimientos.")
                else:
                    ui.label("Cada cuota suma al saldo y cada pago resta. El saldo de la derecha es el acumulado.") \
                        .classes("text-xs muted pb-1")
                    ui.table(rows=[{
                        "i": n, "date": format_date(m.occurred_at), "type": MOVEMENT_LABELS[m.type],
                        "desc": m.description,
                        "charge": format_money(m.amount_cents, res.currency) if m.amount_cents > 0 else "",
                        "credit": format_money(-m.amount_cents, res.currency) if m.amount_cents < 0 else "",
                        "running": format_money(m.running_cents, res.currency),
                    } for n, m in enumerate(st.movements)], columns=[
                        {"name": "date", "label": "Fecha", "field": "date", "align": "left"},
                        {"name": "desc", "label": "Concepto", "field": "desc", "align": "left"},
                        {"name": "charge", "label": "Cargo", "field": "charge", "align": "right"},
                        {"name": "credit", "label": "Abono", "field": "credit", "align": "right"},
                        {"name": "running", "label": "Saldo", "field": "running", "align": "right"},
                    ], row_key="i", pagination=15).classes("w-full").props("flat dense")

