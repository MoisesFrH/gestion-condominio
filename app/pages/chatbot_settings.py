"""Configuración del chatbot: tipos de avería con su severidad, plazos de respuesta y conexión con Meta."""

from __future__ import annotations

from nicegui import ui

from app.auth.service import AuthContext
from app.config import get_settings
from app.db.models import Residential
from app.db.session import tenant_session
from app.modules.cases import service as cases
from app.modules.cases.service import SEVERITY_LABELS, SEVERITY_ORDER, CaseError, CaseType
from app.modules.chatbot import flow
from app.modules.chatbot import service as bot
from app.ui.components import badge, error_label, section_header
from app.ui.theme import MUTED, PALM

# Sin esto, el navegador rellena estos campos con el email y la contraseña guardados para entrar.
NO_AUTOFILL = 'autocomplete="off" data-lpignore="true" data-1p-ignore'


async def cases_section(ctx: AuthContext) -> None:
    res = ctx.active
    async with tenant_session(res.id) as s:
        cfg = cases.case_config(await s.get(Residential, res.id))
    rows = [{"key": t.key, "name": t.name, "severity": t.severity, "active": t.active} for t in cfg.types]
    sla = dict(cfg.sla_hours)

    with ui.column().classes("panel w-full p-5 gap-3"):
        section_header("Casos y averías",
                       "Tipos que el residente elige en el formulario de WhatsApp. La severidad de cada tipo "
                       "fija el plazo de respuesta.")
        ui.label("Plazo de respuesta por severidad (horas)").classes("text-sm font-semibold pt-1")
        with ui.row().classes("gap-3 flex-wrap"):
            for p in SEVERITY_ORDER:
                ui.number(SEVERITY_LABELS[p], value=sla[p.value], min=1, max=1440, step=1, format="%.0f",
                          on_change=lambda e, k=p.value: sla.__setitem__(k, int(e.value or 1))) \
                    .props("dense outlined suffix=h").classes("w-32").mark(f"sla-{p.value}")

        @ui.refreshable
        def table() -> None:
            with ui.column().classes("w-full gap-0"):
                with ui.row().classes("w-full gap-3 text-xs muted px-1 pb-1 no-wrap"):
                    ui.label("Tipo de avería (máx. 30 caracteres)").classes("grow")
                    ui.label("Severidad").classes("w-36 shrink-0")
                    ui.label("Activo").classes("w-16 shrink-0")
                for row in rows:
                    with ui.row().classes("w-full gap-3 items-center py-1 no-wrap") \
                            .style("border-top:1px solid var(--line)"):
                        ui.input(value=row["name"], on_change=lambda e, r=row: r.__setitem__("name", e.value)) \
                            .props("dense borderless maxlength=30").classes("grow")
                        ui.select({p.value: SEVERITY_LABELS[p] for p in SEVERITY_ORDER}, value=row["severity"],
                                  on_change=lambda e, r=row: r.__setitem__("severity", e.value)) \
                            .props("dense borderless").classes("w-36 shrink-0")
                        ui.checkbox(value=row["active"], on_change=lambda e, r=row: r.__setitem__("active", e.value)) \
                            .classes("w-16 shrink-0")

        table()

        def add() -> None:
            rows.append({"key": "", "name": "", "severity": "normal", "active": True})
            table.refresh()

        error = error_label()

        async def save() -> None:
            existing = {r["key"] for r in rows if r["key"]}
            for r in rows:
                if not r["key"] and (r["name"] or "").strip():
                    r["key"] = cases.new_type_key(r["name"], existing)
                    existing.add(r["key"])
            types = [CaseType(r["key"], r["name"] or "", r["severity"], r["active"]) for r in rows]
            try:
                async with tenant_session(res.id) as s:
                    await cases.save_case_config(s, residential_id=res.id, actor_id=ctx.user.id, types=types,
                                                 sla_hours=sla)
            except CaseError as e:
                error.set_text(str(e))
                return
            error.set_text("")
            ui.notify("Tipos de avería y plazos guardados.", type="positive")

        with ui.row().classes("gap-2"):
            ui.button("Añadir tipo", icon="add", on_click=add).props("flat")
            ui.button("Guardar", on_click=save).props("unelevated").mark("save-case-config")
        ui.label("Los cambios se aplican a los casos nuevos; los abiertos conservan su plazo.") \
            .classes("text-xs muted")


async def whatsapp_section(ctx: AuthContext) -> None:
    res = ctx.active
    async with tenant_session(res.id) as s:
        data, has_token = await bot.channel_settings(s, await s.get(Residential, res.id))
    settings = get_settings()
    webhook = settings.app_url.rstrip("/") + "/webhooks/whatsapp"
    ready = bool(data.phone_number_id and has_token and data.active)

    with ui.column().classes("panel w-full p-5 gap-3"):
        with section_header("WhatsApp Business (API oficial)",
                            "Conecta el número del residencial para que el chatbot reciba y responda mensajes."):
            badge("Conectado" if ready else "Sin conectar", PALM if ready else MUTED)
        with ui.element("div").classes("grid gap-3 md:grid-cols-2 w-full"):
            ui.input("Número que ven los residentes", placeholder="+1 809-555-0100") \
                .bind_value(data, "display_phone").props(NO_AUTOFILL)
            ui.input("Phone number ID").bind_value(data, "phone_number_id").props(NO_AUTOFILL).mark("wa-pnid")
            ui.input("WhatsApp Business Account ID").bind_value(data, "business_account_id") \
                .props(NO_AUTOFILL).mark("wa-waba")
            ui.input("Token de acceso permanente", password=True, password_toggle_button=True,
                     placeholder="Guardado (déjalo vacío para conservarlo)" if has_token else "") \
                .bind_value(data, "access_token").props('autocomplete="new-password"').mark("wa-token")
            ui.input("Flow ID del formulario de averías").bind_value(data, "flow_id").props(NO_AUTOFILL) \
                .mark("wa-flow")
            ui.checkbox("Chatbot activo").bind_value(data, "active")
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(res.id) as s:
                    await bot.save_channel(s, residential=await s.get(Residential, res.id), actor_id=ctx.user.id,
                                           data=data)
            except bot.ChannelError as e:
                error.set_text(str(e))
                return
            data.access_token = ""
            error.set_text("")
            ui.notify("Conexión con WhatsApp guardada.", type="positive")

        with ui.row().classes("gap-2 items-center flex-wrap"):
            ui.button("Guardar", on_click=save).props("unelevated").mark("wa-save")
            async def publish() -> None:
                pub.props("loading")
                try:
                    flow_id = await bot.publish_flow(res.id, ctx.user.id)
                except bot.ChannelError as e:
                    error.set_text(str(e))
                    return
                finally:
                    pub.props(remove="loading")
                data.flow_id = flow_id
                error.set_text("")
                ui.notify(f"Formulario de averías publicado en Meta (Flow ID {flow_id}).", type="positive")

            pub = ui.button("Publicar formulario de averías en Meta", icon="cloud_upload", on_click=publish) \
                .props("flat").mark("wa-publish-flow")
            ui.button("Descargar formulario para Meta (JSON)", icon="download",
                      on_click=lambda: ui.download.content(flow.flow_json_text(), "formulario_averias.json")) \
                .props("flat")
            ui.button("Probar en el simulador", icon="smartphone",
                      on_click=lambda: ui.navigate.to("/whatsapp/simulador")).props("flat")
        with ui.column().classes("gap-1 text-sm rounded-lg p-3 w-full").style("background:var(--mist)"):
            ui.label("Datos para la configuración del webhook en Meta").classes("font-semibold")
            ui.label(f"URL de devolución de llamada: {webhook}").classes("num")
            token_ok = bool(settings.whatsapp_verify_token and settings.whatsapp_app_secret)
            ui.label("Token de verificación y clave secreta de la app: se configuran en el servidor "
                     "(WHATSAPP_VERIFY_TOKEN y WHATSAPP_APP_SECRET)" +
                     (", ya están definidos." if token_ok else ". Todavía no están definidos.")) \
                .classes("muted")
            ui.label("Suscríbete al campo «messages». La guía paso a paso está en docs/WHATSAPP.md.").classes("muted")


async def staff_section(ctx: AuthContext) -> None:
    """Segundo número: el del personal que manda las lecturas del gas."""
    from app.modules.gas.service import gas_config

    res = ctx.active
    async with tenant_session(res.id) as s:
        live = await s.get(Residential, res.id)
        data, has_token = await bot.channel_settings(s, live, purpose="staff")
        _, main_token = await bot.channel_settings(s, live)
    readers = gas_config(res).readers
    ready = bool(data.phone_number_id and has_token and data.active)

    with ui.column().classes("panel w-full p-5 gap-3").mark("wa-staff"):
        with section_header("Número del personal (lecturas del gas)",
                            "Un segundo número de WhatsApp solo para los empleados que mandan las fotos de los "
                            "contadores. Cada lectura queda con el nombre de quien la envió."):
            badge("Conectado" if ready else "Sin conectar", PALM if ready else MUTED)
        with ui.element("div").classes("grid gap-3 md:grid-cols-2 w-full"):
            ui.input("Número del personal", placeholder="+1 809-555-0199") \
                .bind_value(data, "display_phone").props(NO_AUTOFILL).mark("wa-staff-phone")
            ui.input("Phone number ID").bind_value(data, "phone_number_id").props(NO_AUTOFILL) \
                .mark("wa-staff-pnid")
            ui.input("WhatsApp Business Account ID").bind_value(data, "business_account_id") \
                .props(NO_AUTOFILL).mark("wa-staff-waba")
            placeholder = ("Guardado (déjalo vacío para conservarlo)" if has_token else
                           "Vacío: se usa el mismo del número de los residentes" if main_token else "")
            ui.input("Token de acceso permanente", password=True, password_toggle_button=True,
                     placeholder=placeholder).bind_value(data, "access_token") \
                .props('autocomplete="new-password"').mark("wa-staff-token")
            ui.checkbox("Activo").bind_value(data, "active")
        if readers:
            ui.label("Empleados registrados: " + ", ".join(r.label for r in readers) + ". Se cambian en Gas → "
                     "Configuración.").classes("text-sm muted")
        else:
            ui.label("Todavía no hay empleados registrados. Añádelos con su nombre y WhatsApp en Gas → "
                     "Configuración.").classes("text-sm").style("color:#B26B00")
        error = error_label()

        async def save() -> None:
            try:
                async with tenant_session(res.id) as s:
                    await bot.save_channel(s, residential=await s.get(Residential, res.id), actor_id=ctx.user.id,
                                           data=data, purpose="staff")
            except bot.ChannelError as e:
                error.set_text(str(e))
                return
            data.access_token = ""
            error.set_text("")
            ui.notify("Número del personal guardado.", type="positive")

        ui.button("Guardar", on_click=save).props("unelevated").mark("wa-staff-save")
        ui.label("En Meta va en la misma app y usa la misma URL de webhook que el número de los residentes; el "
                 "sistema los distingue por el Phone number ID.").classes("text-xs muted")
