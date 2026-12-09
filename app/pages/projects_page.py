"""Proyectos y obras del residencial: lista, ficha con avances y aviso a los residentes por WhatsApp."""

from __future__ import annotations

import uuid
from datetime import date

from nicegui import ui

from app.auth.service import AuthContext
from app.db.session import tenant_session
from app.lib.dates import format_date, today_in
from app.lib.money import format_money, to_cents
from app.modules.cases.service import format_when, now_utc
from app.modules.communications.service import Audience, preview_audience
from app.modules.projects import service as projects
from app.modules.projects.service import STATUS_LABELS, ProjectData, ProjectError
from app.modules.property.service import list_buildings
from app.ui.components import (
    back_link,
    badge,
    date_field,
    dialog_actions,
    dialog_card,
    empty_state,
    error_label,
    parse_date,
)
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import HIBISCUS, LINE, MANGO, MUTED, PALM

STATUS_COLORS = {"planned": "#2A78D6", "in_progress": MANGO, "paused": MUTED, "done": PALM, "cancelled": MUTED}


def status_badge(status: str) -> None:
    badge(STATUS_LABELS[status], STATUS_COLORS[status])


def is_late(p, today: date) -> bool:
    return p.status in projects.OPEN and p.end_date is not None and p.end_date < today


def progress_bar(value: int, *, height: int = 8, color: str = PALM) -> None:
    with ui.element("div").classes("w-full rounded-full overflow-hidden") \
            .style(f"height:{height}px;background:color-mix(in srgb, {color} 14%, white)"):
        ui.element("div").classes("h-full rounded-full").style(f"width:{max(0, min(100, value))}%;background:{color}")


def _dates_line(p) -> str:
    parts = []
    if p.start_date:
        parts.append(f"Inicio {format_date(p.start_date)}")
    if p.status == "done" and p.finished_on:
        parts.append(f"Terminado {format_date(p.finished_on)}")
    elif p.end_date:
        parts.append(f"Terminación prevista {format_date(p.end_date)}")
    return " · ".join(parts)


# ═══ Lista ══════════════════════════════════════════════════════════════


@ui.page("/proyectos")
async def projects_page() -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Proyectos", "/proyectos"):
        if not require(ctx, "projects.read") or ctx.active is None:
            return
        res = ctx.active
        with page_header("Proyectos", "Obras y mejoras del residencial: estado, avance y avisos a los residentes."):
            if ctx.can("projects.manage"):
                ui.button("Nuevo proyecto", icon="add", on_click=lambda: project_dialog(ctx, None)) \
                    .props("unelevated").mark("new-project")
        view = {"closed": False}

        @ui.refreshable
        async def area() -> None:
            today = today_in(res.timezone)
            now = now_utc()
            async with tenant_session(res.id) as s:
                rows = await projects.list_projects(s, res.id, closed=view["closed"])
            if not rows:
                if view["closed"]:
                    empty_state("Todavía no hay proyectos terminados.")
                else:
                    empty_state("No hay proyectos en marcha.",
                                "Crea uno para cada obra o mejora (pintura de edificios, parque, impermeabilización…). "
                                "Publica sus avances y avisa a los residentes por WhatsApp.")
                return
            with ui.element("div").classes("w-full grid gap-4 lg:grid-cols-2"):
                for r in rows:
                    _project_card(res, r, today, now)

        ui.toggle({False: "En marcha", True: "Terminados y cancelados"}, value=False,
                  on_change=lambda e: (view.update(closed=e.value), area.refresh())) \
            .props("no-caps unelevated toggle-color=primary").mark("project-view")
        await area()


def _project_card(res, r: projects.ProjectRow, today: date, now) -> None:
    p = r.project
    with ui.link(target=f"/proyectos/{p.id}").classes("no-underline text-[inherit] min-w-0").mark("project-card"):
        with ui.column().classes("panel w-full h-full p-5 gap-3 hover:shadow-md transition-shadow"):
            with ui.row().classes("w-full items-start justify-between gap-3 no-wrap"):
                with ui.column().classes("gap-0 min-w-0"):
                    ui.label(p.name).classes("text-lg font-semibold leading-snug")
                    where = " · ".join(x for x in (r.building or "Todo el residencial", p.location) if x)
                    ui.label(where).classes("text-sm muted truncate")
                with ui.row().classes("gap-1 shrink-0"):
                    if is_late(p, today):
                        badge("Atrasado", HIBISCUS)
                    status_badge(p.status)
            if p.status != "cancelled":
                with ui.column().classes("w-full gap-1"):
                    with ui.row().classes("w-full justify-between text-sm"):
                        ui.label("Avance").classes("muted")
                        ui.label(f"{p.progress} %").classes("font-semibold num")
                    progress_bar(p.progress, color=PALM if p.status != "paused" else MUTED)
            if _dates_line(p):
                ui.label(_dates_line(p)).classes("text-xs muted num")
            u = r.last_update
            if u:
                with ui.column().classes("w-full gap-0 rounded-lg px-3 py-2").style("background:var(--mist)"):
                    ui.label(f"Última novedad · {format_when(u.created_at, res.timezone, now)}") \
                        .classes("text-xs muted")
                    ui.label(u.body).classes("text-sm line-clamp-2")


# ═══ Crear / editar ═════════════════════════════════════════════════════


async def project_dialog(ctx: AuthContext, project_id: uuid.UUID | None, refresh=None) -> None:
    res = ctx.active
    async with tenant_session(res.id) as s:
        buildings = {b.id.hex: b.name for b in await list_buildings(s, res.id)}
        p = await projects.get_project_row(s, res.id, project_id) if project_id else None
    state = {
        "name": p.name if p else "", "description": (p.description or "") if p else "",
        "status": p.status if p else "planned", "progress": p.progress if p else 0,
        "building": p.building_id.hex if p and p.building_id else "all",
        "location": (p.location or "") if p else "", "contractor": (p.contractor or "") if p else "",
        "budget": f"{p.budget_cents / 100:.2f}" if p and p.budget_cents is not None else "",
        "visible": p.visible_to_residents if p else True,
    }
    with ui.context.client.content:  # fuera de las zonas que se refrescan
        dialog, card = dialog_card("Editar proyecto" if p else "Nuevo proyecto", "620px")
    with card:
        ui.input("Nombre", placeholder="Pintura de los edificios").bind_value(state, "name").classes("w-full") \
            .mark("pj-name")
        ui.textarea("Descripción (opcional)").bind_value(state, "description").classes("w-full") \
            .props("autogrow").mark("pj-description")
        with ui.element("div").classes("w-full grid sm:grid-cols-2 gap-x-4 gap-y-2"):
            ui.select({"all": "Todo el residencial"} | buildings, label="¿Dónde?", value=state["building"]) \
                .bind_value(state, "building").mark("pj-building")
            ui.input("Lugar (opcional)", placeholder="Parque infantil").bind_value(state, "location")
            ui.input("Contratista (opcional)").bind_value(state, "contractor")
            ui.input("Presupuesto (opcional)", placeholder="250,000.00").bind_value(state, "budget") \
                .props(f'prefix="{res.currency}"').mark("pj-budget")
            start = date_field("Fecha de inicio", p.start_date if p else None, marker="pj-start")
            end = date_field("Terminación prevista", p.end_date if p else None, marker="pj-end")
            ui.select(STATUS_LABELS, label="Estado").bind_value(state, "status").mark("pj-status")
            ui.number("Avance (%)", min=0, max=100, step=5, format="%.0f").bind_value(state, "progress") \
                .mark("pj-progress")
        ui.switch("Visible para los residentes en el chatbot de WhatsApp").bind_value(state, "visible")
        error = error_label()

        async def save() -> None:
            try:
                budget = to_cents(state["budget"]) if (state["budget"] or "").strip() else None
            except ValueError:
                error.set_text("Presupuesto no válido.")
                return
            try:
                data = ProjectData(
                    name=state["name"], description=state["description"], status=state["status"],
                    progress=int(state["progress"] or 0), building_id=None if state["building"] == "all" else state["building"], location=state["location"],
                    contractor=state["contractor"], budget_cents=budget, start_date=parse_date(start.value),
                    end_date=parse_date(end.value), visible_to_residents=state["visible"])
                async with tenant_session(res.id) as s:
                    saved = await projects.save_project(s, residential_id=res.id, actor_id=ctx.user.id, data=data,
                                                        today=today_in(res.timezone), project_id=project_id)
                    new_id = saved.id
            except (ProjectError, ValueError) as e:
                error.set_text(str(e))
                return
            dialog.close()
            if refresh is not None:
                await refresh.refresh()
            else:
                ui.navigate.to(f"/proyectos/{new_id}")

        dialog_actions(dialog, "Guardar" if p else "Crear proyecto", save, marker="pj-save")
    dialog.open()


# ═══ Ficha ══════════════════════════════════════════════════════════════


@ui.page("/proyectos/{project_id}")
async def project_detail_page(project_id: str) -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Proyecto", "/proyectos"):
        if not require(ctx, "projects.read") or ctx.active is None:
            return
        res = ctx.active
        try:
            pid = uuid.UUID(project_id)
        except ValueError:
            empty_state("Proyecto no encontrado.")
            return
        back_link("Proyectos", "/proyectos")

        @ui.refreshable
        async def body() -> None:
            today = today_in(res.timezone)
            now = now_utc()
            try:
                async with tenant_session(res.id) as s:
                    d = await projects.get_project(s, res.id, pid)
            except ProjectError as e:
                empty_state(str(e))
                return
            p = d.project
            sub = " · ".join(x for x in (d.building or "Todo el residencial", p.location) if x)
            with page_header(p.name, sub):
                with ui.row().classes("gap-2 items-center"):
                    if is_late(p, today):
                        badge("Atrasado", HIBISCUS)
                    status_badge(p.status)
                    if ctx.can("projects.manage"):
                        ui.button("Editar", icon="edit", on_click=lambda: project_dialog(ctx, p.id, body)) \
                            .props("flat").mark("pj-edit")

            with ui.element("div").classes("w-full grid gap-5 items-start lg:grid-cols-[1fr_340px]"):
                with ui.column().classes("gap-5 min-w-0"):
                    if ctx.can("projects.manage") and p.status not in ("done", "cancelled"):
                        _publish_panel(ctx, res, p, body)
                    _history_panel(ctx, res, d, now, body)
                with ui.column().classes("gap-5 min-w-0"):
                    _summary_panel(res, d, today)
                    from app.pages.expenses_page import linked_expenses_panel

                    await linked_expenses_panel(ctx, project_id=p.id, budget_cents=p.budget_cents)

        await body()


def _summary_panel(res, d: projects.ProjectDetail, today: date) -> None:
    p = d.project
    with ui.column().classes("panel w-full p-5 gap-3").mark("pj-summary"):
        with ui.row().classes("w-full items-end justify-between"):
            ui.label("Avance").classes("text-sm muted")
            ui.label(f"{p.progress} %").classes("text-[28px] leading-none font-bold num").mark("pj-progress-value")
        progress_bar(p.progress, height=10, color=PALM if p.status != "paused" else MUTED)
        if is_late(p, today):
            days = (today - p.end_date).days
            ui.label(f"Debía terminar hace {days} día{'s' if days != 1 else ''}.").classes("text-sm font-semibold") \
                .style(f"color:{HIBISCUS}")
        rows = [
            ("Estado", STATUS_LABELS[p.status]),
            ("Dónde", d.building or "Todo el residencial"),
            ("Lugar", p.location),
            ("Contratista", p.contractor),
            ("Presupuesto", format_money(p.budget_cents, res.currency) if p.budget_cents is not None else None),
            ("Inicio", format_date(p.start_date) if p.start_date else None),
            ("Terminación prevista", format_date(p.end_date) if p.end_date else None),
            ("Terminado", format_date(p.finished_on) if p.finished_on else None),
            ("En el chatbot", "Visible para los residentes" if p.visible_to_residents else "Oculto"),
        ]
        with ui.element("div").classes("grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 text-sm pt-1"):
            for label, value in rows:
                if value:
                    ui.label(label).classes("muted")
                    ui.label(value).classes("text-right num")
        if p.description:
            ui.label(p.description).classes("text-sm whitespace-pre-line rounded-lg p-3 w-full") \
                .style("background:var(--mist)")
        if d.created_by:
            ui.label(f"Creado por {d.created_by} el {format_date(p.created_at)}").classes("text-xs muted")


def _publish_panel(ctx, res, p, refresh) -> None:
    can_send = ctx.can("campaigns.manage")
    state = {"body": "", "progress": p.progress, "status": p.status, "notify": can_send}
    with ui.column().classes("panel w-full p-5 gap-3").mark("pj-publish"):
        ui.label("Publicar un avance").classes("text-base font-semibold")
        ui.textarea(placeholder="¿Qué hay de nuevo? Por ejemplo: «Terminamos de pintar el edificio 3. "
                                "La próxima semana seguimos con el 4.»") \
            .bind_value(state, "body").classes("w-full").props("outlined autogrow").mark("pj-update-body")
        with ui.row().classes("w-full items-center gap-4 flex-wrap"):
            with ui.column().classes("gap-0 grow min-w-[220px]"):
                pct = ui.label(f"Avance: {state['progress']} %").classes("text-sm muted")
                ui.slider(min=0, max=100, step=5, value=state["progress"],
                          on_change=lambda e: (state.update(progress=int(e.value)),
                                               pct.set_text(f"Avance: {int(e.value)} %"))) \
                    .props("label color=primary").mark("pj-update-progress")
            ui.select(STATUS_LABELS, label="Estado").bind_value(state, "status").classes("w-44") \
                .props("dense outlined").mark("pj-update-status")
        if can_send:
            ui.checkbox("Avisar a los residentes por WhatsApp").bind_value(state, "notify").mark("pj-update-notify")
        error = error_label()

        async def publish() -> None:
            try:
                async with tenant_session(res.id) as s:
                    u = await projects.publish_update(
                        s, residential_id=res.id, actor_id=ctx.user.id, project_id=p.id, body=state["body"],
                        today=today_in(res.timezone), progress=state["progress"], status=state["status"])
                    update_id = u.id
                    fresh = await projects.get_project_row(s, res.id, p.id)
            except ProjectError as e:
                error.set_text(str(e))
                return
            ui.notify("Avance publicado.", type="positive")
            if state["notify"]:
                await send_dialog(ctx, fresh, update_id, state["body"])
            await refresh.refresh()

        ui.button("Publicar avance", icon="campaign", on_click=publish).props("unelevated").mark("pj-publish-btn")


def _history_panel(ctx, res, d: projects.ProjectDetail, now, refresh) -> None:
    p = d.project
    with ui.column().classes("panel w-full p-5 gap-3"):
        ui.label("Historial").classes("text-base font-semibold")
        if not d.updates:
            ui.label("Todavía no hay avances publicados.").classes("text-sm muted")
        for item in d.updates:
            u = item.update
            with ui.column().classes("w-full gap-1 pb-3").style(f"border-bottom:1px solid {LINE}").mark("pj-update"):
                with ui.row().classes("w-full justify-between gap-2 text-xs muted"):
                    ui.label(f"{item.author or 'Administración'} · {format_when(u.created_at, res.timezone, now)}")
                    meta = []
                    if u.progress is not None:
                        meta.append(f"Avance {u.progress} %")
                    if u.status:
                        meta.append(f"Estado: {STATUS_LABELS[u.status]}")
                    ui.label(" · ".join(meta)).classes("num")
                ui.label(u.body).classes("text-[15px] whitespace-pre-line")
                if item.campaign_id:
                    with ui.row().classes("items-center gap-1 text-xs"):
                        ui.icon("check_circle", size="16px").style(f"color:{PALM}")
                        ui.link(f"WhatsApp: {item.sent_to} de {item.send_total} enviados",
                                f"/whatsapp/envios/{item.campaign_id}").mark("pj-sent-link")
                elif ctx.can("projects.manage") and ctx.can("campaigns.manage"):
                    async def again(u=u) -> None:
                        await send_dialog(ctx, p, u.id, u.body)
                    ui.button("Enviar por WhatsApp", icon="send", on_click=again) \
                        .props("flat dense no-caps size=sm").classes("self-start").mark("pj-send-update")
        ui.label(f"Proyecto creado el {format_date(p.created_at)}").classes("text-xs muted")


# ═══ Aviso por WhatsApp ═════════════════════════════════════════════════


def _plural(reason: str, n: int) -> str:
    text = reason[0].lower() + reason[1:]
    if n != 1:
        text = text.replace("no autoriza ", "no autorizan ").replace("no recibe ", "no reciben ") \
            .replace("residente inactivo", "residentes inactivos")
    return text


async def send_dialog(ctx: AuthContext, p, update_id: uuid.UUID, update_body: str) -> None:
    res = ctx.active
    today = today_in(res.timezone)
    async with tenant_session(res.id) as s:
        buildings = {b.id.hex: b.name for b in await list_buildings(s, res.id)}
    aud = projects.default_audience(p)
    state = {"target": aud.building_id or "all", "text": projects.whatsapp_text(res, p, update_body)}
    ready = False  # los cambios iniciales de los campos no refrescan la vista previa
    with ui.context.client.content:  # sobrevive al refresco de la ficha
        dialog, card = dialog_card("Avisar a los residentes", "620px")
    with card:
        ui.label("Se prepara un envío desde tu WhatsApp Web, igual que los recordatorios: abres cada chat con el "
                 "mensaje escrito y pulsas enviar. {nombre} se cambia por el nombre de cada residente.") \
            .classes("text-sm muted")
        ui.select({"all": "Todos los residentes"} | {k: f"Solo {v}" for k, v in buildings.items()},
                  label="Enviar a", on_change=lambda e: ready and preview.refresh()) \
            .bind_value(state, "target").classes("w-full").mark("pj-send-target")
        ui.textarea("Mensaje", on_change=lambda: ready and preview.refresh()).bind_value(state, "text") \
            .classes("w-full").props("autogrow outlined debounce=500").mark("pj-send-text")
        preview_box = ui.column().classes("w-full gap-1")
        error = error_label()

        def audience() -> Audience:
            return Audience("all") if state["target"] == "all" else Audience("building", building_id=state["target"])

        @ui.refreshable
        async def preview() -> None:
            try:
                async with tenant_session(res.id) as s:
                    pv = await preview_audience(s, res.id, audience(), state["text"], "general", today)
            except Exception as e:  # noqa: BLE001 — se muestra tal cual
                ui.label(str(e)).classes("text-sm").style(f"color:{HIBISCUS}")
                return
            n = len(pv.recipients)
            ui.label(f"{n} residente{'s' if n != 1 else ''} lo recibirá{'n' if n != 1 else ''}") \
                .classes("font-semibold").mark("pj-send-count")
            if pv.excluded:
                reasons: dict[str, int] = {}
                for x in pv.excluded:
                    reasons[x.reason] = reasons.get(x.reason, 0) + 1
                ui.label("No lo recibirán: " + " · ".join(f"{n} {_plural(r, n)}"
                                                          for r, n in sorted(reasons.items(), key=lambda t: -t[1]))) \
                    .classes("text-xs muted")
            go_btn.set_enabled(n > 0)

        async def go() -> None:
            try:
                async with tenant_session(res.id) as s:
                    c = await projects.send_update(s, residential_id=res.id, actor_id=ctx.user.id,
                                                   update_id=update_id, body=state["text"], audience=audience(),
                                                   today=today)
                    cid = c.id
            except ProjectError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.navigate.to(f"/whatsapp/envios/{cid}")

        with ui.row().classes("w-full justify-end gap-2"):
            ui.button("Ahora no", on_click=dialog.close).props("flat")
            go_btn = ui.button("Preparar envío", icon="send", on_click=go).props("unelevated").mark("pj-send-go")
    with preview_box:
        await preview()
    ready = True
    dialog.open()
