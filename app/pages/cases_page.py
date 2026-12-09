"""Casos: averías e incidencias. Lista con cuenta atrás del plazo y ficha de cada caso."""

from __future__ import annotations

import uuid

from fastapi import Response
from nicegui import app, ui
from sqlalchemy import select

from app.auth.service import AuthContext, load_context
from app.db.enums import RecordStatus, TicketPriority, TicketStatus
from app.db.models import Apartment, ApartmentResident, Resident
from app.db.session import platform_session, tenant_session
from app.lib import storage
from app.modules.cases import service as cases
from app.modules.cases.service import (
    CHANNEL_LABELS,
    SEVERITY_LABELS,
    SEVERITY_ORDER,
    STATUS_LABELS,
    CaseError,
    CaseFilters,
    format_when,
    now_utc,
)
from app.modules.chatbot import service as bot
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
from app.ui.theme import HIBISCUS, INK, LINE, MANGO, MUTED, PALM

SEVERITY_COLORS = {
    TicketPriority.URGENT: HIBISCUS, TicketPriority.HIGH: "#C4581C",
    TicketPriority.NORMAL: "#2A78D6", TicketPriority.LOW: MUTED,
}
STATUS_COLORS = {
    TicketStatus.OPEN: "#2A78D6", TicketStatus.IN_PROGRESS: MANGO,
    TicketStatus.RESOLVED: PALM, TicketStatus.CLOSED: MUTED,
}
SLA_COLORS = {"overdue": HIBISCUS, "pending": INK, "met": PALM, "late": HIBISCUS, "none": MUTED}


def severity_badge(p: TicketPriority) -> None:
    badge(SEVERITY_LABELS[p], SEVERITY_COLORS[p], solid=p == TicketPriority.URGENT)


def status_badge(st: TicketStatus) -> None:
    badge(STATUS_LABELS[st], STATUS_COLORS[st])


# ═══ Lista ══════════════════════════════════════════════════════════════


@ui.page("/casos")
async def cases_page() -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Casos", "/casos"):
        if not require(ctx, "cases.read") or ctx.active is None:
            return
        res = ctx.active
        cfg = cases.case_config(res)
        with page_header("Casos", "Averías que reportan los residentes por WhatsApp, incidencias que registra "
                                  "la administración y tareas internas."):
            with ui.row().classes("gap-2"):
                if ctx.can("inbox.read"):
                    ui.button("Probar el chatbot", icon="smartphone",
                              on_click=lambda: ui.navigate.to("/whatsapp/simulador")).props("flat")
                if ctx.can("cases.manage"):
                    ui.button("Nuevo caso", icon="add", on_click=lambda: new_case_dialog(ctx)) \
                        .props("unelevated").mark("new-case")

        filters = CaseFilters()

        @ui.refreshable
        async def counts() -> None:
            async with tenant_session(res.id) as s:
                c = await cases.case_counts(s, res, now_utc())
            tiles = [("Abiertos", c.active, "Abiertos o en proceso", None),
                     ("Sin responder", c.unanswered, "Esperando la primera respuesta", None),
                     ("Plazo vencido", c.overdue, "Sin respuesta y fuera de plazo", HIBISCUS if c.overdue else None),
                     ("Resueltos este mes", c.resolved_month, "Resueltos o cerrados", None)]
            with ui.element("div").classes("panel w-full grid grid-cols-2 lg:grid-cols-4 overflow-hidden"):
                for i, (label, value, hint, color) in enumerate(tiles):
                    with ui.column().classes("gap-1 p-5").style("border-left:1px solid var(--line)" if i else ""):
                        ui.label(label).classes("text-sm muted")
                        ui.label(str(value)).classes("text-[28px] leading-none font-bold num") \
                            .style(f"color:{color}" if color else "").mark(f"count-{i}")
                        ui.label(hint).classes("text-xs muted")

        @ui.refreshable
        async def area() -> None:
            now = now_utc()
            async with tenant_session(res.id) as s:
                rows = await cases.list_cases(s, res, filters, now)
            if not rows:
                empty_state("No hay casos con estos filtros." if filters.view != "active" or filters.search
                            else "No hay casos abiertos.",
                            "Los residentes abren casos desde el chatbot de WhatsApp con «Reportar una avería». "
                            "También puedes registrar uno con «Nuevo caso».")
                return
            with ui.column().classes("panel w-full p-2 gap-0"):
                with ui.row().classes("w-full gap-4 px-3 py-2 text-xs muted no-wrap max-md:hidden"):
                    ui.label("Caso").classes("w-20 shrink-0")
                    ui.label("Tipo").classes("grow")
                    ui.label("Apto. / residente").classes("w-48 shrink-0")
                    ui.label("Severidad").classes("w-24 shrink-0")
                    ui.label("Estado").classes("w-24 shrink-0")
                    ui.label("Plazo de respuesta").classes("w-44 shrink-0")
                for r in rows:
                    c = r.case
                    with ui.link(target=f"/casos/{c.id}").classes(
                            "w-full no-underline text-[inherit] rounded-lg hover:bg-[#F3F6F5]").mark("case-row"):
                        with ui.row().classes("w-full items-center gap-4 px-3 py-3 no-wrap max-md:flex-wrap") \
                                .style(f"border-top:1px solid {LINE}"):
                            ui.label(cases.case_code(c.number)).classes("font-semibold num w-20 shrink-0")
                            with ui.column().classes("gap-0 grow min-w-0"):
                                ui.label(c.category_name or c.subject).classes("font-semibold truncate")
                                sub = c.location or (c.description or "")
                                ui.label(sub).classes("text-sm muted truncate")
                            with ui.column().classes("gap-0 w-48 shrink-0 min-w-0"):
                                ui.label(r.apartment or "Sin apartamento").classes("text-sm font-semibold num")
                                ui.label(r.resident or "—").classes("text-sm muted truncate")
                            with ui.element("div").classes("w-24 shrink-0"):
                                severity_badge(c.priority)
                            with ui.element("div").classes("w-24 shrink-0"):
                                status_badge(c.status)
                            with ui.column().classes("gap-0 w-44 shrink-0"):
                                ui.label(r.sla.label).classes("text-sm font-semibold") \
                                    .style(f"color:{SLA_COLORS[r.sla.kind]}")
                                ui.label(f"Abierto {format_when(c.created_at, res.timezone, now)}") \
                                    .classes("text-xs muted")

        with ui.row().classes("w-full gap-3 items-center flex-wrap"):
            ui.toggle({"active": "Abiertos", "done": "Resueltos y cerrados", "all": "Todos"}, value="active",
                      on_change=lambda e: (setattr(filters, "view", e.value), area.refresh())) \
                .props("no-caps unelevated toggle-color=primary").mark("case-view")
            ui.select({p.value: SEVERITY_LABELS[p] for p in SEVERITY_ORDER}, label="Severidad", clearable=True,
                      on_change=lambda e: (setattr(filters, "severity", e.value), area.refresh())) \
                .props("dense outlined").classes("w-40")
            ui.select({"residents": "De residentes", "internal": "Tareas internas"}, label="Origen", clearable=True,
                      on_change=lambda e: (setattr(filters, "origin", e.value), area.refresh())) \
                .props("dense outlined").classes("w-44").mark("case-origin")
            types = {t.key: t.name for t in cfg.types} | {cases.RECEIPT_TYPE[0]: cases.RECEIPT_TYPE[1],
                                                          cases.INTERNAL_TYPE[0]: cases.INTERNAL_TYPE[1]}
            ui.select(types, label="Tipo", clearable=True,
                      on_change=lambda e: (setattr(filters, "category", e.value), area.refresh())) \
                .props("dense outlined").classes("w-56")
            ui.input(placeholder="Buscar nº, apartamento o residente",
                     on_change=lambda e: (setattr(filters, "search", e.value or ""), area.refresh())) \
                .props("dense outlined clearable debounce=300").classes("w-72")
        await counts()
        await area()

        async def tick() -> None:  # la cuenta atrás se actualiza sola
            counts.refresh()
            area.refresh()
        ui.timer(60, tick)


async def new_case_dialog(ctx: AuthContext) -> None:
    """Caso registrado por la administración (p. ej. un residente que llama por teléfono)."""
    res = ctx.active
    cfg = cases.case_config(res)
    state = {"apartment": None, "resident": None, "type": None, "location": "", "description": "",
             "internal": False}
    dialog, card = dialog_card("Nuevo caso", "560px")

    async def apartments() -> dict[str, str]:
        async with tenant_session(res.id) as s:
            rows = (await s.execute(select(Apartment.id, Apartment.number).where(
                Apartment.residential_id == res.id).order_by(Apartment.number))).all()
        return {a.hex: n for a, n in rows}

    async def residents_of(apt_hex: str | None) -> dict[str, str]:
        if not apt_hex:
            return {}
        async with tenant_session(res.id) as s:
            rows = (await s.execute(
                select(Resident.id, Resident.full_name).join(ApartmentResident,
                                                             ApartmentResident.resident_id == Resident.id)
                .where(ApartmentResident.residential_id == res.id,
                       ApartmentResident.apartment_id == uuid.UUID(apt_hex),
                       ApartmentResident.end_date.is_(None), Resident.status == RecordStatus.ACTIVE)
                .order_by(Resident.full_name))).all()
        return {r.hex: n for r, n in rows}

    async def build() -> None:
        with card:
            kind = ui.toggle({False: "Avería o incidencia", True: "Tarea interna"}, value=False) \
                .props("no-caps unelevated toggle-color=primary").mark("nc-kind")
            ui.label("Las tareas internas son de la administración (comprar materiales, contratar un suplidor…) "
                     "y no se avisan a ningún residente.").classes("text-xs muted").bind_visibility_from(kind, "value")
            with ui.column().classes("w-full gap-2") as resident_part:
                apt_select = ui.select(await apartments(), label="Apartamento", with_input=True, clearable=True) \
                    .classes("w-full").mark("nc-apartment")
                res_select = ui.select({}, label="Residente que lo reporta (opcional)", clearable=True) \
                    .classes("w-full").mark("nc-resident")
            resident_part.bind_visibility_from(kind, "value", backward=lambda v: not v)

            async def on_apt(e) -> None:
                state["apartment"] = e.value
                res_select.set_options(await residents_of(e.value), value=None)
            apt_select.on_value_change(on_apt)
            res_select.on_value_change(lambda e: state.update(resident=e.value))
            type_select = ui.select({t.key: f"{t.name} · {SEVERITY_LABELS[TicketPriority(t.severity)].lower()}"
                                     for t in cfg.active_types}, label="Tipo de avería") \
                .bind_value(state, "type").classes("w-full").mark("nc-type")
            type_select.bind_visibility_from(kind, "value", backward=lambda v: not v)
            kind.on_value_change(lambda e: state.update(internal=bool(e.value)))
            ui.input("¿Dónde es? (opcional)").bind_value(state, "location").classes("w-full")
            ui.textarea("Descripción").bind_value(state, "description").classes("w-full").props("autogrow") \
                .mark("nc-description")
            error = error_label()

            async def save() -> None:
                internal = state["internal"]
                if not internal and not state["type"]:
                    error.set_text("Elige el tipo de avería.")
                    return
                try:
                    async with tenant_session(res.id) as s:
                        case = await cases.open_case(
                            s, residential=res, category=cases.INTERNAL_TYPE[0] if internal else state["type"],
                            description=state["description"], location=state["location"],
                            apartment_id=uuid.UUID(state["apartment"]) if state["apartment"] and not internal
                            else None,
                            resident_id=uuid.UUID(state["resident"]) if state["resident"] and not internal
                            else None,
                            channel="internal" if internal else "manual", actor_user_id=ctx.user.id)
                        case_id = case.id
                except CaseError as e:
                    error.set_text(str(e))
                    return
                dialog.close()
                ui.navigate.to(f"/casos/{case_id}")

            dialog_actions(dialog, "Abrir caso", save, marker="nc-save")

    await build()
    dialog.open()


# ═══ Ficha del caso ═════════════════════════════════════════════════════


@ui.page("/casos/{case_id}")
async def case_detail_page(case_id: str) -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Caso", "/casos"):
        if not require(ctx, "cases.read") or ctx.active is None:
            return
        res = ctx.active
        try:
            cid = uuid.UUID(case_id)
        except ValueError:
            empty_state("Caso no encontrado.")
            return
        back_link("Casos", "/casos")

        @ui.refreshable
        async def body() -> None:
            now = now_utc()
            try:
                async with tenant_session(res.id) as s:
                    d = await cases.get_case(s, res.id, cid)
                    members = await _members(s, res.id)
            except CaseError as e:
                empty_state(str(e))
                return
            c = d.case
            sla = cases.sla_state(c, now, res.timezone)
            with page_header(f"{cases.case_code(c.number)} · {c.category_name or c.subject}",
                             f"Abierto {format_when(c.created_at, res.timezone, now)} · "
                             f"{CHANNEL_LABELS.get(c.channel, c.channel)}"):
                with ui.row().classes("gap-2 items-center"):
                    severity_badge(c.priority)
                    status_badge(c.status)

            with ui.element("div").classes("w-full grid gap-5 items-start lg:grid-cols-[1fr_340px]"):
                with ui.column().classes("gap-5 min-w-0"):
                    _report_panel(res, d)
                    _timeline_panel(ctx, res, d, now, body)
                with ui.column().classes("gap-5 min-w-0"):
                    with ui.column().classes("panel w-full p-5 gap-1").mark("sla-panel"):
                        ui.label("Plazo" if c.channel == "internal" else "Plazo de respuesta") \
                            .classes("text-sm muted")
                        ui.label(sla.label).classes("text-2xl font-bold").style(f"color:{SLA_COLORS[sla.kind]}")
                        internal = c.channel == "internal"
                        ui.label(sla.detail.replace("Hay que responder", "Hay que atenderla") if internal
                                 else sla.detail).classes("text-sm muted")
                        hours = cases.case_config(res).sla_hours[c.priority.value]
                        ui.label(f"Tarea interna: plazo de {hours} h. El conteo se detiene al pasarla a «En proceso»."
                                 if internal else
                                 f"Severidad {SEVERITY_LABELS[c.priority].lower()}: responder en {hours} h. "
                                 "El conteo se detiene con la primera respuesta o al empezar a atenderlo.") \
                            .classes("text-xs muted pt-2")
                    if ctx.can("cases.manage"):
                        _manage_panel(ctx, res, d, members, body)
                    from app.pages.expenses_page import linked_expenses_panel

                    await linked_expenses_panel(ctx, ticket_id=c.id)

        await body()


async def _members(s, residential_id: uuid.UUID) -> dict[str, str]:
    from app.modules.users.service import list_members

    return {m.user_id.hex: m.name for m in await list_members(s, residential_id) if m.active}


def _report_panel(res, d: cases.CaseDetail) -> None:
    c = d.case
    with ui.column().classes("panel w-full p-5 gap-3"):
        ui.label("Reporte").classes("text-base font-semibold")
        with ui.element("div").classes("grid grid-cols-[140px_1fr] gap-x-4 gap-y-2 text-sm"):
            ui.label("Apartamento").classes("muted")
            if d.apartment:
                ui.link(f"{d.apartment.number}" + (f" · {d.building.name}" if d.building else ""),
                        f"/apartamentos/{d.apartment.id}").classes("font-semibold")
            else:
                ui.label("Sin apartamento").classes("muted")
            ui.label("Residente").classes("muted")
            if d.resident:
                from app.modules.residents.service import display_phone

                with ui.row().classes("gap-2 items-center"):
                    ui.link(d.resident.full_name, f"/residentes/{d.resident.id}").classes("font-semibold")
                    phone = d.resident.whatsapp_phone or d.resident.phone
                    if phone:
                        ui.label(display_phone(phone)).classes("muted num")
            else:
                ui.label("—").classes("muted")
            ui.label("Tipo").classes("muted")
            ui.label(c.category_name or "—")
            if c.location:
                ui.label("Lugar").classes("muted")
                ui.label(c.location)
        if c.description:
            ui.label(c.description).classes("text-[15px] whitespace-pre-line rounded-lg p-3 w-full") \
                .style("background:var(--mist)").mark("case-description")
        if d.photos:
            with ui.row().classes("gap-3 flex-wrap"):
                for doc in d.photos:
                    if doc.mime_type.startswith("image/"):
                        with ui.link(target=f"/casos/foto/{doc.id}", new_tab=True):
                            ui.image(f"/casos/foto/{doc.id}").classes("w-36 h-28 rounded-lg") \
                                .props("fit=cover").style(f"border:1px solid {LINE}")
                    else:
                        ui.link(doc.file_name, f"/casos/foto/{doc.id}", new_tab=True)


EVENT_TITLES = {"created": "Reporte recibido", "note": "Nota interna", "resident": "Mensaje del residente",
                "reply": "Respuesta al residente", "notice": "Aviso al residente"}


def _timeline_panel(ctx, res, d: cases.CaseDetail, now, refresh) -> None:
    c = d.case
    with ui.column().classes("panel w-full p-5 gap-3"):
        ui.label("Historial").classes("text-base font-semibold")
        for ev, author in d.events:
            when = format_when(ev.created_at, res.timezone, now)
            data = ev.data or {}
            if ev.kind in ("status", "priority", "assigned"):
                if ev.kind == "status":
                    txt = f"Estado: {STATUS_LABELS[TicketStatus(data['from'])]} → {STATUS_LABELS[TicketStatus(data['to'])]}"
                elif ev.kind == "priority":
                    txt = (f"Severidad: {SEVERITY_LABELS[TicketPriority(data['from'])]} → "
                           f"{SEVERITY_LABELS[TicketPriority(data['to'])]}")
                else:
                    txt = f"Asignado a {data.get('to') or 'nadie'}"
                ui.label(f"{txt} · {author or 'Sistema'} · {when}").classes("text-xs muted pl-1")
                continue
            mine = ev.kind in ("reply", "notice", "note")
            bg = {"note": "#FFF6E0", "reply": "#E3F3EE", "notice": "#E3F3EE"}.get(ev.kind, "var(--mist)")
            with ui.column().classes("gap-1 rounded-xl px-4 py-3 max-w-[85%] " + ("self-end" if mine else "")) \
                    .style(f"background:{bg}").mark(f"ev-{ev.kind}"):
                who = author or ("Residente" if ev.kind in ("created", "resident") else "Sistema")
                if ev.kind == "created":
                    who = d.resident.full_name if d.resident else CHANNEL_LABELS.get(c.channel, "")
                    if author:
                        who = f"{author} (administración)"
                ui.label(f"{EVENT_TITLES.get(ev.kind, ev.kind)} · {who}").classes("text-xs font-semibold muted")
                if ev.body:
                    ui.label(ev.body).classes("text-sm whitespace-pre-line")
                foot = when
                if ev.kind in ("reply", "notice"):
                    foot += " · " + ({True: "enviado por WhatsApp", False: "no enviado",
                                      "assisted": "enviado desde WhatsApp Web"}.get(data.get("delivered"), ""))
                if ev.kind == "created" and data.get("photos"):
                    foot += f" · {data['photos']} foto(s)"
                ui.label(foot).classes("text-xs muted")
        if ctx.can("cases.manage") and c.status in cases.ACTIVE:
            _composer(ctx, res, d, refresh)


def _composer(ctx, res, d: cases.CaseDetail, refresh) -> None:
    state = {"text": ""}
    internal = d.case.channel == "internal"
    ui.textarea(placeholder="Escribe una nota interna o lo que se hizo…" if internal else
                "Escribe una respuesta para el residente o una nota interna…") \
        .bind_value(state, "text").classes("w-full").props("outlined autogrow").mark("case-message")
    error = error_label()
    assisted_box = ui.row().classes("w-full items-center gap-3")
    assisted_box.set_visibility(False)

    async def send() -> None:
        body = state["text"].strip()
        if not body:
            error.set_text("Escribe el mensaje.")
            return
        async with tenant_session(res.id) as s:
            case = await s.get(cases.SupportTicket, d.case.id)
            delivery = await bot.message_resident_about_case(s, residential=res, case=case, body=body,
                                                             user_id=ctx.user.id)
            if delivery.sent:
                await cases.record_reply(s, residential_id=res.id, actor_id=ctx.user.id, case_id=case.id,
                                         body=body, delivered=True)
        if delivery.sent:
            await bot.flush(res.id, delivery.pending)
            ui.notify("Mensaje enviado al residente.", type="positive")
            await refresh.refresh()
            return
        error.set_text(delivery.reason or "No se pudo enviar.")
        assisted_box.clear()
        if delivery.assisted_url:
            with assisted_box:
                async def assisted() -> None:
                    async with tenant_session(res.id) as s:
                        await cases.record_reply(s, residential_id=res.id, actor_id=ctx.user.id,
                                                 case_id=d.case.id, body=body, delivered="assisted")
                    await refresh.refresh()
                with ui.link(target=delivery.assisted_url, new_tab=False).props('target="whatsapp_web"') \
                        .classes("no-underline").on("click", assisted).mark("case-assisted"):
                    ui.button("Enviar desde WhatsApp Web", icon="open_in_new").props("unelevated")
                ui.label("Se abre tu WhatsApp Web con el mensaje escrito y queda anotado en el caso.") \
                    .classes("text-xs muted")
        assisted_box.set_visibility(bool(delivery.assisted_url))

    async def note() -> None:
        try:
            async with tenant_session(res.id) as s:
                await cases.add_note(s, residential_id=res.id, actor_id=ctx.user.id, case_id=d.case.id,
                                     body=state["text"])
        except CaseError as e:
            error.set_text(str(e))
            return
        await refresh.refresh()

    with ui.row().classes("gap-2"):
        if not internal:
            ui.button("Enviar al residente", icon="send", on_click=send).props("unelevated").mark("case-send")
        ui.button("Guardar como nota interna", icon="sticky_note_2", on_click=note) \
            .props("unelevated" if internal else "flat").mark("case-note")


def _manage_panel(ctx, res, d: cases.CaseDetail, members: dict[str, str], refresh) -> None:
    c = d.case
    state = {"notify": c.resident_id is not None}
    with ui.column().classes("panel w-full p-5 gap-3"):
        ui.label("Gestión").classes("text-base font-semibold")

        async def set_status(e) -> None:
            new = TicketStatus(e.value)
            if new == c.status:
                return
            async with tenant_session(res.id) as s:
                case = await cases.change_status(s, residential_id=res.id, actor_id=ctx.user.id, case_id=c.id,
                                                 status=new)
                notice = cases.status_notice(case, new) if state["notify"] else None
                delivery = None
                if notice:
                    delivery = await bot.message_resident_about_case(s, residential=res, case=case, body=notice,
                                                                     user_id=ctx.user.id)
                    if delivery.sent:
                        await cases.record_reply(s, residential_id=res.id, actor_id=ctx.user.id, case_id=case.id,
                                                 body=notice, delivered=True, kind="notice")
            if delivery is not None:
                if delivery.sent:
                    await bot.flush(res.id, delivery.pending)
                    ui.notify("Estado actualizado y residente avisado.", type="positive")
                else:
                    ui.notify(f"Estado actualizado. No se avisó al residente: {delivery.reason}", type="warning",
                              multi_line=True)
            else:
                ui.notify("Estado actualizado.", type="positive")
            await refresh.refresh()

        ui.select({s.value: STATUS_LABELS[s] for s in TicketStatus}, label="Estado", value=c.status.value,
                  on_change=set_status).classes("w-full").mark("case-status")
        if c.channel != "internal":
            ui.checkbox("Avisar al residente por WhatsApp al cambiar el estado").bind_value(state, "notify") \
                .classes("text-sm").props("dense")

        async def set_severity(e) -> None:
            async with tenant_session(res.id) as s:
                await cases.change_severity(s, residential=res, actor_id=ctx.user.id, case_id=c.id,
                                            severity=TicketPriority(e.value))
            await refresh.refresh()

        ui.select({p.value: SEVERITY_LABELS[p] for p in SEVERITY_ORDER}, label="Severidad", value=c.priority.value,
                  on_change=set_severity).classes("w-full").mark("case-severity")

        async def set_assigned(e) -> None:
            async with tenant_session(res.id) as s:
                await cases.assign(s, residential_id=res.id, actor_id=ctx.user.id, case_id=c.id,
                                   user_id=uuid.UUID(e.value) if e.value else None)
            await refresh.refresh()

        ui.select(members, label="Asignado a", clearable=True,
                  value=c.assigned_to_id.hex if c.assigned_to_id and c.assigned_to_id.hex in members else None,
                  on_change=set_assigned).classes("w-full").mark("case-assigned")
        if c.category == cases.RECEIPT_TYPE[0] and c.apartment_id and ctx.can("payments.create"):
            ui.separator()
            ui.label("Es un comprobante: registra el pago en la ficha del apartamento y luego marca el caso como "
                     "resuelto.").classes("text-sm muted")
            ui.button("Ir al apartamento", icon="payments",
                      on_click=lambda: ui.navigate.to(f"/apartamentos/{c.apartment_id}")).props("flat")


# ═══ Fotos (solo con sesión y permiso) ══════════════════════════════════


@app.get("/casos/foto/{document_id}")
async def case_photo(document_id: str) -> Response:
    try:
        doc_id = uuid.UUID(document_id)
    except ValueError:
        return Response(status_code=404)
    token = app.storage.user.get(TOKEN_KEY)
    async with platform_session() as s:
        ctx = await load_context(s, token, app.storage.user.get(RESIDENTIAL_KEY))
    if ctx is None or ctx.active is None or not ctx.session.mfa_passed or not ctx.can("cases.read"):
        return Response("No autorizado.", status_code=403)
    try:
        async with tenant_session(ctx.active.id) as s:
            doc = await cases.read_photo(s, ctx.active.id, doc_id)
        content = storage.read(doc.storage_key)
    except (CaseError, storage.StorageError, FileNotFoundError):
        return Response(status_code=404)
    return Response(content, media_type=doc.mime_type,
                    headers={"Cache-Control": "private, max-age=3600",
                             "Content-Disposition": f'inline; filename="{doc.file_name}"'})

