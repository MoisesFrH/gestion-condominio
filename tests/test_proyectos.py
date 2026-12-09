"""Proyectos del residencial: estado y avance, historial, aviso por WhatsApp y consulta en el chatbot."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from nicegui.testing import User
from sqlalchemy import select

from app.db.enums import CampaignStatus
from app.db.models import (
    Building,
    Campaign,
    CampaignRecipient,
    ProjectUpdate,
    Resident,
    ResidentialProject,
)
from app.db.session import tenant_session
from app.modules.chatbot.messages import Inbound
from app.modules.communications.service import Audience
from app.modules.projects import service as projects
from app.modules.projects.service import ProjectData, ProjectError
from tests.test_chatbot import TODAY, say
from tests.test_chatbot import w as w  # noqa: F401  (fixture)
from tests.test_interfaz import _setup
from tests.test_interfaz_cuotas_whatsapp import _apartment_with_fee


async def _new(w, **kw):
    async with tenant_session(w["res"]) as s:
        p = await projects.save_project(s, residential_id=w["res"], actor_id=w["admin"], today=TODAY,
                                        data=ProjectData(**{"name": "Pintura de los edificios", **kw}))
        return p.id


async def test_crear_publicar_avances_y_terminar(w):
    pid = await _new(w, end_date=TODAY + timedelta(days=30), budget_cents=185_000_000)
    async with tenant_session(w["res"]) as s:
        u = await projects.publish_update(s, residential_id=w["res"], actor_id=w["admin"], project_id=pid,
                                          body="Empezamos el lunes.", progress=10, today=TODAY)
        p = await s.get(ResidentialProject, pid)
        assert p.status == "in_progress" and p.progress == 10  # con avance, deja de estar planificado
        assert u.status == "in_progress" and u.progress == 10
        await projects.publish_update(s, residential_id=w["res"], actor_id=w["admin"], project_id=pid,
                                      body="Listo.", status="done", today=TODAY)
        p = await s.get(ResidentialProject, pid)
        assert p.status == "done" and p.progress == 100 and p.finished_on == TODAY
        d = await projects.get_project(s, w["res"], pid)
    assert [i.update.body for i in d.updates] == ["Listo.", "Empezamos el lunes."]
    assert d.created_by == "Ana"

    async with tenant_session(w["res"]) as s:
        assert [r.project.id for r in await projects.list_projects(s, w["res"], closed=True)] == [pid]
        assert await projects.list_projects(s, w["res"]) == []


async def test_validaciones(w):
    with pytest.raises(ProjectError, match="nombre"):
        await _new(w, name=" ")
    with pytest.raises(ProjectError, match="anterior al inicio"):
        await _new(w, start_date=TODAY, end_date=TODAY - timedelta(days=1))
    pid = await _new(w)
    async with tenant_session(w["res"]) as s:
        with pytest.raises(ProjectError, match="qué hay de nuevo"):
            await projects.publish_update(s, residential_id=w["res"], actor_id=w["admin"], project_id=pid,
                                          body="  ", today=TODAY)
        with pytest.raises(ProjectError, match="entre 0 y 100"):
            await projects.publish_update(s, residential_id=w["res"], actor_id=w["admin"], project_id=pid,
                                          body="x", progress=120, today=TODAY)


async def test_aviso_por_whatsapp_solo_a_quien_acepta_avisos_generales(w):
    pid = await _new(w, end_date=date(2026, 12, 29))
    async with tenant_session(w["res"]) as s:
        maria = await s.get(Resident, w["maria"])
        maria.marketing_opt_in = True
        u = await projects.publish_update(s, residential_id=w["res"], actor_id=w["admin"], project_id=pid,
                                          body="Terminamos la Torre A.", progress=40, today=TODAY)
        p = await s.get(ResidentialProject, pid)
        from app.db.models import Residential

        text = projects.whatsapp_text(await s.get(Residential, w["res"]), p, u.body)
        assert "*Pintura de los edificios*" in text and "Avance: 40 %" in text
        assert "29 de diciembre de 2026" in text
        c = await projects.send_update(s, residential_id=w["res"], actor_id=w["admin"], update_id=u.id, body=text,
                                       audience=Audience("all"), today=TODAY)
        recipients = (await s.scalars(select(CampaignRecipient).where(CampaignRecipient.campaign_id == c.id))).all()
        u = await s.get(ProjectUpdate, u.id)
    assert c.purpose == "general" and c.status == CampaignStatus.SENDING and u.campaign_id == c.id
    assert len(recipients) == 1 and recipients[0].body.startswith("Hola, María. Te contamos cómo va")
    assert c.skipped_count == 2  # Pedro y Pablo no aceptan avisos generales


async def test_sin_nadie_que_lo_reciba(w):
    pid = await _new(w)
    async with tenant_session(w["res"]) as s:
        u = await projects.publish_update(s, residential_id=w["res"], actor_id=w["admin"], project_id=pid,
                                          body="Hola", today=TODAY)
        with pytest.raises(ProjectError, match="Nadie recibiría"):
            await projects.send_update(s, residential_id=w["res"], actor_id=w["admin"], update_id=u.id,
                                       body="Hola, {nombre}.", audience=Audience("all"), today=TODAY)


async def test_chatbot_muestra_obras_del_residencial_y_de_su_edificio(w):
    async with tenant_session(w["res"]) as s:
        other = Building(residential_id=w["res"], code="B", name="Torre B")
        s.add(other)
        await s.flush()
        torre_a = await s.scalar(select(Building).where(Building.code == "A"))
        other_id, a_id = other.id, torre_a.id
    general = await _new(w, name="Parque infantil", status="in_progress", progress=35,
                         end_date=date(2027, 1, 18))
    await _new(w, name="Techo de la Torre A", building_id=a_id, start_date=date(2026, 12, 10))
    await _new(w, name="Techo de la Torre B", building_id=other_id, status="in_progress")
    await _new(w, name="Oculto", visible_to_residents=False, status="in_progress")
    await _new(w, name="Cancelado", status="cancelled")
    old = await _new(w, name="Cámaras viejas")
    async with tenant_session(w["res"]) as s:
        (await s.get(ResidentialProject, old)).status = "done"
        (await s.get(ResidentialProject, old)).finished_on = TODAY - timedelta(days=200)
        await projects.publish_update(s, residential_id=w["res"], actor_id=w["admin"], project_id=general,
                                      body="Ya está el piso de goma.", today=TODAY)

    reply = await say(w, "18095550101", Inbound("button", button_id="proyectos"))
    assert "*Parque infantil*\nEn curso, 35 % de avance. Terminación prevista: 18 de enero de 2027" in reply.body
    assert "Última novedad (" in reply.body and "): Ya está el piso de goma." in reply.body
    assert "*Techo de la Torre A* (Torre A)\nPlanificado, empieza el 10 de diciembre de 2026" in reply.body
    for hidden in ("Torre B", "Oculto", "Cancelado", "Cámaras viejas"):
        assert hidden not in reply.body
    assert reply.body.index("Parque infantil") < reply.body.index("Techo de la Torre A")  # en curso primero

    again = await say(w, "18095550101", Inbound("text", text="Obras"))
    assert again.body == reply.body


async def test_chatbot_sin_proyectos(w):
    reply = await say(w, "18095550101", Inbound("text", text="proyectos"))
    assert reply.body.startswith("Ahora mismo no hay obras ni proyectos en marcha en Las Palmas.")


# ─── interfaz ───────────────────────────────────────────────────────────


async def test_interfaz_crear_proyecto_publicar_y_avisar(user: User) -> None:
    await _setup(user)
    res_id, _, rid = await _apartment_with_fee()
    async with tenant_session(res_id) as s:
        (await s.get(Resident, rid)).marketing_opt_in = True

    await user.open("/proyectos")
    await user.should_see("No hay proyectos en marcha.")
    user.find(marker="new-project").click()
    await user.should_see(marker="pj-name")
    user.find(marker="pj-name").type("Remodelación del parque infantil")
    user.find(marker="pj-budget").type("650,000")
    user.find(marker="pj-save").click()
    await user.should_see(marker="pj-summary")
    await user.should_see("RD$ 650,000.00")
    await user.should_see("Todavía no hay avances publicados.")

    user.find(marker="pj-update-body").type("Ya retiramos los juegos viejos.")
    user.find(marker="pj-publish-btn").click()
    await user.should_see("Avisar a los residentes")
    await user.should_see("1 residente lo recibirá")
    user.find(marker="pj-send-go").click()
    await user.should_see("Proyecto: Remodelación del parque infantil")
    await user.should_see("Rosa Almonte")

    async with tenant_session(res_id) as s:
        p = await s.scalar(select(ResidentialProject))
        c = await s.scalar(select(Campaign))
    await user.open(f"/proyectos/{p.id}")
    await user.should_see("Ya retiramos los juegos viejos.")
    await user.should_see("WhatsApp: 0 de 1 enviados")
    assert c.name == "Proyecto: Remodelación del parque infantil"

    await user.open("/proyectos")
    await user.should_see("Remodelación del parque infantil")
    await user.should_see("Última novedad")


def test_fechas_largas():
    assert projects.long_date(date(2027, 1, 8)) == "8 de enero de 2027"
    assert projects.short_date(datetime(2026, 11, 21, 2, 0, tzinfo=UTC), "America/Santo_Domingo") == "20 nov"
