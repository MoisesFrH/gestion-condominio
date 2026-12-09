"""Recorridos de interfaz: simulador del chatbot, lista y ficha de casos, configuración."""

from __future__ import annotations

from nicegui.testing import User
from sqlalchemy import select

from app.db.enums import TicketPriority, TicketStatus
from app.db.models import Residential, SupportTicket, TicketEvent, WhatsAppMessage
from app.db.session import platform_session, tenant_session
from app.modules.cases import service as cases
from tests.test_interfaz import _setup
from tests.test_interfaz_cuotas_whatsapp import _apartment_with_fee


async def test_simulador_reportar_averia_y_atender_el_caso(user: User) -> None:
    await _setup(user)
    res_id, apt_id, _ = await _apartment_with_fee()  # María Gómez, A-101, +1 809-555-0101

    await user.open("/whatsapp/simulador")
    await user.should_see("Escribe «Hola» para empezar.")
    user.find(marker="sim-input").type("Hola")
    user.find(marker="sim-send").click()
    await user.should_see(marker="sim-btn-averia")
    await user.should_see("Soy el asistente de")

    user.find(marker="sim-btn-averia").click()
    await user.should_see(marker="sim-flow")
    user.find(marker="sim-flow").click()
    await user.should_see(marker="flow-tipo")
    user.find(marker="flow-tipo").click()
    user.find("Fuga de agua o inundación").click()
    user.find(marker="flow-lugar").type("Baño principal")
    user.find(marker="flow-descripcion").type("Sale agua por debajo del lavamanos")
    user.find(marker="flow-submit").click()
    await user.should_see("Número de caso: C-0001")

    async with tenant_session(res_id) as s:
        case = await s.scalar(select(SupportTicket))
    assert case.priority == TicketPriority.URGENT and case.channel == "simulator" and case.apartment_id == apt_id

    # Lista de casos
    await user.open("/casos")
    await user.should_see("C-0001")
    await user.should_see("Fuga de agua o inundación")
    await user.should_see("Quedan 3 h")  # urgente: 4 h

    # Ficha: responder al residente y pasar a «En proceso»
    await user.open(f"/casos/{case.id}")
    await user.should_see("Sale agua por debajo del lavamanos")
    await user.should_see(marker="sla-panel")
    user.find(marker="case-message").type("Va el plomero en 30 minutos.")
    user.find(marker="case-send").click()
    await user.should_see("Mensaje enviado al residente.")
    await user.should_see("Respondido a tiempo")
    user.find(marker="case-status").click()
    user.find("En proceso").click()
    await user.should_see("Estado actualizado y residente avisado.")

    async with tenant_session(res_id) as s:
        case = await s.get(SupportTicket, case.id)
        kinds = [e.kind for e in (await s.scalars(select(TicketEvent).order_by(TicketEvent.created_at))).all()]
        bodies = [m.body for m in (await s.scalars(select(WhatsAppMessage).order_by(WhatsAppMessage.created_at)))]
    assert case.status == TicketStatus.IN_PROGRESS and case.first_response_at is not None
    assert kinds == ["created", "reply", "status", "notice"]
    assert any("Va el plomero en 30 minutos." in b for b in bodies)
    assert any("ya está en proceso" in b for b in bodies)

    # El residente lo ve en su conversación
    await user.open("/whatsapp/simulador")
    await user.should_see("ya está en proceso")


async def test_nuevo_caso_manual_y_panel(user: User) -> None:
    await _setup(user)
    res_id, apt_id, _ = await _apartment_with_fee()
    await user.open("/casos")
    await user.should_see("No hay casos abiertos.")
    user.find(marker="new-case").click()
    await user.should_see(marker="nc-type")
    user.find(marker="nc-apartment").click()
    user.find("A-101").click()
    user.find(marker="nc-type").click()
    user.find("Ascensor · alta").click()
    user.find(marker="nc-description").type("No baja del piso 3")
    user.find(marker="nc-save").click()
    await user.should_see("C-0001 · Ascensor")
    await user.should_see("Registrado por la administración")

    await user.open("/")
    await user.should_see(marker="cases-strip")
    await user.should_see("1 caso abierto")


async def test_configurar_plazos_y_tipos(user: User) -> None:
    await _setup(user)
    await user.open("/configuracion")
    await user.should_see("Casos y averías")
    await user.should_see("WhatsApp Business (API oficial)")
    await user.should_see("Sin conectar")
    user.find(marker="sla-urgent").clear().type("2")
    user.find(marker="save-case-config").click()
    await user.should_see("Tipos de avería y plazos guardados.")
    async with platform_session() as s:
        res = await s.scalar(select(Residential))
    assert cases.case_config(res).sla_hours["urgent"] == 2

    user.find(marker="wa-pnid").type("abc")
    user.find(marker="wa-waba").type("123")
    user.find(marker="wa-save").click()
    await user.should_see("Phone number ID")
