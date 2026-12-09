"""Cuotas y pagos: emitir cuotas, registrar pagos, revertir, anular y morosidad."""

from __future__ import annotations

import uuid
from datetime import date, timedelta

from nicegui import ui
from sqlalchemy import select

from app.auth.service import AuthContext
from app.db.enums import ApartmentStatus, InvoiceStatus
from app.db.models import Apartment, Building, PaymentMethod
from app.db.session import tenant_session
from app.lib.dates import add_months, first_of_month, format_date, month_label, today_in
from app.lib.money import format_money, to_cents
from app.modules.billing.service import (
    BillingError,
    create_manual_invoices,
    generate_month,
    preview_month,
    void_invoice,
)
from app.modules.ledger.service import (
    AGING_BUCKETS,
    INVOICE_STATUS_LABELS,
    DelinquencyFilters,
    InvoiceFilters,
    PaymentFilters,
    delinquency,
    list_invoices,
    list_payments,
)
from app.modules.payments.service import (
    PaymentError,
    PaymentRequest,
    apartment_credit_cents,
    attach_receipt,
    open_invoices,
    read_receipt,
    record_payment,
    reverse_payment,
)
from app.modules.property.service import list_buildings
from app.modules.residents.service import display_phone, links
from app.ui.components import (
    date_field,
    dialog_actions,
    dialog_card,
    empty_state,
    error_label,
    parse_date,
)
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import HIBISCUS, MANGO, MUTED, PALM

INVOICE_FILTER_OPTIONS = {
    "open": "Con saldo pendiente", "pending": "Pendientes (sin vencer)", "partially_paid": "Pago parcial",
    "overdue": "Vencidas", "paid": "Pagadas", "void": "Anuladas",
}
INVOICE_COLORS = {
    InvoiceStatus.PENDING: MANGO, InvoiceStatus.PARTIALLY_PAID: MANGO, InvoiceStatus.PAID: PALM,
    InvoiceStatus.OVERDUE: HIBISCUS, InvoiceStatus.VOID: MUTED,
}
BADGE_SLOT = """
    <q-td :props="props"><span class="text-xs font-semibold px-2 py-0.5 rounded-md whitespace-nowrap"
      :style="{color: props.row.color, background: 'color-mix(in srgb, ' + props.row.color + ' 12%, white)'}">
      {{ props.value }}</span></q-td>"""


@ui.page("/cuotas")
async def billing_page(tab: str = "cuotas") -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Cuotas y pagos", "/cuotas"):
        if not require(ctx, "invoices.read") or ctx.active is None:
            return
        res = ctx.active
        today = today_in(res.timezone)
        with page_header("Cuotas y pagos", "Emite cuotas, registra pagos y sigue la morosidad."):
            with ui.row().classes("gap-2"):
                if ctx.can("invoices.write"):
                    ui.button("Cuota puntual", icon="add_card", on_click=lambda: manual_invoice_dialog(ctx)) \
                        .props("flat").mark("manual-invoice")
                    ui.button("Generar cuotas", icon="event_repeat", on_click=lambda: generate_dialog(ctx)) \
                        .props("flat").mark("generate")
                if ctx.can("payments.create"):
                    ui.button("Conciliar estado de cuenta", icon="account_balance",
                              on_click=lambda: ui.navigate.to("/cuotas/conciliacion")).props("flat").mark("bank-open")
                    ui.button("Registrar pago", icon="payments", on_click=lambda: payment_dialog(ctx)) \
                        .props("unelevated").mark("new-payment")

        with ui.tabs(value={"pagos": "Pagos", "morosidad": "Morosidad"}.get(tab, "Cuotas")) \
                .props("dense no-caps align=left active-color=primary indicator-color=primary") as tabs:
            t_inv, t_pay, t_del = ui.tab("Cuotas"), ui.tab("Pagos"), ui.tab("Morosidad")
        with ui.tab_panels(tabs, value=tabs.value).classes("w-full bg-transparent").props("keep-alive"):
            with ui.tab_panel(t_inv).classes("p-0 gap-4"):
                await _invoices_tab(ctx, today)
            with ui.tab_panel(t_pay).classes("p-0 gap-4"):
                await _payments_tab(ctx, today)
            with ui.tab_panel(t_del).classes("p-0 gap-4"):
                await _delinquency_tab(ctx, today)


# ═══ Cuotas ═════════════════════════════════════════════════════════════


def _month_options(today: date, back: int = 18, ahead: int = 2) -> dict[str, str]:
    m = first_of_month(today)
    return {add_months(m, i).isoformat(): month_label(add_months(m, i)).capitalize() for i in range(ahead, -back - 1, -1)}


async def _invoices_tab(ctx: AuthContext, today: date) -> None:
    res = ctx.active
    async with tenant_session(res.id) as s:
        buildings = await list_buildings(s, res.id)
    state = {"period": first_of_month(today).isoformat(), "status": None, "building": None, "search": ""}

    @ui.refreshable
    async def area() -> None:
        f = InvoiceFilters(date.fromisoformat(state["period"]) if state["period"] else None,
                           state["status"], state["building"], state["search"] or "")
        async with tenant_session(res.id) as s:
            rows = await list_invoices(s, res.id, f, today)
        live = [r for r in rows if r.status != InvoiceStatus.VOID]
        total = sum(r.amount_cents for r in live)
        paid = sum(r.paid_cents for r in live)
        with ui.row().classes("gap-6 text-sm flex-wrap"):
            ui.label(f"{len(rows)} cuota{'s' if len(rows) != 1 else ''}").classes("muted")
            ui.label(f"Importe: {format_money(total, res.currency)}").classes("num")
            ui.label(f"Cobrado: {format_money(paid, res.currency)}").classes("num").style(f"color:{PALM}")
            ui.label(f"Pendiente: {format_money(total - paid, res.currency)}").classes("num") \
                .style(f"color:{HIBISCUS}" if total - paid else "")
        if not rows:
            empty_state("No hay cuotas con estos filtros.",
                        "Para emitir las del mes usa «Generar cuotas»." if state["period"] else None)
            return
        table = ui.table(rows=[{
            "id": str(r.id), "apt": r.apartment, "number": r.number, "concept": r.concept,
            "due": format_date(r.due_date), "amount": format_money(r.amount_cents, res.currency),
            "open": format_money(r.open_cents, res.currency) if r.open_cents else "—",
            "status": "Vencida" if r.overdue else INVOICE_STATUS_LABELS[r.status],
            "color": HIBISCUS if r.overdue else INVOICE_COLORS[r.status],
            "can_void": r.status != InvoiceStatus.VOID and r.paid_cents == 0,
        } for r in rows], columns=[
            {"name": "apt", "label": "Apto.", "field": "apt", "align": "left", "sortable": True},
            {"name": "number", "label": "Nº", "field": "number", "align": "left"},
            {"name": "concept", "label": "Concepto", "field": "concept", "align": "left"},
            {"name": "due", "label": "Vence", "field": "due", "align": "left"},
            {"name": "amount", "label": "Importe", "field": "amount", "align": "right"},
            {"name": "open", "label": "Pendiente", "field": "open", "align": "right"},
            {"name": "status", "label": "Estado", "field": "status", "align": "left"},
            {"name": "actions", "label": "", "field": "id", "align": "right"},
        ], row_key="id", pagination={"rowsPerPage": 25}).classes("panel-flat w-full").props("flat")
        table.add_slot("body-cell-status", BADGE_SLOT)
        table.add_slot("body-cell-concept",
                       '<q-td :props="props"><div class="truncate max-w-[280px]">{{ props.value }}</div></q-td>')
        if ctx.can("invoices.void"):
            table.add_slot("body-cell-actions", """
                <q-td :props="props" class="text-right">
                  <q-btn v-if="props.row.can_void" flat dense no-caps size="sm" color="grey-8" label="Anular"
                         @click="$parent.$emit('void', props.row)" />
                </q-td>""")
            table.on("void", lambda e: void_dialog(ctx, e.args, today, area.refresh))

    with ui.row().classes("w-full gap-3 items-center flex-wrap"):
        # Valor inicial con value= (no con bind_value): así no se dispara un refresco mientras carga.
        ui.select(_month_options(today), label="Mes", clearable=True, value=state["period"],
                  on_change=lambda e: (state.update(period=e.value), area.refresh())) \
            .props("dense outlined").classes("w-48").mark("invoice-month")
        ui.select(INVOICE_FILTER_OPTIONS, label="Estado", clearable=True, on_change=lambda: area.refresh()) \
            .bind_value(state, "status").props("dense outlined").classes("w-52").mark("invoice-status")
        if len(buildings) > 1:
            ui.select({b.id.hex: b.name for b in buildings}, label="Edificio", clearable=True,
                      on_change=lambda: area.refresh()).bind_value(state, "building") \
                .props("dense outlined").classes("w-40")
        ui.input(placeholder="Apartamento, número o concepto", on_change=lambda: area.refresh()) \
            .bind_value(state, "search").props("dense outlined clearable debounce=300").classes("w-64")
    await area()


def void_dialog(ctx: AuthContext, row: dict, today: date, after) -> None:
    res = ctx.active
    state = {"reason": ""}
    dialog, card = dialog_card(f"Anular la cuota {row['number']}", "460px")
    with card:
        ui.label(f"{row['apt']}: {row['concept']}, {row['amount']}.").classes("muted -mt-2")
        ui.label("La cuota no se borra: queda como «anulada» y su importe se descuenta del saldo del "
                 "apartamento.").classes("text-sm")
        ui.textarea("Motivo").bind_value(state, "reason").classes("w-full").props("autogrow").mark("void-reason")
        error = error_label()

        async def go() -> None:
            try:
                async with tenant_session(res.id) as s:
                    await void_invoice(s, residential_id=res.id, actor_id=ctx.user.id,
                                       invoice_id=uuid.UUID(row["id"]), reason=state["reason"], today=today)
            except BillingError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.notify("Cuota anulada")
            await after()

        with ui.row().classes("w-full justify-end gap-2"):
            ui.button("Cancelar", on_click=dialog.close).props("flat")
            ui.button("Anular cuota", on_click=go).props("unelevated color=negative").mark("void-confirm")
    dialog.open()


async def generate_dialog(ctx: AuthContext) -> None:
    res = ctx.active
    today = today_in(res.timezone)
    months = _month_options(today, back=6, ahead=1)
    state = {"period": first_of_month(today).isoformat(), "can": False}
    dialog, card = dialog_card("Generar cuotas del mes", "520px")
    with card:
        ui.label("Crea la cuota de cada apartamento con cuota mensual configurada. Si ya se generaron, "
                 "no se duplican.").classes("text-sm muted -mt-2")

        @ui.refreshable
        async def preview() -> None:
            async with tenant_session(res.id) as s:
                p = await preview_month(s, residential_id=res.id, period=date.fromisoformat(state["period"]))
            state["can"] = bool(p.to_create)
            if p.to_create:
                n = len(p.to_create)
                ui.label(f"Se crear{'án' if n != 1 else 'á'} {n} cuota{'s' if n != 1 else ''} por "
                         f"{format_money(p.total_cents, res.currency)}.") \
                    .classes("font-semibold").mark("generate-summary")
                ui.label(", ".join(n for n, _ in p.to_create)).classes("text-xs muted")
            else:
                ui.label("No hay cuotas nuevas que generar para este mes.").classes("font-semibold")
            if p.already:
                ui.label(f"{p.already} ya estaban generadas y no se tocan.").classes("text-sm muted")
            if p.without_fee:
                ui.label(f"Ocupados sin cuota configurada (no se les generará): {', '.join(p.without_fee)}") \
                    .classes("text-sm").style(f"color:{MANGO}")

        ui.select(months, label="Mes", value=state["period"],
                  on_change=lambda e: (state.update(period=e.value), preview.refresh())).classes("w-full")
        with ui.column().classes("w-full gap-1"):
            await preview()
        error = error_label()

        async def go() -> None:
            try:
                async with tenant_session(res.id) as s:
                    r = await generate_month(s, residential_id=res.id, period=date.fromisoformat(state["period"]),
                                             actor_user_id=ctx.user.id, issue_date=today)
            except BillingError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.notify(f"{r.created} cuota{'s' if r.created != 1 else ''} generada{'s' if r.created != 1 else ''}",
                      type="positive")
            ui.navigate.reload()

        with ui.row().classes("w-full justify-end gap-2"):
            ui.button("Cancelar", on_click=dialog.close).props("flat")
            ui.button("Generar", on_click=go).props("unelevated").mark("generate-confirm") \
                .bind_enabled_from(state, "can")
    dialog.open()


async def manual_invoice_dialog(ctx: AuthContext) -> None:
    res = ctx.active
    today = today_in(res.timezone)
    async with tenant_session(res.id) as s:
        apts = (await s.scalars(select(Apartment).where(Apartment.residential_id == res.id)
                                .order_by(Apartment.number))).all()
    options = {a.id.hex: a.number for a in apts}
    occupied = [a.id.hex for a in apts if a.status == ApartmentStatus.OCCUPIED]
    state = {"apartments": [], "concept": "", "amount": "", "due": (today + timedelta(days=15)).isoformat()}
    dialog, card = dialog_card("Cuota puntual", "560px")
    with card:
        ui.label("Para cargos que no son la cuota mensual: derramas, reparaciones, multas…").classes("text-sm muted -mt-2")
        sel = ui.select(options, label="Apartamentos", multiple=True, with_input=True) \
            .bind_value(state, "apartments").classes("w-full").props("use-chips").mark("manual-apartments")
        ui.button(f"Todos los ocupados ({len(occupied)})", on_click=lambda: sel.set_value(list(occupied))) \
            .props("flat dense").classes("self-start -mt-2")
        ui.input("Concepto", placeholder="Derrama pintura de fachada").bind_value(state, "concept") \
            .classes("w-full").mark("manual-concept")
        with ui.row().classes("w-full gap-3 no-wrap"):
            ui.input(f"Importe por apartamento ({res.currency})").bind_value(state, "amount") \
                .props("inputmode=decimal").classes("grow").mark("manual-amount")
            due = date_field("Vence", date.fromisoformat(state["due"]))
        error = error_label()

        async def go() -> None:
            try:
                cents = to_cents(state["amount"] or "")
                async with tenant_session(res.id) as s:
                    n = await create_manual_invoices(
                        s, residential_id=res.id, actor_id=ctx.user.id,
                        apartment_ids=[uuid.UUID(x) for x in state["apartments"] or []], concept=state["concept"],
                        amount_cents=cents, due_date=parse_date(due.value) or today, today=today)
            except (BillingError, ValueError) as e:
                error.set_text(str(e) if "Importe no válido" not in str(e) else "Escribe un importe válido, por ejemplo 1500.")
                return
            dialog.close()
            ui.notify(f"{n} cuota{'s' if n != 1 else ''} emitida{'s' if n != 1 else ''}", type="positive")
            ui.navigate.reload()

        dialog_actions(dialog, "Emitir", go, "manual-save")
    dialog.open()


# ═══ Pagos ══════════════════════════════════════════════════════════════


async def _payments_tab(ctx: AuthContext, today: date) -> None:
    res = ctx.active
    if not ctx.can("payments.read"):
        empty_state("No tienes permiso para ver los pagos.")
        return
    async with tenant_session(res.id) as s:
        methods = (await s.scalars(select(PaymentMethod).where(PaymentMethod.residential_id == res.id)
                                   .order_by(PaymentMethod.sort_order))).all()
    state = {"from": add_months(first_of_month(today), -2).isoformat(), "to": today.isoformat(),
             "method": None, "search": ""}

    @ui.refreshable
    async def area() -> None:
        try:
            f = PaymentFilters(parse_date(state["from"]), parse_date(state["to"]), state["method"], state["search"] or "")
        except ValueError as e:
            ui.label(str(e)).style(f"color:{HIBISCUS}")
            return
        async with tenant_session(res.id) as s:
            rows = await list_payments(s, res.id, f)
        ok = [r for r in rows if not r.reversed]
        with ui.row().classes("gap-6 text-sm"):
            ui.label(f"{len(ok)} pago{'s' if len(ok) != 1 else ''}").classes("muted")
            ui.label(f"Total cobrado: {format_money(sum(r.amount_cents for r in ok), res.currency)}") \
                .classes("num font-semibold").style(f"color:{PALM}")
            if len(rows) > len(ok):
                ui.label(f"{len(rows) - len(ok)} revertido(s)").classes("muted")
        if not rows:
            empty_state("No hay pagos en estas fechas.")
            return
        by_id = {str(r.id): r for r in rows}
        table = ui.table(rows=[{
            "id": str(r.id), "date": format_date(r.paid_at), "apt": r.apartment, "payer": r.payer or "—",
            "method": r.method, "ref": r.reference or "—",
            "amount": format_money(r.amount_cents, res.currency),
            "status": "Revertido" if r.reversed else
                      ("Aplicado" if r.allocated_cents >= r.amount_cents else
                       f"{format_money(r.amount_cents - r.allocated_cents, res.currency)} a favor"),
            "color": MUTED if r.reversed else (PALM if r.allocated_cents >= r.amount_cents else MANGO),
            "receipt": bool(r.receipt_document_id), "reversed": r.reversed,
        } for r in rows], columns=[
            {"name": "date", "label": "Fecha", "field": "date", "align": "left"},
            {"name": "apt", "label": "Apto.", "field": "apt", "align": "left", "sortable": True},
            {"name": "payer", "label": "Pagó", "field": "payer", "align": "left"},
            {"name": "method", "label": "Método", "field": "method", "align": "left"},
            {"name": "ref", "label": "Referencia", "field": "ref", "align": "left"},
            {"name": "amount", "label": "Importe", "field": "amount", "align": "right"},
            {"name": "status", "label": "Estado", "field": "status", "align": "left"},
            {"name": "actions", "label": "", "field": "id", "align": "right"},
        ], row_key="id", pagination={"rowsPerPage": 25}).classes("panel-flat w-full").props("flat")
        table.add_slot("body-cell-status", BADGE_SLOT)
        can_rev = "true" if ctx.can("payments.reverse") else "false"
        table.add_slot("body-cell-actions", f"""
            <q-td :props="props" class="text-right whitespace-nowrap">
              <q-btn v-if="props.row.receipt" flat dense round size="sm" icon="attach_file" color="grey-8"
                     @click="$parent.$emit('receipt', props.row.id)"><q-tooltip>Ver comprobante</q-tooltip></q-btn>
              <q-btn v-if="{can_rev} && !props.row.reversed" flat dense no-caps size="sm" color="grey-8"
                     label="Revertir" @click="$parent.$emit('reverse', props.row.id)" />
            </q-td>""")
        table.on("reverse", lambda e: reverse_dialog(ctx, by_id[e.args], today, area.refresh))
        table.on("receipt", lambda e: download_receipt(ctx, by_id[e.args].receipt_document_id))

    with ui.row().classes("w-full gap-3 items-center flex-wrap"):
        f_from = ui.date_input("Desde", value=state["from"], on_change=lambda e: (state.update({"from": e.value}), area.refresh()))
        f_to = ui.date_input("Hasta", value=state["to"], on_change=lambda e: (state.update({"to": e.value}), area.refresh()))
        for el in (f_from, f_to):
            el.props("dense outlined").classes("w-44")
        ui.select({m.id.hex: m.name for m in methods}, label="Método", clearable=True,
                  on_change=lambda: area.refresh()).bind_value(state, "method").props("dense outlined").classes("w-48")
        ui.input(placeholder="Apartamento, persona o referencia", on_change=lambda: area.refresh()) \
            .bind_value(state, "search").props("dense outlined clearable debounce=300").classes("w-64")
    await area()


async def download_receipt(ctx: AuthContext, document_id) -> None:
    async with tenant_session(ctx.active.id) as s:
        name, content = await read_receipt(s, ctx.active.id, document_id)
    ui.download.content(content, name)


def reverse_dialog(ctx: AuthContext, row, today: date, after) -> None:
    res = ctx.active
    state = {"reason": ""}
    dialog, card = dialog_card("Revertir pago", "460px")
    with card:
        ui.label(f"{row.apartment}: {format_money(row.amount_cents, res.currency)} del {format_date(row.paid_at)} "
                 f"({row.method}).").classes("muted -mt-2")
        ui.label("Úsalo si el pago no llegó a cobrarse o se registró por error. No se borra: queda como "
                 "«revertido» y las cuotas que cubría vuelven a quedar pendientes.").classes("text-sm")
        ui.textarea("Motivo", placeholder="Transferencia devuelta por el banco").bind_value(state, "reason") \
            .classes("w-full").props("autogrow").mark("reverse-reason")
        error = error_label()

        async def go() -> None:
            try:
                async with tenant_session(res.id) as s:
                    await reverse_payment(s, residential_id=res.id, actor_id=ctx.user.id, payment_id=row.id,
                                          reason=state["reason"], today=today)
            except PaymentError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.notify("Pago revertido")
            await after()

        with ui.row().classes("w-full justify-end gap-2"):
            ui.button("Cancelar", on_click=dialog.close).props("flat")
            ui.button("Revertir pago", on_click=go).props("unelevated color=negative").mark("reverse-confirm")
    dialog.open()


async def payment_dialog(ctx: AuthContext, apartment_id: uuid.UUID | None = None) -> None:
    """Registrar un pago. Se puede abrir desde «Cuotas y pagos» o desde la ficha de un apartamento."""
    res = ctx.active
    today = today_in(res.timezone)
    async with tenant_session(res.id) as s:
        apts = (await s.execute(select(Apartment.id, Apartment.number, Building.code)
                                .join(Building, Building.id == Apartment.building_id)
                                .where(Apartment.residential_id == res.id).order_by(Apartment.number))).all()
        methods = (await s.scalars(select(PaymentMethod).where(
            PaymentMethod.residential_id == res.id, PaymentMethod.is_active.is_(True))
            .order_by(PaymentMethod.sort_order))).all()
    state = {
        "apartment": apartment_id.hex if apartment_id else None, "amount": "", "date": today.isoformat(),
        "method": methods[0].id.hex if methods else None, "payer": None, "reference": "", "notes": "",
        "mode": "auto", "key": uuid.uuid4().hex,
    }
    manual: dict[str, str] = {}
    receipt: dict[str, object] = {}
    info: dict = {"open": [], "credit": 0}

    dialog, card = dialog_card("Registrar pago", "640px")
    with card:
        ui.select({a.hex: n for a, n, _ in apts}, label="Apartamento", with_input=True, value=state["apartment"],
                  on_change=lambda e: (state.update(apartment=e.value), details.refresh())).classes("w-full") \
            .mark("pay-apartment").set_enabled(apartment_id is None)
        with ui.element("div").classes("w-full grid sm:grid-cols-2 gap-x-4 gap-y-2"):
            ui.input(f"Importe recibido ({res.currency})", on_change=lambda: summary.refresh()) \
                .bind_value(state, "amount").props("inputmode=decimal").mark("pay-amount")
            pay_date = date_field("Fecha del pago", today)
            ui.select({m.id.hex: m.name for m in methods}, label="Método").bind_value(state, "method")
            ui.input("Referencia (opcional)", placeholder="Nº de transferencia").bind_value(state, "reference")

        @ui.refreshable
        async def details() -> None:
            info["open"], info["credit"], payers = [], 0, {}
            manual.clear()
            if state["apartment"]:
                apt_id = uuid.UUID(state["apartment"])
                async with tenant_session(res.id) as s:
                    info["open"] = await open_invoices(s, res.id, apt_id, today)
                    info["credit"] = await apartment_credit_cents(s, res.id, apt_id)
                    people = await links(s, res.id, apartment_id=apt_id, include_past=False)
                payers = {p.resident_id.hex: p.resident for p in people}
                billing = next((p for p in people if p.is_billing_responsible), None)
                state["payer"] = billing.resident_id.hex if billing else None
            if payers:
                ui.select(payers, label="Quién paga (opcional)", clearable=True).bind_value(state, "payer") \
                    .classes("w-full")
            if not state["apartment"]:
                return
            debt = sum(i.open_cents for i in info["open"])
            with ui.row().classes("w-full items-center justify-between"):
                ui.label(f"Pendiente: {format_money(debt, res.currency)}" if debt else "No tiene cuotas pendientes.") \
                    .classes("font-semibold num").style(f"color:{HIBISCUS}" if debt else "")
                if debt:
                    ui.button("Pagar todo", on_click=lambda: (state.update({"amount": f"{debt / 100:.2f}"}),
                                                            summary.refresh())).props("flat dense")
            if info["credit"]:
                ui.label(f"Ya tiene {format_money(info['credit'], res.currency)} a favor sin aplicar.").classes("text-sm") \
                    .style(f"color:{PALM}")
            if info["open"]:
                ui.toggle({"auto": "Aplicar a la más antigua", "manual": "Elegir cuotas"}, value=state["mode"],
                          on_change=lambda e: (state.update(mode=e.value), details_manual.refresh())) \
                    .props("no-caps unelevated toggle-color=primary dense").mark("pay-mode")
                await details_manual()

        @ui.refreshable
        async def details_manual() -> None:
            if state["mode"] != "manual":
                summary()
                return
            ui.label("Escribe cuánto aplicar a cada cuota. Lo que sobre quedará a favor.").classes("text-xs muted")
            for i in info["open"]:
                with ui.row().classes("w-full items-center gap-3 no-wrap"):
                    ui.label(i.concept).classes("grow text-sm truncate") \
                        .style(f"color:{HIBISCUS}" if i.overdue else "")
                    ui.label(format_money(i.open_cents, res.currency)).classes("text-sm num muted shrink-0")
                    manual[str(i.id)] = ""
                    ui.input(placeholder="0.00", on_change=lambda e, k=str(i.id): manual.__setitem__(k, e.value)) \
                        .props("dense outlined inputmode=decimal").classes("w-28").mark("pay-alloc")

        @ui.refreshable
        def summary() -> None:
            try:
                cents = to_cents(state["amount"]) if state["amount"] else 0
            except ValueError:
                return
            if not cents or state["mode"] != "auto" or not info["open"]:
                return
            left, covered = cents, []
            for i in info["open"]:
                if left <= 0:
                    break
                part = min(left, i.open_cents)
                covered.append(f"{i.concept}{'' if part == i.open_cents else ' (parcial)'}")
                left -= part
            ui.label("Se aplicará a: " + "; ".join(covered) + "."
                     + (f" Sobran {format_money(left, res.currency)}, que quedan a favor." if left else "")) \
                .classes("text-sm").mark("pay-summary")

        with ui.column().classes("w-full gap-2"):
            await details()

        ui.textarea("Observaciones (opcional)").bind_value(state, "notes").classes("w-full").props("autogrow rows=1")

        async def on_upload(e) -> None:
            receipt["name"], receipt["content"] = e.file.name, await e.file.read()
            ui.notify(f"Comprobante listo: {e.file.name}")

        ui.upload(label="Comprobante (opcional, PDF o imagen)", on_upload=on_upload, auto_upload=True,
                  max_files=1, max_file_size=10 * 1024 * 1024) \
            .props("accept='.pdf,image/*' flat bordered color=grey-2 text-color=grey-9") \
            .classes("w-full")
        error = error_label()

        async def save() -> None:
            error.set_text("")
            try:
                if not state["apartment"]:
                    raise PaymentError("Elige el apartamento.")
                cents = to_cents(state["amount"] or "")
                paid_at = parse_date(pay_date.value) or today
                if paid_at > today:
                    raise PaymentError("La fecha del pago no puede ser futura.")
                allocations = None
                if state["mode"] == "manual" and info["open"]:
                    allocations = [(uuid.UUID(k), to_cents(v)) for k, v in manual.items() if v and v.strip()]
                    allocations = [(k, v) for k, v in allocations if v > 0]
                    if not allocations:
                        raise PaymentError("Indica cuánto aplicar a cada cuota o elige «Aplicar a la más antigua».")
                async with tenant_session(res.id) as s:
                    p = await record_payment(s, PaymentRequest(
                        residential_id=res.id, apartment_id=uuid.UUID(state["apartment"]), amount_cents=cents,
                        paid_at=paid_at, payment_method_id=uuid.UUID(state["method"]),
                        idempotency_key=state["key"], resident_id=uuid.UUID(state["payer"]) if state["payer"] else None,
                        reference=state["reference"], notes=state["notes"], allocations=allocations,
                    ), actor_user_id=ctx.user.id, today=today)
                    if receipt:
                        await attach_receipt(s, residential_id=res.id, actor_id=ctx.user.id, payment_id=p.id,
                                             file_name=str(receipt["name"]), content=bytes(receipt["content"]))
            except (PaymentError, ValueError) as e:
                msg = str(e)
                error.set_text("Escribe un importe válido, por ejemplo 3500 o 3500.50." if "Importe no válido" in msg else msg)
                return
            dialog.close()
            ui.notify(f"Pago de {format_money(cents, res.currency)} registrado", type="positive")
            ui.navigate.reload()

        dialog_actions(dialog, "Registrar pago", save, "pay-save")
    dialog.open()


# ═══ Morosidad ══════════════════════════════════════════════════════════


async def _delinquency_tab(ctx: AuthContext, today: date) -> None:
    res = ctx.active
    async with tenant_session(res.id) as s:
        buildings = await list_buildings(s, res.id)
    state = {"building": None, "bucket": None, "min": ""}

    @ui.refreshable
    async def area() -> None:
        try:
            min_cents = to_cents(state["min"]) if state["min"] else 0
        except ValueError:
            min_cents = 0
        async with tenant_session(res.id) as s:
            rows = await delinquency(s, res.id, DelinquencyFilters(state["building"], state["bucket"], min_cents), today)
        total = sum(r.overdue_cents for r in rows)
        with ui.element("div").classes("w-full grid grid-cols-2 md:grid-cols-5 gap-px rounded-[14px] overflow-hidden") \
                .style("background:var(--line);border:1px solid var(--line)"):
            with ui.column().classes("bg-white p-4 gap-0 col-span-2 md:col-span-1"):
                ui.label("Total vencido").classes("text-sm muted")
                ui.label(format_money(total, res.currency)).classes("text-xl font-bold num").style(f"color:{HIBISCUS}")
                ui.label(f"{len(rows)} apartamento{'s' if len(rows) != 1 else ''}").classes("text-xs muted")
            for b in AGING_BUCKETS:
                part = [r for r in rows if r.bucket == b]
                with ui.column().classes("bg-white p-4 gap-0"):
                    ui.label(b).classes("text-sm muted")
                    ui.label(format_money(sum(r.overdue_cents for r in part), res.currency)).classes("text-lg font-semibold num")
                    ui.label(f"{len(part)} apto{'s' if len(part) != 1 else ''}.").classes("text-xs muted")
        if not rows:
            empty_state("No hay deuda vencida con estos filtros.")
            return
        table = ui.table(rows=[{
            "id": str(r.apartment_id), "apt": r.apartment, "who": r.responsible or "Sin responsable",
            "phone": display_phone(r.phone), "count": r.overdue_count,
            "overdue": format_money(r.overdue_cents, res.currency), "overdue_n": r.overdue_cents,
            "oldest": format_date(r.oldest_due), "days": r.days, "bucket": r.bucket,
            "color": HIBISCUS if r.days > 60 else MANGO, "resident": r.responsible_id.hex if r.responsible_id else "",
        } for r in rows], columns=[
            {"name": "apt", "label": "Apto.", "field": "apt", "align": "left", "sortable": True},
            {"name": "who", "label": "Responsable", "field": "who", "align": "left"},
            {"name": "phone", "label": "Teléfono", "field": "phone", "align": "left"},
            {"name": "count", "label": "Cuotas", "field": "count", "align": "right", "sortable": True},
            {"name": "overdue_n", "label": "Vencido", "field": "overdue_n", "align": "right", "sortable": True},
            {"name": "oldest", "label": "Desde", "field": "oldest", "align": "left"},
            {"name": "bucket", "label": "Antigüedad", "field": "bucket", "align": "left"},
            {"name": "actions", "label": "", "field": "id", "align": "right"},
        ], row_key="id", pagination={"rowsPerPage": 25, "sortBy": "overdue_n", "descending": True}) \
            .classes("panel-flat w-full").props("flat")
        table.add_slot("body-cell-overdue_n", f"""
            <q-td :props="props" class="num font-semibold" style="color:{HIBISCUS}">{{{{ props.row.overdue }}}}</q-td>""")
        table.add_slot("body-cell-bucket", BADGE_SLOT)
        table.add_slot("body-cell-apt", """
            <q-td :props="props"><a :href="'/apartamentos/' + props.row.id" class="font-semibold no-underline"
               style="color:var(--ink)">{{ props.value }}</a></q-td>""")
        if ctx.can("inbox.reply"):
            table.add_slot("body-cell-actions", """
                <q-td :props="props" class="text-right">
                  <q-btn v-if="props.row.resident" flat dense no-caps size="sm" color="primary" icon="chat"
                         label="Recordar" @click="$parent.$emit('remind', props.row.resident)" />
                </q-td>""")
            table.on("remind", lambda e: ui.navigate.to(f"/whatsapp/nuevo?residente={e.args}&plantilla=vencido"))

    with ui.row().classes("w-full gap-3 items-center flex-wrap"):
        if len(buildings) > 1:
            ui.select({b.id.hex: b.name for b in buildings}, label="Edificio", clearable=True,
                      on_change=lambda: area.refresh()).bind_value(state, "building").props("dense outlined").classes("w-40")
        ui.select(AGING_BUCKETS, label="Antigüedad", clearable=True, on_change=lambda: area.refresh()) \
            .bind_value(state, "bucket").props("dense outlined").classes("w-44")
        ui.input(f"Deuda mínima ({res.currency})", on_change=lambda: area.refresh()).bind_value(state, "min") \
            .props("dense outlined debounce=400 inputmode=decimal").classes("w-44")
        if ctx.can("campaigns.manage"):
            ui.button("Recordar a todos por WhatsApp", icon="campaign",
                      on_click=lambda: ui.navigate.to("/whatsapp/nuevo?audiencia=overdue&plantilla=vencido")) \
                .props("flat").mark("remind-all")
    await area()
