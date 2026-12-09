"""Gastos de la administración y caja chica."""

from __future__ import annotations

import uuid
from datetime import date, timedelta

from fastapi import Response
from nicegui import app, ui
from sqlalchemy import select

from app.auth.service import AuthContext, load_context
from app.db.models import ResidentialProject, SupportTicket
from app.db.session import platform_session, tenant_session
from app.lib import storage
from app.lib.dates import MONTHS_ES, format_date, today_in
from app.lib.money import format_money, to_cents
from app.modules.cases.service import case_code
from app.modules.expenses import service as exp
from app.modules.expenses.service import SOURCES, ExpenseData, ExpenseError, Receipt
from app.ui.components import (
    badge,
    date_field,
    dialog_actions,
    dialog_card,
    empty_state,
    error_label,
    parse_date,
)
from app.ui.context import RESIDENTIAL_KEY, TOKEN_KEY, page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import HIBISCUS, LINE, MANGO, MUTED, PALM

SOURCE_COLORS = {"petty_cash": MANGO, "bank": PALM, "other": MUTED}


def month_label(d: date) -> str:
    return f"{MONTHS_ES[d.month - 1]} {d.year}"


def recent_months(today: date, n: int = 12) -> list[date]:
    out, d = [], today.replace(day=1)
    for _ in range(n):
        out.append(d)
        d = (d - timedelta(days=1)).replace(day=1)
    return out


def _cents(text: str | None) -> int | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return to_cents(text)
    except ValueError:
        return None


# ═══ Registrar un gasto (también desde un caso o un proyecto) ═══════════


async def expense_dialog(ctx: AuthContext, *, ticket_id: uuid.UUID | None = None,
                         project_id: uuid.UUID | None = None, on_saved=None) -> None:
    res = ctx.active
    cfg = exp.expense_config(res)
    today = today_in(res.timezone)
    async with tenant_session(res.id) as s:
        balance = await exp.petty_cash_balance(s, res.id)
        tickets = {t.id.hex: f"{case_code(t.number)} · {t.category_name or t.subject}"
                   for t in (await s.scalars(select(SupportTicket).where(
                       SupportTicket.residential_id == res.id, SupportTicket.number > 0)
                       .order_by(SupportTicket.number.desc()).limit(200))).all()}
        projects = {p.id.hex: p.name for p in (await s.scalars(select(ResidentialProject)
                    .where(ResidentialProject.residential_id == res.id)
                    .order_by(ResidentialProject.name))).all()}
    state = {"description": "", "category": None, "supplier": "", "amount": "", "source": "bank",
             "ticket": ticket_id.hex if ticket_id else None, "project": project_id.hex if project_id else None,
             "file": None}
    with ui.context.client.content:
        dialog, card = dialog_card("Registrar gasto", "600px")
    with card:
        ui.input("¿Qué se compró o pagó?", placeholder="Pintura para el lobby").bind_value(state, "description") \
            .classes("w-full").mark("ex-description")
        with ui.element("div").classes("w-full grid sm:grid-cols-2 gap-x-4 gap-y-2"):
            ui.input("Monto", placeholder="4,500.00").bind_value(state, "amount") \
                .props(f'prefix="{res.currency}"').mark("ex-amount")
            day = date_field("Fecha", today, marker="ex-date")
            ui.select(cfg.categories, label="Categoría", with_input=True).bind_value(state, "category") \
                .mark("ex-category")
            ui.input("Suplidor (opcional)").bind_value(state, "supplier")
            ui.select(SOURCES, label="¿Cómo se pagó?").bind_value(state, "source").mark("ex-source")
            ui.label(f"Caja chica disponible: {format_money(balance, res.currency)}").classes("text-xs muted self-center")
            ui.select(tickets, label="Caso o tarea (opcional)", with_input=True, clearable=True) \
                .bind_value(state, "ticket")
            ui.select(projects, label="Proyecto (opcional)", with_input=True, clearable=True) \
                .bind_value(state, "project")

        async def on_file(e) -> None:
            state["file"] = Receipt(e.file.name, await e.file.read())
            file_label.set_text(f"Comprobante: {e.file.name}")

        ui.upload(label="Foto o PDF de la factura (opcional)", auto_upload=True, max_files=1, on_upload=on_file) \
            .props("accept='image/*,.pdf' flat bordered").classes("w-full sim-upload").mark("ex-receipt")
        file_label = ui.label("").classes("text-xs muted")
        error = error_label()

        async def save() -> None:
            amount = _cents(state["amount"])
            if amount is None:
                error.set_text("Escribe el monto (por ejemplo, 4,500.00).")
                return
            when = parse_date(day.value)
            if when is None:
                error.set_text("Elige la fecha.")
                return
            data = ExpenseData(spent_on=when, description=state["description"], category=state["category"] or "",
                               amount_cents=amount, supplier=state["supplier"], source=state["source"],
                               ticket_id=uuid.UUID(state["ticket"]) if state["ticket"] else None,
                               project_id=uuid.UUID(state["project"]) if state["project"] else None)
            try:
                async with tenant_session(res.id) as s:
                    await exp.create_expense(s, residential=res, actor_id=ctx.user.id, data=data, today=today,
                                             receipt=state["file"])
            except ExpenseError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.notify("Gasto registrado.", type="positive")
            if on_saved is not None:
                await on_saved()

        dialog_actions(dialog, "Registrar gasto", save, marker="ex-save")
    dialog.open()


async def void_dialog(ctx: AuthContext, expense_id: uuid.UUID, on_saved) -> None:
    res = ctx.active
    with ui.context.client.content:
        dialog, card = dialog_card("Anular gasto", "460px")
    with card:
        ui.label("El gasto no se borra: queda tachado con el motivo. Si se pagó con la caja chica, el dinero "
                 "vuelve a su saldo.").classes("text-sm muted")
        reason = ui.input("Motivo").classes("w-full").mark("ex-void-reason")
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(res.id) as s:
                    await exp.void_expense(s, residential_id=res.id, actor_id=ctx.user.id, expense_id=expense_id,
                                           reason=reason.value, today=today_in(res.timezone))
            except ExpenseError as e:
                error.set_text(str(e))
                return
            dialog.close()
            await on_saved()

        dialog_actions(dialog, "Anular", save, marker="ex-void-save")
    dialog.open()


def expense_row(ctx, res, r: exp.ExpenseRow, refresh, *, show_links: bool = True) -> None:
    e = r.expense
    voided = e.voided_at is not None
    with ui.row().classes("w-full items-center gap-3 px-3 py-3 no-wrap") \
            .style(f"border-top:1px solid {LINE}" + (";opacity:.55" if voided else "")).mark("expense-row"):
        ui.label(format_date(e.spent_on)).classes("text-sm num w-24 shrink-0")
        with ui.column().classes("gap-0 min-w-0 overflow-hidden").style("flex:1 1 0"):
            ui.label(e.description).classes("font-medium truncate w-full" + (" line-through" if voided else ""))
            bits = [e.category] + ([e.supplier] if e.supplier else [])
            if show_links and r.ticket_number:
                bits.append(case_code(r.ticket_number))
            if show_links and r.project_name:
                bits.append(r.project_name)
            if voided:
                bits.append(f"Anulado: {e.void_reason}")
            ui.label(" · ".join(bits)).classes("text-xs muted truncate w-full")
        with ui.element("div").classes("w-32 shrink-0 max-md:hidden"):
            badge(SOURCES.get(e.source, e.source), SOURCE_COLORS.get(e.source, MUTED))
        ui.label(format_money(e.amount_cents, res.currency)).classes("font-semibold num w-32 text-right shrink-0")
        with ui.row().classes("w-20 shrink-0 justify-end gap-0 no-wrap"):
            if e.receipt_document_id:
                with ui.link(target=f"/gastos/comprobante/{e.receipt_document_id}", new_tab=True):
                    ui.button(icon="receipt").props("flat round dense").tooltip("Ver comprobante")
            if ctx.can("expenses.manage") and not voided:
                async def do_void(eid=e.id) -> None:
                    await void_dialog(ctx, eid, refresh)
                ui.button(icon="block", on_click=do_void).props("flat round dense").tooltip("Anular") \
                    .mark("ex-void")


async def linked_expenses_panel(ctx: AuthContext, *, ticket_id: uuid.UUID | None = None,
                                project_id: uuid.UUID | None = None, budget_cents: int | None = None) -> None:
    """Gastos ligados a un caso o a un proyecto, con su total. Se usa en sus fichas."""
    if not ctx.can("expenses.read"):
        return
    res = ctx.active

    @ui.refreshable
    async def panel() -> None:
        async with tenant_session(res.id) as s:
            rows = await exp.list_expenses(s, res.id, ticket_id=ticket_id, project_id=project_id)
        total = sum(r.expense.amount_cents for r in rows if r.expense.voided_at is None)
        with ui.column().classes("panel w-full p-5 gap-2").mark("linked-expenses"):
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("Gastos").classes("text-base font-semibold")
                ui.label(format_money(total, res.currency)).classes("font-bold num").mark("linked-total")
            if budget_cents:
                pct = round(100 * total / budget_cents) if budget_cents else 0
                ui.label(f"{pct} % del presupuesto ({format_money(budget_cents, res.currency)})") \
                    .classes("text-xs muted").style(f"color:{HIBISCUS}" if total > budget_cents else "")
            for r in rows[:6]:
                e = r.expense
                with ui.row().classes("w-full justify-between gap-2 text-sm no-wrap"):
                    ui.label(e.description).classes("truncate" + (" line-through muted" if e.voided_at else ""))
                    ui.label(format_money(e.amount_cents, res.currency)).classes("num shrink-0")
            if len(rows) > 6:
                ui.label(f"Y {len(rows) - 6} más en Gastos.").classes("text-xs muted")
            if not rows:
                ui.label("Sin gastos registrados.").classes("text-sm muted")
            if ctx.can("expenses.manage"):
                async def add() -> None:
                    await expense_dialog(ctx, ticket_id=ticket_id, project_id=project_id, on_saved=panel.refresh)
                ui.button("Registrar gasto", icon="add", on_click=add).props("flat dense no-caps") \
                    .classes("self-start").mark("linked-add")

    await panel()


# ═══ Página ═════════════════════════════════════════════════════════════


@ui.page("/gastos")
async def expenses_page() -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Gastos", "/gastos"):
        if not require(ctx, "expenses.read") or ctx.active is None:
            return
        res = ctx.active
        today = today_in(res.timezone)
        months = recent_months(today)
        f = {"month": months[0].isoformat(), "category": None, "source": None, "search": ""}

        async def refresh_all() -> None:
            await tiles.refresh()
            await listing.refresh()
            await side.refresh()

        with page_header("Gastos", "Lo que gasta la administración, la caja chica y el informe mensual para "
                                   "los residentes."):
            with ui.row().classes("gap-2"):
                if ctx.can("reports.read"):
                    ui.button("Informe mensual", icon="summarize",
                              on_click=lambda: ui.navigate.to("/informe-mensual")).props("flat") \
                        .mark("open-monthly")
                if ctx.can("expenses.manage") and ctx.can("settings.manage"):
                    ui.button(icon="tune", on_click=lambda: config_dialog(ctx, refresh_all)).props("flat round") \
                        .tooltip("Categorías y fondo de caja chica")
                if ctx.can("expenses.manage"):
                    ui.button("Registrar gasto", icon="add",
                              on_click=lambda: expense_dialog(ctx, on_saved=refresh_all)).props("unelevated") \
                        .mark("new-expense")

        @ui.refreshable
        async def tiles() -> None:
            month = date.fromisoformat(f["month"])
            async with tenant_session(res.id) as s:
                t = await exp.month_totals(s, res.id, month)
                cash = await exp.petty_cash_balance(s, res.id)
            fund = exp.expense_config(res).petty_cash_fund_cents
            data = [
                (f"Gastado en {month_label(month)}", format_money(t.total_cents, res.currency),
                 f"{t.count} gasto{'s' if t.count != 1 else ''}"),
                ("Caja chica", format_money(cash, res.currency),
                 f"de un fondo de {format_money(fund, res.currency)}" if fund else "Sin fondo definido"),
                ("Mayor categoría", t.by_category[0][0] if t.by_category else "—",
                 format_money(t.by_category[0][1], res.currency) if t.by_category else "Sin gastos este mes"),
            ]
            with ui.element("div").classes("panel w-full grid grid-cols-1 sm:grid-cols-3 overflow-hidden"):
                for i, (label, value, hint) in enumerate(data):
                    with ui.column().classes("gap-1 p-5").style("border-left:1px solid var(--line)" if i else ""):
                        ui.label(label).classes("text-sm muted")
                        ui.label(value).classes(("text-[26px] leading-none" if i < 2 else "text-lg leading-tight")
                                                + " font-bold num").mark(f"ex-tile-{i}")
                        ui.label(hint).classes("text-xs muted")

        await tiles()

        with ui.element("div").classes("w-full grid gap-5 items-start lg:grid-cols-[1fr_340px]"):
            with ui.column().classes("gap-3 min-w-0"):
                cfg = exp.expense_config(res)
                with ui.row().classes("w-full gap-3 items-center flex-wrap"):
                    ui.select({m.isoformat(): month_label(m).capitalize() for m in months}, value=f["month"],
                              label="Mes", on_change=lambda e: (f.update(month=e.value), tiles.refresh(), listing.refresh(),
                                                   side.refresh())) \
                        .props("dense outlined").classes("w-48").mark("ex-month")
                    ui.select(cfg.categories, label="Categoría", clearable=True,
                              on_change=lambda e: (f.update(category=e.value), listing.refresh())) \
                        .props("dense outlined").classes("w-56")
                    ui.select(SOURCES, label="Pagado con", clearable=True,
                              on_change=lambda e: (f.update(source=e.value), listing.refresh())) \
                        .props("dense outlined").classes("w-48")
                    ui.input(placeholder="Buscar descripción o suplidor",
                             on_change=lambda e: (f.update(search=e.value or ""), listing.refresh())) \
                        .props("dense outlined clearable debounce=300").classes("w-64")

                @ui.refreshable
                async def listing() -> None:
                    async with tenant_session(res.id) as s:
                        rows = await exp.list_expenses(s, res.id, month=date.fromisoformat(f["month"]),
                                                       category=f["category"], source=f["source"],
                                                       search=f["search"])
                    if not rows:
                        empty_state("No hay gastos con estos filtros.",
                                    "Registra cada compra o pago con «Registrar gasto». Puedes adjuntar la foto "
                                    "de la factura y ligarlo a un caso o a un proyecto.")
                        return
                    with ui.column().classes("panel w-full p-2 gap-0 overflow-x-auto"):
                        for r in rows:
                            expense_row(ctx, res, r, refresh_all)

                await listing()

            @ui.refreshable
            async def side() -> None:
                month = date.fromisoformat(f["month"])
                async with tenant_session(res.id) as s:
                    t = await exp.month_totals(s, res.id, month)
                    cash = await exp.petty_cash_balance(s, res.id)
                    history = await exp.petty_cash_history(s, res.id, limit=8)
                with ui.column().classes("gap-5 w-full"):
                    with ui.column().classes("panel w-full p-5 gap-2"):
                        ui.label(f"Por categoría · {month_label(month)}").classes("text-base font-semibold")
                        if not t.by_category:
                            ui.label("Sin gastos este mes.").classes("text-sm muted")
                        top = t.by_category[0][1] if t.by_category else 1
                        for cat, total in t.by_category:
                            with ui.column().classes("w-full gap-1"):
                                with ui.row().classes("w-full justify-between text-sm no-wrap gap-2"):
                                    ui.label(cat).classes("truncate")
                                    ui.label(format_money(total, res.currency)).classes("num font-semibold shrink-0")
                                with ui.element("div").classes("w-full h-2 rounded-full overflow-hidden") \
                                        .style("background:color-mix(in srgb, #0E6B5C 12%, white)"):
                                    ui.element("div").classes("h-full rounded-full") \
                                        .style(f"width:{max(2, round(100 * total / top))}%;background:{PALM}")
                    with ui.column().classes("panel w-full p-5 gap-2").mark("petty-cash"):
                        with ui.row().classes("w-full items-end justify-between"):
                            ui.label("Caja chica").classes("text-base font-semibold")
                            ui.label(format_money(cash, res.currency)).classes("text-xl font-bold num") \
                                .mark("cash-balance")
                        fund = exp.expense_config(res).petty_cash_fund_cents
                        if fund:
                            ui.label(f"Fondo: {format_money(fund, res.currency)}. Para completarlo faltan "
                                     f"{format_money(max(0, fund - cash), res.currency)}.").classes("text-xs muted")
                        if ctx.can("expenses.manage"):
                            with ui.row().classes("gap-1"):
                                ui.button("Reponer", icon="add_card",
                                          on_click=lambda: cash_dialog(ctx, "replenish", refresh_all)) \
                                    .props("flat dense no-caps").mark("cash-replenish")
                                ui.button("Arqueo", icon="calculate",
                                          on_click=lambda: cash_dialog(ctx, "count", refresh_all)) \
                                    .props("flat dense no-caps").mark("cash-count")
                        for row in history:
                            m = row.movement
                            with ui.row().classes("w-full justify-between gap-2 text-sm no-wrap pt-1") \
                                    .style(f"border-top:1px solid {LINE}"):
                                with ui.column().classes("gap-0 min-w-0 overflow-hidden").style("flex:1 1 0"):
                                    ui.label(m.description).classes("truncate w-full")
                                    ui.label(f"{format_date(m.occurred_on)} · saldo "
                                             f"{format_money(row.balance_after, res.currency)}") \
                                        .classes("text-xs muted num")
                                ui.label(("+" if m.amount_cents > 0 else "−")
                                         + format_money(abs(m.amount_cents), res.currency)) \
                                    .classes("num shrink-0").style(f"color:{PALM if m.amount_cents > 0 else '#132925'}")

            await side()


async def cash_dialog(ctx: AuthContext, kind: str, on_saved) -> None:
    res = ctx.active
    today = today_in(res.timezone)
    title = "Reponer caja chica" if kind == "replenish" else "Arqueo de caja chica"
    async with tenant_session(res.id) as s:
        balance = await exp.petty_cash_balance(s, res.id)
    fund = exp.expense_config(res).petty_cash_fund_cents
    with ui.context.client.content:
        dialog, card = dialog_card(title, "460px")
    with card:
        if kind == "replenish":
            ui.label("Dinero que entra a la caja (por ejemplo, un cheque o retiro de la cuenta del residencial).") \
                .classes("text-sm muted")
            suggested = max(0, fund - balance) if fund else 0
            amount = ui.input("Monto", value=f"{suggested / 100:,.2f}" if suggested else "") \
                .props(f'prefix="{res.currency}"').classes("w-full").mark("cash-amount")
            note = ui.input("Nota (opcional)", placeholder="Cheque 001234").classes("w-full")
        else:
            ui.label(f"Según el sistema hay {format_money(balance, res.currency)}. Cuenta el efectivo y escribe "
                     "cuánto hay: si no cuadra, queda registrada la diferencia.").classes("text-sm muted")
            amount = ui.input("Efectivo contado").props(f'prefix="{res.currency}"').classes("w-full") \
                .mark("cash-amount")
            note = ui.input("Nota (opcional)").classes("w-full")
        error = error_label()

        async def save() -> None:
            cents = _cents(amount.value)
            if cents is None:
                error.set_text("Escribe el monto.")
                return
            try:
                async with tenant_session(res.id) as s:
                    if kind == "replenish":
                        await exp.replenish(s, residential_id=res.id, actor_id=ctx.user.id, amount_cents=cents,
                                            day=today, description=note.value)
                        msg = "Reposición registrada."
                    else:
                        diff = await exp.count_cash(s, residential_id=res.id, actor_id=ctx.user.id,
                                                    counted_cents=cents, day=today, note=note.value)
                        msg = "La caja cuadra." if not diff else (
                            f"Diferencia registrada: {'+' if diff > 0 else '−'}"
                            f"{format_money(abs(diff), res.currency)}.")
            except ExpenseError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.notify(msg, type="positive")
            await on_saved()

        dialog_actions(dialog, "Guardar", save, marker="cash-save")
    dialog.open()


async def config_dialog(ctx: AuthContext, on_saved) -> None:
    res = ctx.active
    cfg = exp.expense_config(res)
    with ui.context.client.content:
        dialog, card = dialog_card("Categorías y caja chica", "520px")
    with card:
        cats = ui.textarea("Categorías de gasto (una por línea)", value="\n".join(cfg.categories)) \
            .classes("w-full").props("autogrow").mark("cfg-categories")
        fund = ui.input("Fondo fijo de la caja chica",
                        value=f"{cfg.petty_cash_fund_cents / 100:,.2f}" if cfg.petty_cash_fund_cents else "") \
            .props(f'prefix="{res.currency}"').classes("w-full").mark("cfg-fund")
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(res.id) as s:
                    await exp.save_expense_config(s, residential=res, actor_id=ctx.user.id,
                                                  categories=(cats.value or "").splitlines(),
                                                  fund_cents=_cents(fund.value) or 0)
            except ExpenseError as e:
                error.set_text(str(e))
                return
            dialog.close()
            await on_saved()

        dialog_actions(dialog, "Guardar", save, marker="cfg-save")
    dialog.open()


# ═══ Comprobantes (solo con sesión y permiso) ═══════════════════════════


@app.get("/gastos/comprobante/{document_id}")
async def expense_receipt(document_id: str) -> Response:
    try:
        doc_id = uuid.UUID(document_id)
    except ValueError:
        return Response(status_code=404)
    async with platform_session() as s:
        ctx = await load_context(s, app.storage.user.get(TOKEN_KEY), app.storage.user.get(RESIDENTIAL_KEY))
    if ctx is None or ctx.active is None or not ctx.session.mfa_passed or not ctx.can("expenses.read"):
        return Response("No autorizado.", status_code=403)
    try:
        async with tenant_session(ctx.active.id) as s:
            doc = await exp.receipt_of(s, ctx.active.id, doc_id)
        content = storage.read(doc.storage_key)
    except (ExpenseError, storage.StorageError, FileNotFoundError):
        return Response(status_code=404)
    return Response(content, media_type=doc.mime_type,
                    headers={"Cache-Control": "private, max-age=3600",
                             "Content-Disposition": f'inline; filename="{doc.file_name}"'})
