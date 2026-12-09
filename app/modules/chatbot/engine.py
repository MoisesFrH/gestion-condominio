"""Chatbot del residencial: menú con botones, reporte de averías, pagos y consulta de saldo.

No sabe nada del canal: recibe un ``Inbound`` y devuelve los mensajes a enviar. Lo usan el
webhook de la API de WhatsApp y el simulador del sistema, así que se comportan igual.
"""

from __future__ import annotations

import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.enums import MessagingProvider, TicketPriority
from app.db.models import (
    Apartment,
    ApartmentResident,
    MessagingChannel,
    Resident,
    Residential,
    SupportTicket,
    WhatsAppContact,
    WhatsAppConversation,
)
from app.lib.money import format_money
from app.modules.cases import service as cases
from app.modules.chatbot import flow
from app.modules.chatbot.messages import Buttons, FlowForm, Inbound, Outbound, Text

MENU = [("averia", "Reportar una avería"), ("pago", "Hacer un pago"), ("saldo", "Consultar mi saldo"),
        ("proyectos", "Obras y proyectos")]
PROJECT_WORDS = {"proyectos", "proyecto", "obras", "obra", "obras y proyectos"}
GREETINGS = {"hola", "menu", "inicio", "buenas", "buenos dias", "buenas tardes", "buenas noches", "opciones",
             "ayuda", "hi", "empezar", "volver"}
RECEIPT_WINDOW = timedelta(hours=24)  # tras «Hacer un pago», una foto se toma como comprobante


@dataclass
class Link:
    apartment_id: uuid.UUID
    number: str
    can_view_financials: bool
    is_billing_responsible: bool


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.strip().lower()).encode("ascii", "ignore").decode()
    return " ".join("".join(c for c in text if c.isalnum() or c.isspace()).split())


async def resident_links(session: AsyncSession, residential_id: uuid.UUID, resident_id: uuid.UUID) -> list[Link]:
    rows = (await session.execute(
        select(ApartmentResident, Apartment.number)
        .join(Apartment, Apartment.id == ApartmentResident.apartment_id)
        .where(ApartmentResident.residential_id == residential_id, ApartmentResident.resident_id == resident_id,
               ApartmentResident.end_date.is_(None))
        .order_by(Apartment.number)
    )).all()
    return [Link(link.apartment_id, number, link.can_view_financials, link.is_billing_responsible)
            for link, number in rows]


def _first_name(resident: Resident) -> str:
    return resident.full_name.split()[0] if resident.full_name else ""


GAS_OPTION = ("gas", "Mi lectura de gas")
GAS_WORDS = {"gas", "lectura", "lectura de gas", "mi gas", "mi lectura de gas"}


def options(residential: Residential) -> list[tuple[str, str]]:
    from app.modules.gas.service import gas_config

    return MENU + ([GAS_OPTION] if gas_config(residential).enabled else [])


def menu(residential: Residential, resident: Resident | None, intro: str | None = None) -> Buttons:
    hello = f"Hola, {_first_name(resident)}. " if resident else "Hola. "
    body = intro or f"{hello}Soy el asistente de {residential.name}. ¿En qué te puedo ayudar?"
    return Buttons(body, options(residential))


def _unknown(residential: Residential) -> Text:
    contact = f" {residential.contact_info}" if residential.contact_info else ""
    return Text(
        f"Hola. Este es el WhatsApp de {residential.name}. No encuentro tu número entre los residentes "
        f"registrados, así que no puedo darte información de ningún apartamento. Si vives aquí, pide a la "
        f"administración que registre este número.{contact}"
    )


async def _staff_channel(session: AsyncSession, residential_id: uuid.UUID) -> MessagingChannel | None:
    return await session.scalar(select(MessagingChannel).where(
        MessagingChannel.residential_id == residential_id, MessagingChannel.purpose == "staff",
        MessagingChannel.is_active.is_(True)))


async def _staff_only(session: AsyncSession, residential: Residential) -> Text:
    """Alguien que no es del personal escribe al número del personal."""
    main = await session.scalar(select(MessagingChannel).where(
        MessagingChannel.residential_id == residential.id, MessagingChannel.purpose == "residents",
        MessagingChannel.provider == MessagingProvider.WHATSAPP_CLOUD, MessagingChannel.is_active.is_(True)))
    to = f" escribe al {main.display_phone}" if main and main.display_phone else " escribe al número de los residentes"
    return Text(f"Este número de {residential.name} es solo para el personal y este teléfono no está registrado. "
                f"Si eres residente,{to}. Si trabajas aquí, pide a la administración que registre tu número.")


async def handle(
    session: AsyncSession, *, residential: Residential, conversation: WhatsAppConversation,
    contact: WhatsAppContact, resident: Resident | None, inbound: Inbound, now: datetime, channel_kind: str,
    channel_purpose: str = "residents",
) -> list[Outbound]:
    from app.modules.gas import bot as gas_bot
    from app.modules.gas.service import gas_config, reader_for

    reader = reader_for(residential, contact.wa_id)  # quien toma las lecturas del gas
    if channel_purpose == "staff":  # número del personal: solo lecturas del gas
        if reader is None:
            return [await _staff_only(session, residential)]
        if not gas_config(residential).enabled:
            return [Text("Ahora mismo no se están recibiendo lecturas del gas por WhatsApp. Consulta con la "
                         "administración.")]
        return await gas_bot.handle(session, residential=residential, conversation=conversation, contact=contact,
                                    inbound=inbound, now=now, reader=reader)
    if reader is not None and gas_config(residential).enabled:
        staff = await _staff_channel(session, residential.id)
        # Sin número del personal (o en el simulador), el lector manda las fotos a este mismo número.
        if staff is None or channel_kind == "simulator":
            return await gas_bot.handle(session, residential=residential, conversation=conversation,
                                        contact=contact, inbound=inbound, now=now, reader=reader)
        if resident is None:
            return [Text(f"Hola, {reader.name.split()[0]}. Las lecturas del gas se envían al número del personal"
                         + (f": {staff.display_phone}." if staff.display_phone else ".") +
                         " Este número es el de los residentes.")]
    if resident is None:
        return [_unknown(residential)]
    links = await resident_links(session, residential.id, resident.id)
    if not links:
        return [_unknown(residential)]
    state = dict(conversation.bot_state or {})

    if inbound.kind == "button":
        conversation.bot_state = None
        if inbound.button_id == "averia":
            return [_open_form(residential, conversation, links)]
        if inbound.button_id == "pago":
            return await _payment(session, residential, conversation, links, now)
        if inbound.button_id == "saldo":
            return await _balance(session, residential, links, now)
        if inbound.button_id == "proyectos":
            return [await _projects(session, residential, links, now)]
        if inbound.button_id == "gas":
            return [await _gas(session, residential, links)]
        return [menu(residential, resident)]

    if inbound.kind == "flow":
        conversation.bot_state = None
        return await _flow_reply(session, residential, conversation, resident, links, inbound, now, channel_kind)

    if inbound.kind == "media":
        until = state.get("receipt_until")
        if until and datetime.fromisoformat(until) >= now:
            return await _receipt(session, residential, conversation, resident, links, inbound, state, now,
                                  channel_kind)
        return [menu(residential, resident, intro=(
            "Recibí tu archivo. Si es un comprobante de pago, pulsa «Hacer un pago» y vuelve a enviarlo. "
            "Si es la foto de una avería, pulsa «Reportar una avería» y adjúntala en el formulario."))]

    if inbound.kind == "text" and _norm(inbound.text) in GAS_WORDS and options(residential)[-1] == GAS_OPTION:
        conversation.bot_state = None
        return [await _gas(session, residential, links)]

    if inbound.kind == "text" and _norm(inbound.text) in PROJECT_WORDS:
        conversation.bot_state = None
        return [await _projects(session, residential, links, now)]

    if inbound.kind == "text" and _norm(inbound.text) not in GREETINGS:
        case = await _recent_active_case(session, residential.id, conversation.id, now)
        if case is not None:
            await cases.record_resident_message(session, residential_id=residential.id, case_id=case.id,
                                                body=inbound.text.strip())
            return [Text(f"Anotamos tu mensaje en el caso {cases.case_code(case.number)}. "
                         "La administración lo verá ahí. Si necesitas otra cosa, escribe «menú».")]
    conversation.bot_state = None
    return [menu(residential, resident)]


# ─── proyectos ──────────────────────────────────────────────────────────


async def _projects(session: AsyncSession, residential: Residential, links: list[Link], now: datetime) -> Text:
    from app.modules.projects.service import resident_summary

    buildings = set((await session.scalars(select(Apartment.building_id).where(
        Apartment.residential_id == residential.id,
        Apartment.id.in_([link.apartment_id for link in links])))).all()) - {None}
    today = now.astimezone(ZoneInfo(residential.timezone)).date()
    return Text(await resident_summary(session, residential, buildings, today))


# ─── gas ────────────────────────────────────────────────────────────────


async def _gas(session: AsyncSession, residential: Residential, links: list[Link]) -> Buttons:
    from app.modules.gas.service import resident_summary

    allowed = [link.apartment_id for link in links if link.can_view_financials or link.is_billing_responsible]
    if not allowed:
        text = "Tu número no tiene permiso para consultar las cuentas de tu apartamento. Puede hacerlo el responsable de pago."
    else:
        text = await resident_summary(session, residential, allowed)
    return Buttons(text + "\n\n¿Quieres hacer algo más?", options(residential))


# ─── avería ─────────────────────────────────────────────────────────────


def _open_form(residential: Residential, conversation: WhatsAppConversation, links: list[Link]) -> FlowForm:
    cfg = cases.case_config(residential)
    data = flow.flow_data([(t.key, t.name) for t in cfg.active_types],
                          [(link.apartment_id.hex, link.number) for link in links])
    return FlowForm(
        body="Cuéntanos qué pasa: pulsa el botón, rellena el formulario y adjunta fotos si puedes. "
             "Te daremos un número de caso y el plazo de respuesta.",
        cta="Reportar avería", flow_token=conversation.id.hex, screen=flow.SCREEN, data=data,
    )


def _pick_apartment(links: list[Link], chosen: str | None) -> Link | None:
    if chosen:
        for link in links:
            if link.apartment_id.hex == chosen.replace("-", ""):
                return link
    return links[0] if len(links) == 1 else None


async def _flow_reply(session, residential, conversation, resident, links, inbound, now, channel_kind):
    data = inbound.flow_data or {}
    cfg = cases.case_config(residential)
    tipo = data.get("tipo")
    if cfg.type(tipo) is None or tipo == cases.RECEIPT_TYPE[0]:
        return [Text("No pudimos leer el tipo de avería. Vuelve a intentarlo, por favor."),
                menu(residential, resident)]
    link = _pick_apartment(links, data.get("apartamento"))
    try:
        case = await cases.open_case(
            session, residential=residential, category=tipo, description=data.get("descripcion"),
            location=data.get("lugar"), resident_id=resident.id, apartment_id=link.apartment_id if link else None,
            photos=inbound.media, channel=channel_kind, conversation_id=conversation.id, now=now,
        )
    except cases.CaseError as e:
        return [Text(f"No pudimos registrar el reporte: {e}"), menu(residential, resident)]
    severity = cases.SEVERITY_LABELS[TicketPriority(case.priority)].lower()
    hours = cfg.sla_hours[case.priority.value]
    lines = [
        "Recibimos tu reporte. Gracias por avisarnos.",
        "",
        f"Número de caso: {cases.case_code(case.number)}",
        f"Tipo: {case.category_name} (severidad {severity})",
    ]
    if link:
        lines.append(f"Apartamento: {link.number}")
    lines += [
        f"Te responderemos {cases.format_when(case.response_due_at, residential.timezone, now)} "
        f"como máximo ({_hours_text(hours)}).",
        "",
        "Te escribiremos por aquí con cada novedad.",
    ]
    if inbound.media_failed:
        lines.append("No pudimos recibir alguna de las fotos; si hace falta, te las pediremos.")
    return [Text("\n".join(lines))]


def _hours_text(hours: int) -> str:
    if hours % 24 == 0 and hours >= 24:
        days = hours // 24
        return f"{days} día" + ("s" if days != 1 else "")
    return f"{hours} hora" + ("s" if hours != 1 else "")


async def _recent_active_case(session: AsyncSession, residential_id: uuid.UUID, conversation_id: uuid.UUID,
                              now: datetime) -> SupportTicket | None:
    return await session.scalar(
        select(SupportTicket)
        .where(SupportTicket.residential_id == residential_id, SupportTicket.conversation_id == conversation_id,
               SupportTicket.status.in_(cases.ACTIVE), SupportTicket.created_at >= now - timedelta(days=14))
        .order_by(SupportTicket.created_at.desc()).limit(1)
    )


# ─── pagos y saldo ──────────────────────────────────────────────────────


async def _states(session, residential, links, now):
    from app.modules.ledger.service import account_states

    today = now.astimezone(ZoneInfo(residential.timezone)).date()
    return today, await account_states(session, residential.id, today)


async def _payment(session, residential, conversation, links, now) -> list[Outbound]:
    today, states = await _states(session, residential, links, now)
    lines = ["Para pagar tu cuota:"]
    if residential.payment_instructions:
        lines += ["", residential.payment_instructions]
    for link in links:
        lines.append("")
        lines.append(f"Apartamento {link.number}: usa «{link.number}» como referencia de la transferencia.")
        if link.can_view_financials or link.is_billing_responsible:
            st = states.get(link.apartment_id)
            if st and st.open_cents > 0:
                owed = f"Pendiente: {format_money(st.open_cents, residential.currency)}"
                if st.overdue_cents:
                    owed += f" (vencido: {format_money(st.overdue_cents, residential.currency)})"
                lines.append(owed + ".")
            else:
                lines.append("No tienes nada pendiente ahora mismo.")
    lines += ["", "Cuando hayas pagado, envíanos aquí una foto o PDF del comprobante y lo registramos."]
    conversation.bot_state = {"receipt_until": (now + RECEIPT_WINDOW).isoformat(),
                              "apartment_id": links[0].apartment_id.hex if len(links) == 1 else None}
    return [Text("\n".join(lines))]


async def _receipt(session, residential, conversation, resident, links, inbound, state, now, channel_kind):
    if not inbound.media:
        return [Text("No pudimos descargar el archivo. Vuelve a enviarlo, por favor.")]
    link = _pick_apartment(links, state.get("apartment_id"))
    case = await cases.open_case(
        session, residential=residential, category=cases.RECEIPT_TYPE[0],
        description=inbound.text or "Comprobante enviado por WhatsApp.", resident_id=resident.id,
        apartment_id=link.apartment_id if link else None, photos=inbound.media, channel=channel_kind,
        conversation_id=conversation.id, now=now,
    )
    conversation.bot_state = None
    return [Text(f"Recibimos tu comprobante (caso {cases.case_code(case.number)}). La administración lo revisará "
                 "y registrará el pago; te avisaremos por aquí.")]


async def _balance(session, residential, links, now) -> list[Outbound]:
    from app.modules.payments.service import open_invoices

    today, states = await _states(session, residential, links, now)
    cur = residential.currency
    blocks = []
    for link in links:
        if not (link.can_view_financials or link.is_billing_responsible):
            blocks.append(f"Apartamento {link.number}: tu número no tiene permiso para consultar sus finanzas. "
                          "Puede consultarlas el responsable de pago.")
            continue
        st = states.get(link.apartment_id)
        if st is None or st.open_cents <= 0:
            blocks.append(f"Apartamento {link.number}: estás al día, no tienes nada pendiente.")
            continue
        text = f"Apartamento {link.number}: pendiente {format_money(st.open_cents, cur)}."
        if st.overdue_cents:
            text += (f" Vencido: {format_money(st.overdue_cents, cur)} ({st.overdue_count} "
                     f"cuota{'s' if st.overdue_count != 1 else ''}).")
        upcoming = [i for i in await open_invoices(session, residential.id, link.apartment_id, today)
                    if not i.overdue]
        if upcoming:
            nxt = min(upcoming, key=lambda i: i.due_date)
            text += f" Próximo vencimiento: {format_money(nxt.open_cents, cur)} el {nxt.due_date:%d/%m/%Y}."
        blocks.append(text)
    return [Buttons("\n\n".join(blocks) + "\n\n¿Quieres hacer algo más?", options(residential))]
