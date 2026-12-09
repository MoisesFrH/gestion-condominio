"""Recorridos de interfaz: cuotas y pagos, envío asistido por WhatsApp e informes."""

from __future__ import annotations

from datetime import date

from nicegui.testing import User
from sqlalchemy import func, select

from app.db.enums import ApartmentStatus, RecipientStatus
from app.db.models import (
    AccountMovement,
    Apartment,
    Building,
    CampaignRecipient,
    Invoice,
    Payment,
    Residential,
)
from app.db.session import platform_session, tenant_session
from app.lib.dates import first_of_month
from app.modules.property.service import FeeChange, set_monthly_fee
from app.modules.residents.service import LinkData, ResidentData, link_resident, save_resident
from tests.test_interfaz import _setup


async def _apartment_with_fee() -> tuple:
    async with platform_session() as s:
        res = await s.scalar(select(Residential))
        from app.db.models import User as DbUser
        admin = await s.scalar(select(DbUser))
    async with tenant_session(res.id) as s:
        b = Building(residential_id=res.id, code="A", name="Torre A")
        s.add(b)
        await s.flush()
        apt = Apartment(residential_id=res.id, building_id=b.id, number="A-101", floor=1,
                        status=ApartmentStatus.OCCUPIED)
        s.add(apt)
        await s.flush()
        await set_monthly_fee(s, residential_id=res.id, actor_id=admin.id, apartment_id=apt.id,
                              change=FeeChange(350000, 28, first_of_month(date.today())))
        r = await save_resident(s, residential_id=res.id, actor_id=admin.id,
                                data=ResidentData(full_name="Rosa Almonte", phone="8095550199", whatsapp_opt_in=True))
        await link_resident(s, residential_id=res.id, actor_id=admin.id, apartment_id=apt.id, resident_id=r.id,
                            data=LinkData("owner", True, True, True, True), today=date.today())
    return res.id, apt.id, r.id


async def test_generar_cuotas_y_registrar_pago(user: User) -> None:
    await _setup(user)
    res_id, apt_id, _ = await _apartment_with_fee()

    await user.open("/cuotas")
    user.find(marker="generate").click()
    await user.should_see(marker="generate-summary")
    await user.should_see("Se creará 1 cuota por RD$ 3,500.00.")
    user.find(marker="generate-confirm").click()
    await user.should_see("1 cuota")
    await user.should_see("Pendiente: RD$ 3,500.00")

    # Pago desde la ficha del apartamento (apartamento ya elegido)
    await user.open(f"/apartamentos/{apt_id}")
    user.find(marker="apt-pay").click()
    await user.should_see(marker="pay-amount")
    await user.should_see("Pendiente: RD$ 3,500.00")
    user.find(marker="pay-amount").type("5000")
    await user.should_see("Sobran RD$ 1,500.00, que quedan a favor.")
    user.find(marker="pay-save").click()
    await user.should_not_see(marker="pay-amount")

    async with tenant_session(res_id) as s:
        assert await s.scalar(select(func.count()).select_from(Payment)) == 1
        inv = await s.scalar(select(Invoice))
        balance = await s.scalar(select(func.sum(AccountMovement.amount_cents)))
    assert inv.paid_cents == 350000 and balance == -150000


async def test_envio_asistido_desde_la_ficha_del_residente(user: User) -> None:
    await _setup(user)
    res_id, _, resident_id = await _apartment_with_fee()
    await user.open(f"/whatsapp/nuevo?residente={resident_id.hex}&plantilla=estado")
    await user.should_see("1 mensaje listo para enviar")
    user.find(marker="prepare-send").click()
    await user.should_see(marker="current-name")
    await user.should_see("Rosa Almonte")
    user.find(marker="open-whatsapp").click()
    await user.should_see(marker="mark-sent")
    user.find(marker="mark-sent").click()
    await user.should_see("Envío terminado.")
    async with tenant_session(res_id) as s:
        rec = await s.scalar(select(CampaignRecipient))
    assert rec.status == RecipientStatus.SENT and rec.opened_at is not None
    assert rec.body.startswith("Hola, Rosa. Te compartimos el estado de cuenta del apartamento A-101")

    await user.open(f"/residentes/{resident_id}")
    await user.should_see("Mensajes enviados por WhatsApp")
    await user.should_see("Estado de cuenta")


async def test_enviado_y_abrir_siguiente(user: User) -> None:
    await _setup(user)
    res_id, apt_id, _ = await _apartment_with_fee()
    async with platform_session() as s:
        from app.db.models import User as DbUser
        admin = await s.scalar(select(DbUser))
    async with tenant_session(res_id) as s:
        r2 = await save_resident(s, residential_id=res_id, actor_id=admin.id,
                                 data=ResidentData(full_name="Luis Peña", phone="8095550200", whatsapp_opt_in=True))
        await link_resident(s, residential_id=res_id, actor_id=admin.id, apartment_id=apt_id, resident_id=r2.id,
                            data=LinkData("tenant", True, True, True, True), today=date.today())
    await user.open(f"/whatsapp/nuevo?apartamento={apt_id.hex}&plantilla=estado")
    await user.should_see("2 mensajes listos para enviar")
    user.find(marker="prepare-send").click()
    await user.should_see(marker="current-name")
    user.find(marker="open-whatsapp").click()
    await user.should_see(marker="mark-sent-next")
    user.find(marker="mark-sent-next").click()  # marca el 1.º y abre el chat del 2.º
    await user.should_see("Mensaje 2 de 2")
    # El 2.º ya está abierto: se puede marcar directamente, sin volver a pulsar «Abrir».
    await user.should_see(marker="mark-sent")
    user.find(marker="mark-sent").click()
    await user.should_see("Envío terminado.")
    async with tenant_session(res_id) as s:
        recs = (await s.scalars(select(CampaignRecipient))).all()
    assert len(recs) == 2 and all(r.status == RecipientStatus.SENT and r.opened_at for r in recs)


async def test_informes_se_muestran_y_descargan(user: User) -> None:
    await _setup(user)
    await _apartment_with_fee()
    for tipo, title in [("ocupacion", "Ocupación"), ("anual", f"Resumen anual {date.today().year}"),
                        ("pendientes", "Cuotas pendientes"), ("ingresos", "Ingresos"), ("morosidad", "Morosidad")]:
        await user.open(f"/informes?tipo={tipo}")
        await user.should_see(marker="rep-title")
        await user.should_see(title)
    await user.open("/informes?tipo=estado_cuenta")
    await user.should_see("Elige un apartamento.")
    user.find(marker="rep-pdf").click()  # deshabilitado: no debe fallar


async def test_grupo_y_publicacion(user: User) -> None:
    await _setup(user)
    await user.open("/whatsapp?tab=grupos")
    user.find(marker="new-group").click()
    await user.should_see(marker="group-name")
    user.find(marker="group-name").type("Vecinos Torre A")
    user.find(marker="group-save").click()
    await user.should_see(marker="new-post")  # recargada la página con el grupo guardado
    await user.should_see("Vecinos Torre A")
    user.find(marker="new-post").click()
    await user.should_see(marker="post-body")
    user.find(marker="post-body").clear().type("Corte de agua el sábado en {residencial}.")
    user.find(marker="post-save").click()
    await user.should_see(marker="post-published")
    await user.should_see("Corte de agua el sábado en Residencial Uno.")
    user.find(marker="post-published").click()
    await user.should_see("Publicado el")
