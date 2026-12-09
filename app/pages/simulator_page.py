"""Simulador del chatbot: probar la conversación de un residente sin conectar la API de WhatsApp.

Usa el mismo bot que el webhook real. Lo que se haga aquí es real dentro del sistema (los casos se
abren de verdad y quedan marcados como «Simulador»), pero no se envía nada a ningún teléfono.
"""

from __future__ import annotations

from nicegui import events, ui
from sqlalchemy import select

from app.db.enums import ConversationStatus, MessageDirection, RecordStatus
from app.db.models import Resident, WhatsAppContact, WhatsAppConversation
from app.db.session import tenant_session
from app.lib.dates import format_date
from app.modules.cases.service import Photo, format_when, now_utc
from app.modules.chatbot import flow
from app.modules.chatbot import service as bot
from app.modules.chatbot.messages import Inbound
from app.modules.residents.service import display_phone
from app.ui.components import back_link, dialog_actions, dialog_card, error_label
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell
from app.ui.theme import LINE, MUTED, PALM

WA_BG, WA_OUT, WA_IN = "#EFEAE2", "#D9FDD3", "#FFFFFF"


def _wa_id(phone: str | None) -> str | None:
    digits = "".join(c for c in (phone or "") if c.isdigit())
    return digits or None


@ui.page("/whatsapp/simulador")
async def simulator_page(residente: str | None = None) -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Simulador del chatbot", "/whatsapp"):
        if not require(ctx, "inbox.read") or ctx.active is None:
            return
        res = ctx.active
        back_link("WhatsApp", "/whatsapp")
        page_header("Simulador del chatbot",
                    "Escribe como si fueras un residente y comprueba qué responde el chatbot. Usa el mismo bot que "
                    "WhatsApp, pero no envía nada a ningún teléfono.")
        async with tenant_session(res.id) as s:
            people = (await s.scalars(select(Resident).where(
                Resident.residential_id == res.id, Resident.status == RecordStatus.ACTIVE)
                .order_by(Resident.full_name))).all()
            channel = await bot.simulator_channel(s, res.id)
        options = {}
        for p in people:
            wa = _wa_id(p.whatsapp_phone or p.phone)
            if wa:
                options[wa] = f"{p.full_name} · {display_phone(p.whatsapp_phone or p.phone)}"
        from app.modules.gas.service import gas_config

        for reader in gas_config(res).readers:
            options[reader.phone] = f"Lector de gas · {reader.name or 'sin nombre'} · +{reader.phone}"
        options["18090000000"] = "Número no registrado (+1 809-000-0000)"
        state = {"wa": residente if residente in options else next(iter(options)), "text": ""}

        async def conversation() -> WhatsAppConversation | None:
            async with tenant_session(res.id) as s:
                contact = await s.scalar(select(WhatsAppContact).where(
                    WhatsAppContact.residential_id == res.id, WhatsAppContact.wa_id == state["wa"]))
                if contact is None:
                    return None
                return await s.scalar(select(WhatsAppConversation).where(
                    WhatsAppConversation.residential_id == res.id, WhatsAppConversation.channel_id == channel.id,
                    WhatsAppConversation.contact_id == contact.id,
                    WhatsAppConversation.status != ConversationStatus.CLOSED))

        async def send(inbound: Inbound) -> None:
            await bot.receive(residential_id=res.id, channel_id=channel.id, wa_id=state["wa"], profile_name=None,
                              inbound=inbound, provider_message_id=None)
            chat.refresh()

        async def send_text() -> None:
            text = (state["text"] or "").strip()
            if not text:
                return
            state["text"] = ""
            box.set_value("")
            await send(Inbound("text", text=text))

        async def restart() -> None:
            conv = await conversation()
            if conv is not None:
                async with tenant_session(res.id) as s:
                    (await s.get(WhatsAppConversation, conv.id)).status = ConversationStatus.CLOSED
            chat.refresh()

        with ui.element("div").classes("w-full grid gap-6 items-start lg:grid-cols-[420px_1fr]"):
            with ui.column().classes("gap-3 w-full"):
                ui.select(options, label="Escribir como", value=state["wa"], with_input=True,
                          on_change=lambda e: (state.update(wa=e.value), chat.refresh())) \
                    .classes("w-full").props("outlined dense").mark("sim-who")
                with ui.column().classes("w-full rounded-[28px] p-3 gap-0 shadow-sm") \
                        .style(f"background:#1F2C33;border:1px solid {LINE}"):
                    with ui.row().classes("w-full items-center gap-3 px-3 py-2 text-white"):
                        ui.icon("account_circle", size="32px")
                        with ui.column().classes("gap-0 grow"):
                            ui.label(res.name).classes("font-semibold text-sm")
                            ui.label("Chatbot · simulador").classes("text-xs opacity-70")
                        ui.button(icon="restart_alt", on_click=restart).props("flat round dense color=white") \
                            .tooltip("Empezar una conversación nueva")
                    with ui.scroll_area().classes("w-full h-[560px] rounded-2xl").style(f"background:{WA_BG}") \
                            as scroller:
                        @ui.refreshable
                        async def chat() -> None:
                            conv = await conversation()
                            msgs = []
                            if conv is not None:
                                async with tenant_session(res.id) as s:
                                    msgs = await bot.conversation_messages(s, res.id, conv.id)
                            with ui.column().classes("w-full gap-2 p-3"):
                                if not msgs:
                                    ui.label("Escribe «Hola» para empezar.").classes(
                                        "self-center text-xs px-3 py-1 rounded-md").style("background:#FFF3C4")
                                last_day = None
                                for m in msgs:
                                    day = format_date(m.created_at)
                                    if day != last_day:
                                        ui.label(day).classes("self-center text-[11px] px-2 py-0.5 rounded-md") \
                                            .style("background:#E1F2FB;color:#54656F")
                                        last_day = day
                                    _bubble(m, res, send)
                            ui.timer(0.1, lambda: scroller.scroll_to(percent=1.0), once=True)

                        await chat()
                    with ui.row().classes("w-full items-center gap-2 pt-2 no-wrap"):
                        box = ui.input(placeholder="Mensaje").props("rounded outlined dense bg-color=white") \
                            .classes("grow").on("keydown.enter", send_text).mark("sim-input")
                        box.bind_value(state, "text")

                        async def on_file(e: events.UploadEventArguments) -> None:
                            content, name = await e.file.read(), e.file.name
                            uploader.reset()
                            attach.close()
                            caption, state["text"] = state["text"], ""  # lo escrito viaja como pie de foto
                            await send(Inbound("media", text=caption, media=[Photo(name, content)]))

                        # El menú va dentro del botón: así solo se abre con el clip, no al pulsar el cuadro de texto.
                        with ui.button(icon="attach_file").props("round flat color=white") \
                                .tooltip("Enviar foto o PDF. Lo que hayas escrito va como pie de foto."):
                            with ui.menu() as attach:
                                uploader = ui.upload(label="Foto o PDF", auto_upload=True, on_upload=on_file) \
                                    .props("accept=image/*,.pdf flat").classes("w-64 sim-upload")
                        ui.button(icon="send", on_click=send_text).props("round unelevated") \
                            .style(f"background:{PALM}").mark("sim-send")

            with ui.column().classes("panel w-full p-5 gap-3"):
                ui.label("Qué puedes probar").classes("text-base font-semibold")
                for title, text in [
                    ("Menú", "Escribe «Hola»: el bot responde con las opciones. En WhatsApp salen en una lista "
                             "(botón «Ver opciones»)."),
                    ("Reportar una avería", "Abre el formulario (en WhatsApp es un formulario nativo), elige el "
                                            "tipo, describe el problema y adjunta fotos. Recibirás el número de "
                                            "caso y el plazo de respuesta según la severidad."),
                    ("Hacer un pago", "Muestra cómo pagar, la referencia y lo pendiente. Después, envía una foto "
                                      "con el clip y quedará como comprobante en «Casos»."),
                    ("Consultar mi saldo", "Muestra lo pendiente, lo vencido y el próximo vencimiento, solo si ese "
                                           "residente tiene permiso para ver las finanzas del apartamento."),
                    ("Obras y proyectos", "Muestra las obras en marcha del residencial y de su edificio, con el "
                                          "avance y la última novedad publicada en «Proyectos»."),
                    ("Seguimiento", "Con un caso abierto, cualquier mensaje se anota en el caso. Las respuestas "
                                    "que escribas desde la ficha del caso aparecerán aquí."),
                ]:
                    with ui.column().classes("gap-0"):
                        ui.label(title).classes("font-semibold text-sm")
                        ui.label(text).classes("text-sm muted")
                ui.label("Los casos que abras aquí son reales dentro del sistema y quedan marcados como «Simulador».") \
                    .classes("text-xs muted pt-2")
                ui.button("Ver casos", icon="build_circle", on_click=lambda: ui.navigate.to("/casos")).props("flat")


def _bubble(m, res, send) -> None:
    incoming = m.direction == MessageDirection.INBOUND  # escrito por el «residente» (a la derecha)
    payload = {} if incoming else (m.payload or {})  # botones y formularios: solo en mensajes del bot
    with ui.column().classes("gap-1 max-w-[85%] " + ("self-end" if incoming else "self-start")) \
            .mark("sim-out" if not incoming else "sim-in"):
        body = m.body or ""
        if "buttons" in payload or "flow" in payload:
            body = body.rsplit("\n", 1)[0]  # los botones se dibujan aparte
        with ui.column().classes("gap-0 rounded-lg px-3 py-2 shadow-sm") \
                .style(f"background:{WA_IN if not incoming else WA_OUT}"):
            ui.label(body).classes("text-[14px] whitespace-pre-line")
            ui.label(format_when(m.created_at, res.timezone, now_utc()).replace("hoy a las ", "")) \
                .classes("text-[10px] self-end").style(f"color:{MUTED}")
        if "buttons" in payload:
            for bid, title in payload["buttons"]:
                ui.button(title, on_click=lambda b=bid, t=title: send(Inbound("button", button_id=b, text=t))) \
                    .props("unelevated no-caps color=white text-color=light-blue-9").classes("w-full rounded-lg") \
                    .mark(f"sim-btn-{bid}")
        if "flow" in payload:
            f = payload["flow"]
            ui.button(f["cta"], icon="list_alt", on_click=lambda f=f: _flow_dialog(f, send)) \
                .props("unelevated no-caps color=white text-color=light-blue-9").classes("w-full rounded-lg") \
                .mark("sim-flow")


def _flow_dialog(f: dict, send) -> None:
    """Dibuja el mismo formulario que se publica en Meta (ver app/modules/chatbot/flow.py)."""
    data = f.get("data") or {}
    state: dict = {"apartamento": None, "tipo": None, "lugar": "", "descripcion": ""}
    photos: list[Photo] = []
    dialog, card = dialog_card("Reportar una avería", "460px")
    with card:
        ui.label("Cuéntanos qué pasa y lo atenderemos lo antes posible.").classes("text-sm muted")
        if data.get("varios_apartamentos"):
            ui.select({o["id"]: o["title"] for o in data.get("apartamentos", [])}, label="Apartamento") \
                .bind_value(state, "apartamento").classes("w-full").mark("flow-apartamento")
        ui.select({o["id"]: o["title"] for o in data.get("tipos", [])}, label="Tipo de avería") \
            .bind_value(state, "tipo").classes("w-full").mark("flow-tipo")
        ui.input("¿Dónde es?", placeholder="Ej.: baño principal, pasillo del piso 3").props("maxlength=80") \
            .bind_value(state, "lugar").classes("w-full").mark("flow-lugar")
        ui.textarea("Describe el problema", placeholder="Qué pasa y desde cuándo").props("maxlength=600 autogrow") \
            .bind_value(state, "descripcion").classes("w-full").mark("flow-descripcion")
        count = ui.label(f"Fotos (opcional, hasta {flow.MAX_PHOTOS})").classes("text-sm muted")

        async def on_photo(e: events.UploadEventArguments) -> None:
            if len(photos) >= flow.MAX_PHOTOS:
                ui.notify(f"Máximo {flow.MAX_PHOTOS} fotos.", type="warning")
                return
            content, name = await e.file.read(), e.file.name
            photos.append(Photo(name, content))
            count.set_text(f"{len(photos)} foto(s) adjunta(s)")

        ui.upload(label="Añadir fotos", multiple=True, auto_upload=True, on_upload=on_photo,
                  max_files=flow.MAX_PHOTOS) \
            .props("accept=image/* flat bordered").classes("w-full sim-upload")
        error = error_label()

        async def submit() -> None:
            if not state["tipo"]:
                error.set_text("Elige el tipo de avería.")
                return
            if not (state["descripcion"] or "").strip():
                error.set_text("Describe el problema.")
                return
            dialog.close()
            payload = {k: v for k, v in state.items() if v}
            payload["flow_token"] = f.get("token")
            await send(Inbound("flow", flow_data=payload, media=list(photos)))

        dialog_actions(dialog, "Enviar reporte", submit, marker="flow-submit")
    dialog.open()

