"""WhatsApp: envío asistido desde el WhatsApp Web del administrador, plantillas y grupos."""

from __future__ import annotations

import uuid

from nicegui import ui
from sqlalchemy import select

from app.auth.service import AuthContext
from app.db.enums import CampaignStatus, GroupPostStatus, RecipientStatus
from app.db.models import Apartment, MessageTemplate
from app.db.session import tenant_session
from app.lib.dates import format_date, today_in
from app.modules.communications.service import (
    AUDIENCES,
    PURPOSES,
    VARIABLES,
    Audience,
    CommunicationError,
    archive_group,
    cancel_send,
    create_send,
    delete_template,
    list_groups,
    list_sends,
    list_templates,
    mark_opened,
    mark_post_published,
    mark_result,
    posts_by_group,
    preview_audience,
    save_group,
    save_post,
    save_template,
    send_queue,
    template_purpose,
    whatsapp_web_url,
)
from app.modules.property.service import list_buildings
from app.modules.residents.service import display_phone, resident_options
from app.ui.components import (
    back_link,
    badge,
    confirm,
    dialog_actions,
    dialog_card,
    empty_state,
    error_label,
    section_header,
)
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import MANGO, MUTED, PALM

WA_TAB = "whatsapp_web"  # pestaña con nombre: todos los chats se abren en la misma
STATUS_LABELS = {
    CampaignStatus.SENDING: ("En curso", MANGO), CampaignStatus.COMPLETED: ("Terminado", PALM),
    CampaignStatus.CANCELLED: ("Cancelado", MUTED), CampaignStatus.DRAFT: ("Borrador", MUTED),
}


def bubble(text: str) -> None:
    """Mensaje con aspecto de burbuja de chat, para la vista previa."""
    ui.label(text).classes("text-sm whitespace-pre-line rounded-xl rounded-tr-sm px-4 py-3 max-w-[460px] "
                           "self-end shadow-sm").style("background:#DCF5E8;color:#17302B")


def how_it_works() -> None:
    with ui.row().classes("panel w-full p-4 gap-3 items-start no-wrap"):
        ui.icon("info", size="20px").style(f"color:{PALM}")
        ui.label("La plataforma prepara cada mensaje con los datos de cada residente y abre su chat en tu "
                 "WhatsApp Web con el texto ya escrito. Tú revisas y pulsas enviar. Los mensajes salen desde "
                 "el WhatsApp de la empresa y quedan registrados aquí. La primera vez, WhatsApp Web te pedirá "
                 "vincular el teléfono con un código QR.").classes("text-sm")


# ═══ Inicio ═════════════════════════════════════════════════════════════


@ui.page("/whatsapp")
async def whatsapp_page(tab: str = "envios") -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "WhatsApp", "/whatsapp"):
        if not require(ctx, "inbox.read") or ctx.active is None:
            return
        res = ctx.active
        with page_header("WhatsApp", "Mensajes a residentes y chatbot del residencial."):
            ui.button("Simulador del chatbot", icon="smartphone",
                      on_click=lambda: ui.navigate.to("/whatsapp/simulador")).props("flat").mark("open-simulator")
            if ctx.can("inbox.reply"):
                ui.button("Nuevo mensaje", icon="edit", on_click=lambda: ui.navigate.to("/whatsapp/nuevo")) \
                    .props("unelevated").mark("new-message")
        how_it_works()
        with ui.tabs(value={"plantillas": "Plantillas", "grupos": "Grupos"}.get(tab, "Envíos")) \
                .props("dense no-caps align=left active-color=primary indicator-color=primary") as tabs:
            t_sends, t_tpl, t_grp = ui.tab("Envíos"), ui.tab("Plantillas"), ui.tab("Grupos")
        with ui.tab_panels(tabs, value=tabs.value).classes("w-full bg-transparent"):
            with ui.tab_panel(t_sends).classes("p-0"):
                async with tenant_session(res.id) as s:
                    rows = await list_sends(s, res.id)
                if not rows:
                    empty_state("Todavía no has enviado mensajes.", "Empieza con «Nuevo mensaje».")
                else:
                    t = ui.table(rows=[{
                        "id": str(r.id), "name": r.name, "when": format_date(r.created_at), "who": r.created_by,
                        "purpose": PURPOSES.get(r.purpose, r.purpose),
                        "progress": f"{r.sent} de {r.total} enviados"
                                    + (f", {r.skipped} omitidos" if r.skipped else ""),
                        "status": STATUS_LABELS[r.status][0], "color": STATUS_LABELS[r.status][1],
                    } for r in rows], columns=[
                        {"name": "name", "label": "Envío", "field": "name", "align": "left"},
                        {"name": "when", "label": "Fecha", "field": "when", "align": "left"},
                        {"name": "who", "label": "Preparado por", "field": "who", "align": "left"},
                        {"name": "purpose", "label": "Tipo", "field": "purpose", "align": "left"},
                        {"name": "progress", "label": "Progreso", "field": "progress", "align": "left"},
                        {"name": "status", "label": "Estado", "field": "status", "align": "left"},
                    ], row_key="id", pagination={"rowsPerPage": 20}).classes("panel-flat w-full cursor-pointer") \
                        .props("flat")
                    t.add_slot("body-cell-status", """
                        <q-td :props="props"><span class="text-xs font-semibold px-2 py-0.5 rounded-md"
                          :style="{color: props.row.color, background: 'color-mix(in srgb, ' + props.row.color + ' 12%, white)'}">
                          {{ props.value }}</span></q-td>""")
                    t.on("rowClick", lambda e: ui.navigate.to(f"/whatsapp/envios/{e.args[1]['id']}"))
            with ui.tab_panel(t_tpl).classes("p-0"):
                await _templates_tab(ctx)
            with ui.tab_panel(t_grp).classes("p-0"):
                await _groups_tab(ctx)


# ═══ Plantillas ═════════════════════════════════════════════════════════


async def _templates_tab(ctx: AuthContext) -> None:
    res = ctx.active
    async with tenant_session(res.id) as s:
        templates = await list_templates(s, res.id)
    can = ctx.can("campaigns.manage")
    with ui.row().classes("w-full justify-between items-center pb-2"):
        ui.label("Textos reutilizables. Las palabras entre llaves, como {nombre} o {vencido}, se sustituyen por "
                 "los datos reales de cada residente.").classes("text-sm muted max-w-[70ch]")
        if can:
            ui.button("Nueva plantilla", icon="add", on_click=lambda: template_dialog(ctx, None)).props("flat") \
                .mark("new-template")
    with ui.element("div").classes("w-full grid md:grid-cols-2 gap-4"):
        for t in templates:
            with ui.column().classes("panel p-5 gap-2"):
                with section_header(t.name):
                    if can:
                        with ui.row().classes("gap-0"):
                            ui.button(icon="edit", on_click=lambda t=t: template_dialog(ctx, t)) \
                                .props("flat round dense size=sm")

                            async def remove(t=t) -> None:
                                async with tenant_session(res.id) as s:
                                    await delete_template(s, residential_id=res.id, actor_id=ctx.user.id,
                                                          template_id=t.id)
                                ui.navigate.to("/whatsapp?tab=plantillas")
                            ui.button(icon="delete_outline", on_click=lambda t=t, remove=remove: confirm(
                                f"Eliminar «{t.name}»", "Los envíos ya hechos con ella se conservan.", "Eliminar",
                                remove, danger=True)).props("flat round dense size=sm color=negative")
                badge(PURPOSES[template_purpose(t)], PALM if template_purpose(t) == "billing" else MUTED)
                ui.label(t.body).classes("text-sm whitespace-pre-line muted")


def template_dialog(ctx: AuthContext, t: MessageTemplate | None) -> None:
    res = ctx.active
    state = {"name": t.name if t else "", "body": t.body if t else "",
             "purpose": template_purpose(t) if t else "billing"}
    dialog, card = dialog_card("Editar plantilla" if t else "Nueva plantilla", "640px")
    with card:
        ui.input("Nombre").bind_value(state, "name").classes("w-full").mark("tpl-name")
        ui.toggle(PURPOSES).bind_value(state, "purpose").props("no-caps unelevated toggle-color=primary dense")
        body = ui.textarea("Mensaje").bind_value(state, "body").classes("w-full").props("autogrow").mark("tpl-body")
        _variable_chips(body)
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(res.id) as s:
                    await save_template(s, residential_id=res.id, actor_id=ctx.user.id, name=state["name"],
                                        body=state["body"], purpose=state["purpose"], template_id=t.id if t else None)
            except CommunicationError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.navigate.to("/whatsapp?tab=plantillas")

        dialog_actions(dialog, "Guardar", save, "tpl-save")
    dialog.open()


def _variable_chips(target: ui.textarea, allowed: set[str] | None = None) -> None:
    with ui.column().classes("gap-1"):
        ui.label("Insertar dato:").classes("text-xs muted")
        with ui.row().classes("gap-1 flex-wrap"):
            for key, label in VARIABLES.items():
                if allowed is not None and key not in allowed:
                    continue
                ui.button(label, on_click=lambda k=key: target.set_value((target.value or "") + "{" + k + "}")) \
                    .props("outline rounded dense no-caps size=sm color=primary").classes("text-xs px-2")


# ═══ Nuevo mensaje ══════════════════════════════════════════════════════


@ui.page("/whatsapp/nuevo")
async def compose_page(residente: str | None = None, apartamento: str | None = None,
                       audiencia: str | None = None, plantilla: str | None = None,
                       edificio: str | None = None) -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Nuevo mensaje", "/whatsapp"):
        if not require(ctx, "inbox.reply") or ctx.active is None:
            return
        res = ctx.active
        today = today_in(res.timezone)
        mass = ctx.can("campaigns.manage")
        async with tenant_session(res.id) as s:
            templates = await list_templates(s, res.id)
            residents = await resident_options(s, res.id)
            apartments = {a.id.hex: a.number for a in (await s.scalars(select(Apartment).where(
                Apartment.residential_id == res.id).order_by(Apartment.number))).all()}
            buildings = {b.id.hex: b.name for b in await list_buildings(s, res.id)}
        audiences = {k: v for k, v in AUDIENCES.items()
                     if k != "apartments" and (mass or k in ("resident", "apartment"))}
        if not buildings:
            audiences.pop("building", None)
        kind = audiencia if audiencia in audiences else ("apartment" if apartamento else "resident" if residente
                                                         else "overdue" if mass else "resident")
        tpl = next((t for t in templates if t.provider_name == plantilla), None)
        state = {
            "kind": kind, "resident": (residente or "").replace("-", "") or None,
            "apartment": (apartamento or "").replace("-", "") or None,
            "building": (edificio or "").replace("-", "") or None,
            "template": tpl.id.hex if tpl else None, "body": tpl.body if tpl else "",
            "purpose": template_purpose(tpl) if tpl else "billing", "name": tpl.name if tpl else "",
        }
        if state["building"] not in buildings:
            state["building"] = None
        if state["resident"]:
            state["resident"] = uuid.UUID(state["resident"]).hex if len(state["resident"]) == 32 else None

        back_link("WhatsApp", "/whatsapp")
        page_header("Nuevo mensaje", "Elige a quién, escribe el mensaje y revisa la vista previa.")
        with ui.element("div").classes("w-full grid lg:grid-cols-[1.1fr_1fr] gap-6 items-start"):
            with ui.column().classes("panel p-5 gap-4 min-w-0"):
                ui.label("Destinatarios").classes("text-base font-semibold")
                ui.select(audiences, label="Enviar a", value=state["kind"],
                          on_change=lambda e: (state.update(kind=e.value), who.refresh(), preview.refresh())) \
                    .classes("w-full").mark("aud-kind")

                @ui.refreshable
                def who() -> None:
                    k = state["kind"]
                    if k == "resident":
                        ui.select(residents, label="Residente", with_input=True, value=state["resident"],
                                  on_change=lambda e: (state.update(resident=e.value), preview.refresh())) \
                            .classes("w-full").mark("aud-resident")
                    elif k == "apartment":
                        ui.select(apartments, label="Apartamento", with_input=True, value=state["apartment"],
                                  on_change=lambda e: (state.update(apartment=e.value), preview.refresh())) \
                            .classes("w-full").mark("aud-apartment")
                    elif k == "building":
                        ui.select(buildings, label="Edificio", value=state["building"], with_input=True,
                                  on_change=lambda e: (state.update(building=e.value), preview.refresh())) \
                            .classes("w-full")
                    elif buildings:
                        ui.select(buildings, label="Solo del edificio (opcional)", value=state["building"],
                                  with_input=True, clearable=True,
                                  on_change=lambda e: (state.update(building=e.value), preview.refresh())) \
                            .classes("w-full").mark("aud-building")
                who()

                ui.separator()
                ui.label("Mensaje").classes("text-base font-semibold")

                def use_template(e) -> None:
                    t = next((t for t in templates if t.id.hex == e.value), None)
                    state["template"] = e.value
                    if t:
                        body.set_value(t.body)
                        state["purpose"] = template_purpose(t)
                        state["name"] = t.name
                        purpose_toggle.set_value(state["purpose"])

                ui.select({t.id.hex: t.name for t in templates}, label="Plantilla (opcional)", clearable=True,
                          value=state["template"], on_change=use_template).classes("w-full").mark("tpl-select")
                body = ui.textarea("Texto", value=state["body"],
                                   on_change=lambda e: (state.update(body=e.value), preview.refresh())) \
                    .classes("w-full").props("autogrow debounce=500").mark("msg-body")
                _variable_chips(body)
                purpose_toggle = ui.toggle(PURPOSES, value=state["purpose"],
                                           on_change=lambda e: (state.update(purpose=e.value), preview.refresh())) \
                    .props("no-caps unelevated toggle-color=primary dense")
                ui.label("Los avisos generales solo llegan a quien autorizó avisos no relacionados con pagos.") \
                    .classes("text-xs muted -mt-2")
                ui.input("Nombre del envío (para el historial)", value=state["name"],
                         on_change=lambda e: state.update(name=e.value)).classes("w-full")

            with ui.column().classes("panel p-5 gap-3 min-w-0 lg:sticky lg:top-4"):
                ui.label("Vista previa").classes("text-base font-semibold")
                error = error_label()

                @ui.refreshable
                async def preview() -> None:
                    error.set_text("")
                    if not (state["body"] or "").strip():
                        empty_state("Escribe el mensaje o elige una plantilla.")
                        return
                    aud = Audience(state["kind"], state["resident"], state["apartment"], state["building"])
                    try:
                        async with tenant_session(res.id) as s:
                            p = await preview_audience(s, res.id, aud, state["body"], state["purpose"], today)
                    except CommunicationError as e:
                        empty_state(str(e))
                        return
                    n = len(p.recipients)
                    ui.label(f"{n} mensaje{'s' if n != 1 else ''} listo{'s' if n != 1 else ''} para enviar") \
                        .classes("font-semibold").mark("preview-count")
                    if p.recipients:
                        first = p.recipients[0]
                        ui.label(f"Ejemplo: {first.name} ({', '.join(first.apartments) or 'sin apartamento'}), "
                                 f"{display_phone(first.phone)}").classes("text-xs muted")
                        with ui.column().classes("w-full rounded-lg p-3 items-end").style("background:#EFEAE2"):
                            bubble(first.body)
                    if p.excluded:
                        with ui.expansion(f"{len(p.excluded)} no lo recibirán").classes("w-full text-sm") \
                                .props("dense").style(f"color:{MANGO}"):
                            for x in p.excluded:
                                with ui.row().classes("w-full justify-between text-sm no-wrap gap-3"):
                                    ui.label(x.name).classes("truncate")
                                    ui.label(x.reason).classes("muted shrink-0 text-right")

                    async def go() -> None:
                        try:
                            async with tenant_session(res.id) as s:
                                c = await create_send(
                                    s, residential_id=res.id, actor_id=ctx.user.id, name=state["name"], audience=aud,
                                    body=state["body"], purpose=state["purpose"], today=today,
                                    template_id=uuid.UUID(state["template"]) if state["template"] else None)
                        except CommunicationError as e:
                            error.set_text(str(e))
                            return
                        ui.navigate.to(f"/whatsapp/envios/{c.id}")

                    if p.recipients:
                        ui.button(f"Preparar envío ({n})", icon="send", on_click=go).props("unelevated") \
                            .classes("w-full").mark("prepare-send")

                await preview()


# ═══ Envío en curso ═════════════════════════════════════════════════════


@ui.page("/whatsapp/envios/{campaign_id}")
async def send_page(campaign_id: str) -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Envío", "/whatsapp"):
        if not require(ctx, "inbox.read") or ctx.active is None:
            return
        res = ctx.active
        try:
            cid = uuid.UUID(campaign_id)
            async with tenant_session(res.id) as s:
                await send_queue(s, res.id, cid)
        except (ValueError, CommunicationError):
            back_link("WhatsApp", "/whatsapp")
            empty_state("Este envío no existe en el residencial seleccionado.")
            return
        can_send = ctx.can("inbox.reply")
        back_link("WhatsApp", "/whatsapp")

        @ui.refreshable
        async def view() -> None:
            async with tenant_session(res.id) as s:
                c, items = await send_queue(s, res.id, cid)
            pending = [i for i in items if i.status == RecipientStatus.PENDING]
            done = len(items) - len(pending)
            with page_header(c.name, f"{PURPOSES.get(c.purpose, '')}, preparado el {format_date(c.created_at)}"):
                if pending and can_send:
                    async def cancel() -> None:
                        async with tenant_session(res.id) as s:
                            await cancel_send(s, residential_id=res.id, actor_id=ctx.user.id, campaign_id=cid)
                        await view.refresh()
                    ui.button("Cancelar envío", on_click=lambda: confirm(
                        "Cancelar el envío", f"Los {len(pending)} mensajes pendientes no se enviarán.",
                        "Cancelar envío", cancel, danger=True)).props("flat color=negative")
            with ui.column().classes("w-full gap-1"):
                sent = sum(1 for i in items if i.status == RecipientStatus.SENT)
                ui.label(f"{sent} enviados de {len(items)}"
                         + (f", {done - sent} omitidos" if done - sent else "")
                         + (f". {c.skipped_count} excluidos al preparar (sin consentimiento, sin número…)"
                            if c.skipped_count else "")).classes("text-sm muted").mark("send-progress")
                with ui.element("div").classes("w-full h-2 rounded-full overflow-hidden").style("background:var(--line)"):
                    pct = round(done / len(items) * 100) if items else 100
                    ui.element("div").classes("h-full rounded-full").style(f"width:{pct}%;background:{PALM}")

            with ui.element("div").classes("w-full grid lg:grid-cols-[1fr_1fr] gap-6 items-start"):
                with ui.column().classes("panel p-5 gap-3 min-w-0"):
                    if not pending:
                        ui.icon("task_alt", size="36px").style(f"color:{PALM}")
                        ui.label("Envío terminado.").classes("text-lg font-semibold")
                        ui.label("Todos los mensajes están marcados. Puedes cerrar la pestaña de WhatsApp Web.") \
                            .classes("muted")
                    elif not can_send:
                        empty_state("Solo puede enviar quien tenga permiso para responder por WhatsApp.")
                    else:
                        await _current_card(ctx, pending[0], done + 1, len(items), view.refresh,
                                            next_item=pending[1] if len(pending) > 1 else None)
                with ui.column().classes("panel p-5 gap-1 min-w-0"):
                    ui.label("Destinatarios").classes("text-base font-semibold pb-1")
                    for i in items:
                        with ui.row().classes("w-full items-center gap-3 py-1.5 no-wrap") \
                                .style("border-top:1px solid var(--line)"):
                            icon, color = {RecipientStatus.SENT: ("check_circle", PALM),
                                           RecipientStatus.SKIPPED: ("block", MUTED)}.get(
                                i.status, ("schedule", MANGO))
                            ui.icon(icon, size="18px").style(f"color:{color}")
                            with ui.column().classes("gap-0 grow min-w-0"):
                                ui.label(i.name).classes("text-sm font-medium truncate")
                                ui.label(f"{i.apartments}, {display_phone(i.phone)}"
                                         + (f". {i.skip_reason}" if i.skip_reason else "")).classes("text-xs muted truncate")
                            if i.status == RecipientStatus.SENT and i.sent_at:
                                ui.label(format_date(i.sent_at)).classes("text-xs muted num")

        await view()


OPEN_TODO = f"background:{PALM};color:#fff;border:1px solid {PALM}"
OPEN_DONE = f"background:transparent;color:{PALM};border:1px solid {PALM}"


async def _current_card(ctx: AuthContext, item, position: int, total: int, refresh, next_item=None) -> None:
    res = ctx.active
    state = {"opened": item.opened}
    url = whatsapp_web_url(item.phone, item.body)
    ui.label(f"Mensaje {position} de {total}").classes("text-sm muted")
    ui.label(item.name).classes("text-xl font-bold").mark("current-name")
    ui.label(f"{item.apartments}, {display_phone(item.phone)}").classes("text-sm muted num")
    with ui.column().classes("w-full rounded-lg p-3 items-end").style("background:#EFEAE2"):
        bubble(item.body)

    async def opened() -> None:
        async with tenant_session(res.id) as s:
            await mark_opened(s, residential_id=res.id, recipient_id=item.id)
        state["opened"] = True
        after_open.set_visibility(True)
        open_box.style(replace=OPEN_DONE)
        open_text.set_text("Volver a abrir en WhatsApp Web")

    async def result(sent: bool) -> None:
        async with tenant_session(res.id) as s:
            await mark_result(s, residential_id=res.id, actor_id=ctx.user.id, recipient_id=item.id, sent=sent,
                              reason=None if sent else "No se pudo enviar")
        await refresh()

    # Enlace real (no window.open desde el servidor): el navegador no lo bloquea y siempre usa la misma pestaña.
    # Sin rel="noopener": con él, Chrome abre una pestaña nueva cada vez en lugar de reutilizar la de WhatsApp.
    with ui.element("a").props(f'href="{url}" target="{WA_TAB}"') \
            .classes("w-full no-underline").on("click", opened).mark("open-whatsapp"):
        # Una vez abierto, el botón principal pasa a ser «Enviado, abrir siguiente»; este queda en segundo plano.
        with ui.row().classes("w-full items-center justify-center gap-2 rounded-lg py-3 font-semibold") \
                .style(OPEN_DONE if state["opened"] else OPEN_TODO) as open_box:
            ui.icon("open_in_new", size="20px")
            open_text = ui.label("Volver a abrir en WhatsApp Web" if state["opened"] else "Abrir en WhatsApp Web")

    async def sent_and_next() -> None:
        # Un solo clic: marca este como enviado y deja el siguiente como abierto (el enlace ya lo abre
        # en la misma pestaña de WhatsApp Web). Al refrescar, la tarjeta del siguiente sale lista para marcar.
        async with tenant_session(res.id) as s:
            await mark_result(s, residential_id=res.id, actor_id=ctx.user.id, recipient_id=item.id, sent=True)
            await mark_opened(s, residential_id=res.id, recipient_id=next_item.id)
        await refresh()

    with ui.column().classes("w-full gap-2") as after_open:
        ui.label("¿Lo enviaste?").classes("text-sm")
        if next_item is not None:
            # Enlace real con el chat del siguiente: el navegador lo abre sin bloquearlo.
            next_url = whatsapp_web_url(next_item.phone, next_item.body)
            with ui.element("a").props(f'href="{next_url}" target="{WA_TAB}"') \
                    .classes("w-full no-underline").on("click", sent_and_next).mark("mark-sent-next"):
                with ui.row().classes("w-full items-center justify-center gap-2 rounded-lg py-3 text-white "
                                      "font-semibold").style(f"background:{PALM}"):
                    ui.icon("fast_forward", size="20px")
                    ui.label(f"Enviado, abrir siguiente ({next_item.name.split()[0]})")
        with ui.row().classes("w-full gap-2 items-center"):
            if next_item is None:
                ui.button("Sí, enviado", icon="check", on_click=lambda: result(True)) \
                    .props("unelevated").mark("mark-sent")
            else:
                ui.button("Enviado, hacer una pausa", icon="pause", on_click=lambda: result(True)) \
                    .props("flat dense color=grey-8").mark("mark-sent")
            ui.button("No se pudo", on_click=lambda: result(False)).props("flat dense color=grey-8") \
                .mark("mark-skip")
    after_open.set_visibility(state["opened"])
    with ui.row().classes("w-full gap-2"):
        ui.button("Copiar mensaje", icon="content_copy",
                  on_click=lambda: (ui.clipboard.write(item.body), ui.notify("Mensaje copiado"))) \
            .props("flat dense size=sm color=grey-8")
        if not state["opened"]:
            ui.button("Saltar", on_click=lambda: result(False)).props("flat dense size=sm color=grey-8")


# ═══ Grupos ═════════════════════════════════════════════════════════════


async def _groups_tab(ctx: AuthContext) -> None:
    res = ctx.active
    can = ctx.can("campaigns.manage")
    async with tenant_session(res.id) as s:
        groups = await list_groups(s, res.id)
        posts = await posts_by_group(s, res.id)
    with ui.row().classes("w-full justify-between items-center pb-2"):
        ui.label("WhatsApp no permite que una aplicación escriba en grupos normales. Aquí preparas el texto y "
                 "lo publicas tú: «Copiar texto», abre el grupo y pégalo.").classes("text-sm muted max-w-[70ch]")
        if can:
            ui.button("Añadir grupo", icon="group_add", on_click=lambda: group_dialog(ctx, None)).props("flat") \
                .mark("new-group")
    if not groups:
        empty_state("No hay grupos registrados.", "Añade los grupos de WhatsApp del residencial para preparar "
                                                  "publicaciones y llevar registro de lo publicado.")
        return
    for g in groups:
        with ui.column().classes("panel w-full p-5 gap-3"):
            with section_header(g.name, g.audience_note or g.description):
                with ui.row().classes("gap-1"):
                    if g.invite_link:
                        with ui.element("a").props(f'href="{g.invite_link}" target="{WA_TAB}"') \
                                .classes("no-underline"):
                            ui.button("Abrir grupo", icon="open_in_new").props("flat dense")
                    if can:
                        ui.button("Preparar publicación", icon="edit_note",
                                  on_click=lambda g=g: post_dialog(ctx, g.id, g.name)).props("flat dense") \
                            .mark("new-post")
                        with ui.button(icon="more_vert").props("flat round dense"):
                            with ui.menu():
                                ui.menu_item("Editar", on_click=lambda g=g: group_dialog(ctx, g))

                                async def arch(g=g) -> None:
                                    async with tenant_session(res.id) as s:
                                        await archive_group(s, residential_id=res.id, actor_id=ctx.user.id,
                                                            group_id=g.id)
                                    ui.navigate.to("/whatsapp?tab=grupos")
                                ui.menu_item("Quitar de la lista", on_click=lambda g=g, arch=arch: confirm(
                                    f"Quitar «{g.name}»", "Se conserva el historial de publicaciones.", "Quitar", arch))
            group_posts = posts.get(g.id, [])
            if not group_posts:
                ui.label("Sin publicaciones preparadas.").classes("text-sm muted")
            for p in group_posts[:5]:
                with ui.row().classes("w-full gap-3 items-start no-wrap py-2").style("border-top:1px solid var(--line)"):
                    ui.label(p.body).classes("text-sm whitespace-pre-line grow min-w-0")
                    with ui.column().classes("gap-1 items-end shrink-0"):
                        if p.status == GroupPostStatus.PUBLISHED_MANUALLY:
                            badge(f"Publicado el {format_date(p.published_at)}", PALM)
                        else:
                            badge("Por publicar", MANGO)
                        ui.button("Copiar texto", icon="content_copy",
                                  on_click=lambda p=p: (ui.clipboard.write(p.body), ui.notify("Texto copiado"))) \
                            .props("flat dense size=sm")
                        if p.status != GroupPostStatus.PUBLISHED_MANUALLY and can:
                            async def published(p=p) -> None:
                                async with tenant_session(res.id) as s:
                                    await mark_post_published(s, residential_id=res.id, actor_id=ctx.user.id,
                                                              post_id=p.id)
                                ui.navigate.to("/whatsapp?tab=grupos")
                            ui.button("Marcar como publicado", on_click=published).props("flat dense size=sm") \
                                .mark("post-published")


def group_dialog(ctx: AuthContext, g) -> None:
    res = ctx.active
    state = {"name": g.name if g else "", "description": g.description if g else "",
             "link": g.invite_link if g else "", "note": g.audience_note if g else ""}
    dialog, card = dialog_card("Editar grupo" if g else "Añadir grupo", "520px")
    with card:
        ui.input("Nombre del grupo").bind_value(state, "name").classes("w-full").mark("group-name")
        ui.input("Para quién es", placeholder="Todos los propietarios, Torre B…").bind_value(state, "note").classes("w-full")
        ui.input("Enlace de invitación (opcional)", placeholder="https://chat.whatsapp.com/…") \
            .bind_value(state, "link").classes("w-full")
        ui.label("En WhatsApp: abre el grupo → Información → Invitar mediante enlace → Copiar enlace.") \
            .classes("text-xs muted -mt-2")
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(res.id) as s:
                    await save_group(s, residential_id=res.id, actor_id=ctx.user.id, name=state["name"],
                                     description=state["description"], invite_link=state["link"],
                                     audience_note=state["note"], group_id=g.id if g else None)
            except CommunicationError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.navigate.to("/whatsapp?tab=grupos")

        dialog_actions(dialog, "Guardar", save, "group-save")
    dialog.open()


async def post_dialog(ctx: AuthContext, group_id: uuid.UUID, group_name: str) -> None:
    res = ctx.active
    async with tenant_session(res.id) as s:
        templates = [t for t in await list_templates(s, res.id) if template_purpose(t) == "general"]
    state = {"body": templates[0].body if templates else ""}
    dialog, card = dialog_card(f"Publicación para {group_name}", "600px")
    with card:
        ui.label("En un grupo lo leen todos: no incluyas datos de pagos ni datos personales.") \
            .classes("text-sm muted -mt-2")
        body = ui.textarea("Mensaje").bind_value(state, "body").classes("w-full").props("autogrow").mark("post-body")
        _variable_chips(body, allowed={"residencial", "contacto", "como_pagar"})
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(res.id) as s:
                    await save_post(s, residential_id=res.id, actor_id=ctx.user.id, group_id=group_id, body=state["body"])
            except CommunicationError as e:
                error.set_text(str(e))
                return
            dialog.close()
            ui.navigate.to("/whatsapp?tab=grupos")

        dialog_actions(dialog, "Guardar", save, "post-save")
    dialog.open()
