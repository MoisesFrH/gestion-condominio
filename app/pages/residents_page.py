"""Residentes: lista con filtros y perfil de cada residente."""

from __future__ import annotations

import uuid

from nicegui import ui
from sqlalchemy import select

from app.auth.service import AuthContext
from app.db.enums import RecordStatus, ResidentRelation
from app.db.models import Apartment, Resident
from app.db.session import tenant_session
from app.lib.dates import format_date, today_in
from app.lib.money import format_money
from app.modules.communications.service import messages_for_resident
from app.modules.ledger.service import build_statement
from app.modules.property.service import list_buildings
from app.modules.residents.service import (
    RELATION_LABELS,
    LinkData,
    ResidentData,
    ResidentError,
    ResidentFilters,
    conversations_for,
    display_phone,
    get_resident,
    link_resident,
    links,
    list_residents,
    mask_document,
    save_resident,
    set_resident_status,
)
from app.pages.apartments_page import _link_fields, _person_fields, link_dialog
from app.ui.components import (
    back_link,
    badge,
    balance_label,
    confirm,
    dialog_actions,
    dialog_card,
    empty_state,
    error_label,
    info_row,
    section_header,
)
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import HIBISCUS, MUTED, PALM

# ═══ Lista ══════════════════════════════════════════════════════════════


@ui.page("/residentes")
async def residents_page() -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Residentes", "/residentes"):
        if not require(ctx, "residents.read") or ctx.active is None:
            return
        res = ctx.active
        async with tenant_session(res.id) as s:
            buildings = await list_buildings(s, res.id)

        with page_header("Residentes", "Busca por nombre, apartamento, teléfono o email."):
            if ctx.can("residents.write"):
                ui.button("Nuevo residente", icon="person_add",
                          on_click=lambda: resident_dialog(ctx, None)).props("unelevated").mark("new-resident")

        filters = ResidentFilters()
        @ui.refreshable
        async def area() -> None:
            async with tenant_session(res.id) as s:
                rows = await list_residents(s, res.id, filters)
            if not rows:
                empty_state("No hay residentes con estos filtros.",
                            "Añade residentes con «Nuevo residente» o desde la ficha de un apartamento.")
                return
            ui.label(f"{len(rows)} residente{'s' if len(rows) != 1 else ''}").classes("text-sm muted")
            table = ui.table(
                rows=[{
                    "id": str(r.id), "name": r.full_name,
                    "apartments": ", ".join(r.apartments) or "Sin apartamento",
                    "relation": ", ".join(RELATION_LABELS[x] for x in sorted(r.relations, key=lambda x: x.value))
                                or "—",
                    "phone": display_phone(r.phone), "email": r.email or "—",
                    "finance": "Sí" if r.can_view_financials else "No",
                    "whatsapp": "Autorizado" if r.whatsapp_opt_in else "Sin autorizar",
                    "inactive": r.status == RecordStatus.INACTIVE,
                } for r in rows],
                columns=[
                    {"name": "name", "label": "Nombre", "field": "name", "align": "left", "sortable": True},
                    {"name": "apartments", "label": "Apartamento", "field": "apartments", "align": "left",
                     "sortable": True},
                    {"name": "relation", "label": "Relación", "field": "relation", "align": "left"},
                    {"name": "phone", "label": "WhatsApp / teléfono", "field": "phone", "align": "left"},
                    {"name": "email", "label": "Email", "field": "email", "align": "left"},
                    {"name": "finance", "label": "Ve sus finanzas", "field": "finance", "align": "left"},
                    {"name": "whatsapp", "label": "Mensajes", "field": "whatsapp", "align": "left"},
                ],
                row_key="id", pagination={"rowsPerPage": 25},
            ).classes("panel-flat w-full cursor-pointer").props("flat")
            table.add_slot("body-cell-name", """
                <q-td :props="props"><a :href="'/residentes/' + props.row.id" class="font-semibold no-underline"
                   :style="{color: props.row.inactive ? 'var(--muted)' : 'var(--ink)'}">{{ props.value }}</a>
                   <span v-if="props.row.inactive" class="text-xs muted"> (inactivo)</span></q-td>""")
            table.add_slot("body-cell-email", """
                <q-td :props="props"><div class="truncate max-w-[220px]">{{ props.value }}</div></q-td>""")
            table.on("rowClick", lambda e: ui.navigate.to(f"/residentes/{e.args[1]['id']}"))

        with ui.row().classes("w-full gap-3 items-center flex-wrap"):
            ui.input(placeholder="Buscar", on_change=lambda: area.refresh()) \
                .props("dense outlined clearable debounce=300").classes("w-72") \
                .bind_value(filters, "search").mark("res-search")
            ui.select({r.value: RELATION_LABELS[r] for r in ResidentRelation}, label="Relación", clearable=True,
                      on_change=lambda: area.refresh()).props("dense outlined").classes("w-48") \
                .bind_value(filters, "relation")
            if buildings:
                ui.select({b.id.hex: b.name for b in buildings}, label="Edificio", clearable=True,
                          on_change=lambda: area.refresh()).props("dense outlined").classes("w-40") \
                    .bind_value(filters, "building_id")
            ui.select({"active": "Activos", "inactive": "Inactivos"}, label="Estado", clearable=True,
                      value=filters.status,
                      on_change=lambda e: (setattr(filters, "status", e.value), area.refresh())) \
                .props("dense outlined").classes("w-36")

        await area()


# ═══ Alta y edición ═════════════════════════════════════════════════════


async def resident_dialog(ctx: AuthContext, r: Resident | None) -> None:
    res = ctx.active
    data = ResidentData(
        full_name=r.full_name if r else "", phone=r.phone if r else None,
        whatsapp_phone=r.whatsapp_phone if r else None, email=r.email if r else None,
        whatsapp_opt_in=r.whatsapp_opt_in if r else True, email_opt_in=r.email_opt_in if r else False,
        marketing_opt_in=r.marketing_opt_in if r else False, notes=r.notes if r else None,
        same_whatsapp=(r.whatsapp_phone == r.phone) if r else True,
        document_id=None,
    )
    apartment = {"id": None}
    link = LinkData(is_primary_contact=True, is_billing_responsible=True, can_view_financials=True)
    apt_options: dict[str, str] = {}
    if r is None:
        async with tenant_session(res.id) as s:
            apt_options = {a.id.hex: a.number for a in (await s.scalars(
                select(Apartment).where(Apartment.residential_id == res.id).order_by(Apartment.number))).all()}

    dialog, card = dialog_card(f"Editar a {r.full_name}" if r else "Nuevo residente", "620px")
    with card:
        with ui.element("div").classes("w-full grid sm:grid-cols-2 gap-x-4 gap-y-2"):
            _person_fields(data, show_document=r is None)
            if r is not None:
                doc = mask_document(r)
                ui.input("Documento de identidad", placeholder=f"Guardado: {doc}" if doc else "Sin documento") \
                    .on_value_change(lambda e: setattr(data, "document_id", e.value)) \
                    .props("hint='Déjalo vacío para no cambiarlo'")
            ui.textarea("Notas internas").bind_value(data, "notes").classes("sm:col-span-2").props("autogrow")
        if r is None and apt_options:
            ui.separator()
            ui.select(apt_options, label="Apartamento (opcional)", with_input=True, clearable=True) \
                .bind_value(apartment, "id").classes("w-full").mark("new-resident-apartment")
            with ui.column().classes("w-full gap-2").bind_visibility_from(apartment, "id", backward=bool):
                _link_fields(link)
        error = error_label()

        async def save() -> None:
            error.set_text("")
            try:
                async with tenant_session(res.id) as s:
                    saved = await save_resident(s, residential_id=res.id, actor_id=ctx.user.id, data=data,
                                                resident_id=r.id if r else None)
                    if r is None and apartment["id"]:
                        await link_resident(s, residential_id=res.id, actor_id=ctx.user.id,
                                            apartment_id=uuid.UUID(apartment["id"]), resident_id=saved.id,
                                            data=link, today=today_in(res.timezone))
            except ResidentError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.notify("Residente guardado", type="positive")
            if r is None:
                ui.navigate.to(f"/residentes/{saved.id}")
            else:
                ui.navigate.reload()

        dialog_actions(dialog, "Guardar", save, "resident-save")
    dialog.open()


# ═══ Perfil ═════════════════════════════════════════════════════════════


@ui.page("/residentes/{resident_id}")
async def resident_detail_page(resident_id: str) -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Residente", "/residentes"):
        if not require(ctx, "residents.read") or ctx.active is None:
            return
        res = ctx.active
        today = today_in(res.timezone)
        try:
            async with tenant_session(res.id) as s:
                r = await get_resident(s, res.id, uuid.UUID(resident_id))
                person_links = await links(s, res.id, resident_id=r.id)
                current = [lv for lv in person_links if lv.end_date is None]
                finance_apts = [lv.apartment_id for lv in current]
                statement = await build_statement(s, res.id, finance_apts, today)
                convs = await conversations_for(s, res.id, r.id)
                sent_messages = await messages_for_resident(s, res.id, r.id)
                document = mask_document(r)
        except (ResidentError, ValueError):
            back_link("Residentes", "/residentes")
            empty_state("Este residente no existe en el residencial seleccionado.")
            return

        can_write = ctx.can("residents.write")
        can_money = ctx.can("invoices.read") or ctx.can("payments.read")
        inactive = r.status == RecordStatus.INACTIVE

        back_link("Residentes", "/residentes")
        subtitle = ", ".join(f"{RELATION_LABELS[lv.relation]} de {lv.apartment}" for lv in current) \
            or "Sin apartamento asignado"
        with page_header(r.full_name, subtitle):
            with ui.row().classes("items-center gap-2"):
                if inactive:
                    badge("Inactivo", MUTED)
                if ctx.can("inbox.reply") and not inactive:
                    ui.button("WhatsApp", icon="chat",
                              on_click=lambda: ui.navigate.to(f"/whatsapp/nuevo?residente={r.id.hex}")) \
                        .props("flat").mark("resident-whatsapp")
                if can_write:
                    ui.button("Editar", icon="edit", on_click=lambda: resident_dialog(ctx, r)) \
                        .props("flat").mark("resident-edit")

                    async def toggle() -> None:
                        async with tenant_session(res.id) as s:
                            await set_resident_status(s, residential_id=res.id, actor_id=ctx.user.id,
                                                      resident_id=r.id, active=inactive, today=today)
                        ui.navigate.reload()

                    if inactive:
                        ui.button("Reactivar", on_click=toggle).props("flat")
                    else:
                        ui.button("Desactivar", on_click=lambda: confirm(
                            f"Desactivar a {r.full_name}",
                            "Dejará de figurar en sus apartamentos y no recibirá mensajes. Sus datos y su historial "
                            "de pagos se conservan, y puedes reactivarlo cuando quieras.",
                            "Desactivar", toggle, danger=True)).props("flat color=negative").mark("resident-deactivate")

        with ui.element("div").classes("w-full grid lg:grid-cols-[1fr_1.35fr] gap-6 items-start"):
            with ui.column().classes("gap-6 min-w-0"):
                with ui.column().classes("panel w-full p-5 gap-2"):
                    ui.label("Datos personales").classes("text-base font-semibold")
                    info_row("Teléfono", display_phone(r.phone))
                    info_row("WhatsApp", display_phone(r.whatsapp_phone))
                    info_row("Email", r.email)
                    info_row("Documento", document)
                    info_row("Registrado", format_date(r.registered_at))
                    if r.notes:
                        ui.label(r.notes).classes("text-sm pt-2 whitespace-pre-line")
                with ui.column().classes("panel w-full p-5 gap-2"):
                    ui.label("Comunicaciones autorizadas").classes("text-base font-semibold")
                    for ok, text in [
                        (r.whatsapp_opt_in, "Mensajes de WhatsApp"
                         + (f" (desde {format_date(r.whatsapp_opt_in_at)})" if r.whatsapp_opt_in_at else "")),
                        (r.email_opt_in, "Emails"),
                        (r.marketing_opt_in, "Avisos generales no relacionados con pagos"),
                    ]:
                        with ui.row().classes("items-center gap-2 text-sm"):
                            ui.icon("check_circle" if ok else "block", size="18px") \
                                .style(f"color:{PALM if ok else MUTED}")
                            ui.label(text).classes("" if ok else "muted")
            with ui.column().classes("gap-6 min-w-0"):
                await _apartments_panel(ctx, r, person_links, can_write and not inactive)
                if can_money:
                    _finance_panel(statement, res.currency, bool(current))

        with ui.column().classes("panel w-full p-5 gap-2"):
            ui.label("Mensajes enviados por WhatsApp").classes("text-base font-semibold")
            if not sent_messages:
                empty_state("Todavía no se le ha enviado ningún mensaje desde la plataforma.")
            for m in sent_messages[:20]:
                with ui.row().classes("w-full gap-4 py-2 no-wrap items-start").style("border-top:1px solid var(--line)"):
                    with ui.column().classes("gap-0 shrink-0 w-36"):
                        ui.label(format_date(m.sent_at)).classes("text-sm num")
                        ui.label(m.campaign).classes("text-xs muted truncate")
                        if m.sent_by:
                            ui.label(f"Por {m.sent_by}").classes("text-xs muted truncate")
                    ui.label(m.body).classes("text-sm whitespace-pre-line grow min-w-0")
            if convs:
                ui.label("Conversaciones (API de WhatsApp)").classes("text-sm font-semibold pt-2")
            for c in convs:
                with ui.row().classes("w-full justify-between text-sm py-1 no-wrap"):
                    ui.label(c.last_text or "(sin texto)").classes("truncate")
                    ui.label(f"{c.messages} mensajes, {format_date(c.last_message_at)}").classes("muted shrink-0")


async def _apartments_panel(ctx: AuthContext, r: Resident, person_links, can_write: bool) -> None:
    current = [lv for lv in person_links if lv.end_date is None]
    past = [lv for lv in person_links if lv.end_date is not None]
    with ui.column().classes("panel w-full p-5 gap-3"):
        with section_header("Apartamentos"):
            if can_write:
                ui.button("Vincular", icon="add_home", on_click=lambda: _link_new_dialog(ctx, r)) \
                    .props("flat dense").mark("link-apartment")
        if not current:
            empty_state("No está vinculado a ningún apartamento.")
        for lv in current:
            with ui.row().classes("w-full items-start gap-3 py-2 no-wrap").style("border-top:1px solid var(--line)"):
                with ui.column().classes("gap-1 grow"):
                    with ui.row().classes("items-center gap-2"):
                        ui.link(lv.apartment, f"/apartamentos/{lv.apartment_id}") \
                            .classes("font-semibold no-underline").style("color:var(--ink)")
                        badge(RELATION_LABELS[lv.relation], PALM if lv.relation.value == "owner" else MUTED)
                    flags = [t for on, t in [(lv.is_primary_contact, "contacto principal"),
                                             (lv.is_billing_responsible, "responsable de pago"),
                                             (lv.can_view_financials, "consulta sus finanzas"),
                                             (lv.receives_communications, "recibe avisos")] if on]
                    ui.label(("Es " + ", ".join(flags) + ".").capitalize() if flags else "Sin permisos especiales.") \
                        .classes("text-xs muted")
                if can_write:
                    ui.button(icon="tune", on_click=lambda lv=lv: link_dialog(ctx, lv)) \
                        .props("flat round dense").tooltip("Cambiar permisos")
        if past:
            with ui.expansion(f"Apartamentos anteriores ({len(past)})").classes("w-full text-sm").props("dense"):
                for lv in past:
                    ui.label(f"{lv.apartment}: {RELATION_LABELS[lv.relation]}, {format_date(lv.start_date)} a "
                             f"{format_date(lv.end_date)}").classes("text-sm muted num")


async def _link_new_dialog(ctx: AuthContext, r: Resident) -> None:
    res = ctx.active
    async with tenant_session(res.id) as s:
        taken = {lv.apartment_id for lv in await links(s, res.id, resident_id=r.id, include_past=False)}
        options = {a.id.hex: a.number for a in (await s.scalars(
            select(Apartment).where(Apartment.residential_id == res.id).order_by(Apartment.number))).all()
            if a.id not in taken}
    state = {"apartment": None}
    data = LinkData()
    dialog, card = dialog_card(f"Vincular a {r.full_name}", "480px")
    with card:
        if not options:
            empty_state("No hay apartamentos disponibles para vincular.")
        ui.select(options, label="Apartamento", with_input=True).bind_value(state, "apartment") \
            .classes("w-full").mark("link-apartment-select")
        _link_fields(data)
        error = error_label()

        async def save() -> None:
            try:
                if not state["apartment"]:
                    raise ResidentError("Elige un apartamento.")
                async with tenant_session(res.id) as s:
                    await link_resident(s, residential_id=res.id, actor_id=ctx.user.id,
                                        apartment_id=uuid.UUID(state["apartment"]), resident_id=r.id,
                                        data=data, today=today_in(res.timezone))
            except ResidentError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.navigate.reload()

        dialog_actions(dialog, "Vincular", save, "link-apartment-save")
    dialog.open()


def _finance_panel(st, currency: str, has_apartments: bool) -> None:
    with ui.column().classes("panel w-full p-5 gap-3"):
        ui.label("Estado de cuenta").classes("text-base font-semibold")
        if not has_apartments:
            empty_state("Sin apartamentos, no hay estado de cuenta.")
            return
        ui.label("De los apartamentos en los que vive actualmente.").classes("text-sm muted -mt-2")
        with ui.row().classes("w-full gap-8 flex-wrap"):
            with ui.column().classes("gap-0"):
                ui.label("Saldo").classes("text-sm muted")
                balance_label(st.balance_cents, currency, size="text-xl")
            with ui.column().classes("gap-0"):
                ui.label("Vencido").classes("text-sm muted")
                ui.label(format_money(st.overdue_cents, currency)).classes("text-xl font-semibold num") \
                    .style(f"color:{HIBISCUS}" if st.overdue_cents else "")
            with ui.column().classes("gap-0"):
                ui.label("Próximo vencimiento").classes("text-sm muted")
                ui.label(f"{format_date(st.next_due.due_date)}" if st.next_due else "Nada pendiente") \
                    .classes("text-xl font-semibold num")
        pending = [i for i in st.invoices if i.open_cents > 0][:8]
        if pending:
            ui.label("Cuotas pendientes").classes("text-sm font-semibold pt-2")
            for i in pending:
                with ui.row().classes("w-full justify-between text-sm no-wrap"):
                    ui.label(f"{i.apartment}: {i.concept}").classes("truncate")
                    ui.label(f"{format_money(i.open_cents, currency)}"
                             + (" (vencida)" if i.overdue else "")).classes("num shrink-0") \
                        .style(f"color:{HIBISCUS}" if i.overdue else "")
        if st.payments:
            ui.label("Últimos pagos").classes("text-sm font-semibold pt-2")
            for p in st.payments[:6]:
                with ui.row().classes("w-full justify-between text-sm no-wrap"):
                    ui.label(f"{format_date(p.paid_at)}, {p.apartment}, {p.method}").classes("truncate muted")
                    ui.label(format_money(p.amount_cents, currency)).classes("num shrink-0")
