"""Proyectos y obras del residencial: estado, avance, actualizaciones y aviso a los residentes.

Cada actualización queda en el historial del proyecto. Si la administración la envía por
WhatsApp, se prepara un envío asistido (``communications.create_send``) como aviso general:
solo llega a quien autorizó avisos no relacionados con pagos.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.db.models import Building, Campaign, ProjectUpdate, Residential, ResidentialProject, User
from app.lib.dates import MONTHS_ES, MONTHS_ES_SHORT
from app.modules.communications.service import Audience, CommunicationError, create_send

STATUS_LABELS = {
    "planned": "Planificado",
    "in_progress": "En curso",
    "paused": "Pausado",
    "done": "Terminado",
    "cancelled": "Cancelado",
}
OPEN = ("planned", "in_progress", "paused")


class ProjectError(Exception):
    """Error mostrado tal cual al usuario."""


def long_date(d: date | None) -> str:
    return f"{d.day} de {MONTHS_ES[d.month - 1]} de {d.year}" if d else ""


def short_date(d: date | datetime | None, tz: str | None = None) -> str:
    if d is None:
        return ""
    if isinstance(d, datetime) and tz:
        d = (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(ZoneInfo(tz))
    return f"{d.day} {MONTHS_ES_SHORT[d.month - 1]}"


@dataclass
class ProjectData:
    name: str
    description: str | None = None
    status: str = "planned"
    progress: int = 0
    building_id: uuid.UUID | None = None
    location: str | None = None
    contractor: str | None = None
    budget_cents: int | None = None
    start_date: date | None = None
    end_date: date | None = None
    visible_to_residents: bool = True


def _clean(text: str | None) -> str | None:
    return (text or "").strip() or None


def _check(data: ProjectData) -> None:
    if not (data.name or "").strip():
        raise ProjectError("Ponle un nombre al proyecto.")
    if data.status not in STATUS_LABELS:
        raise ProjectError("Estado no válido.")
    if not 0 <= int(data.progress or 0) <= 100:
        raise ProjectError("El avance debe estar entre 0 y 100 %.")
    if data.budget_cents is not None and data.budget_cents < 0:
        raise ProjectError("El presupuesto no puede ser negativo.")
    if data.start_date and data.end_date and data.end_date < data.start_date:
        raise ProjectError("La fecha prevista de terminación es anterior al inicio.")


async def _building(session: AsyncSession, residential_id: uuid.UUID, building_id) -> uuid.UUID | None:
    if not building_id:
        return None
    b = await session.get(Building, uuid.UUID(str(building_id)))
    if b is None or b.residential_id != residential_id:
        raise ProjectError("Edificio no encontrado.")
    return b.id


def _apply_status(p: ResidentialProject, status: str, today: date) -> None:
    p.status = status
    if status == "done":
        p.progress = 100
        p.finished_on = p.finished_on or today
    else:
        p.finished_on = None


async def save_project(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, data: ProjectData, today: date,
    project_id: uuid.UUID | None = None,
) -> ResidentialProject:
    _check(data)
    building_id = await _building(session, residential_id, data.building_id)
    if project_id:
        p = await get_project_row(session, residential_id, project_id)
        before = {"status": p.status, "progress": p.progress}
    else:
        p = ResidentialProject(residential_id=residential_id, created_by_id=actor_id)
        session.add(p)
        before = None
    p.name, p.description = data.name.strip(), _clean(data.description)
    p.progress = int(data.progress or 0)
    p.building_id, p.location, p.contractor = building_id, _clean(data.location), _clean(data.contractor)
    p.budget_cents, p.start_date, p.end_date = data.budget_cents, data.start_date, data.end_date
    p.visible_to_residents = bool(data.visible_to_residents)
    _apply_status(p, data.status, today)
    await session.flush()
    await audit(session, action="project.update" if before else "project.create", entity_type="project",
                entity_id=p.id, residential_id=residential_id, actor_user_id=actor_id, before=before,
                after={"name": p.name, "status": p.status, "progress": p.progress})
    return p


async def get_project_row(session: AsyncSession, residential_id: uuid.UUID, project_id) -> ResidentialProject:
    p = await session.get(ResidentialProject, uuid.UUID(str(project_id)))
    if p is None or p.residential_id != residential_id:
        raise ProjectError("Proyecto no encontrado.")
    return p


async def publish_update(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, project_id, body: str,
    today: date, progress: int | None = None, status: str | None = None,
) -> ProjectUpdate:
    """Añade una novedad al historial y, si se indica, cambia el avance o el estado."""
    p = await get_project_row(session, residential_id, project_id)
    body = (body or "").strip()
    if not body:
        raise ProjectError("Escribe qué hay de nuevo en el proyecto.")
    if progress is not None and not 0 <= int(progress) <= 100:
        raise ProjectError("El avance debe estar entre 0 y 100 %.")
    if status is not None and status not in STATUS_LABELS:
        raise ProjectError("Estado no válido.")
    new_status = status if status and status != p.status else None
    if progress is not None:
        p.progress = int(progress)
    if new_status:
        _apply_status(p, new_status, today)
    elif progress is not None and p.status == "planned" and p.progress > 0:
        p.status, new_status = "in_progress", "in_progress"  # empezó la obra
    u = ProjectUpdate(residential_id=residential_id, project_id=p.id, body=body, actor_user_id=actor_id,
                      progress=p.progress, status=new_status, created_at=datetime.now(UTC))
    session.add(u)
    p.updated_at = u.created_at
    await session.flush()
    await audit(session, action="project.progress", entity_type="project", entity_id=p.id,
                residential_id=residential_id, actor_user_id=actor_id,
                after={"progress": p.progress, "status": p.status})
    return u


# ─── consultas ──────────────────────────────────────────────────────────


@dataclass
class ProjectRow:
    project: ResidentialProject
    building: str | None
    last_update: ProjectUpdate | None
    updates: int


async def list_projects(session: AsyncSession, residential_id: uuid.UUID, *, closed: bool = False
                        ) -> list[ProjectRow]:
    q = select(ResidentialProject, Building.name).outerjoin(Building, Building.id == ResidentialProject.building_id) \
        .where(ResidentialProject.residential_id == residential_id)
    q = q.where(ResidentialProject.status.not_in(OPEN) if closed else ResidentialProject.status.in_(OPEN))
    rows = (await session.execute(q)).all()
    ids = [p.id for p, _ in rows]
    counts: dict[uuid.UUID, int] = {}
    last: dict[uuid.UUID, ProjectUpdate] = {}
    if ids:
        counts = dict((await session.execute(
            select(ProjectUpdate.project_id, func.count()).where(
                ProjectUpdate.residential_id == residential_id, ProjectUpdate.project_id.in_(ids))
            .group_by(ProjectUpdate.project_id))).all())
        for u in (await session.scalars(select(ProjectUpdate).where(
                ProjectUpdate.residential_id == residential_id, ProjectUpdate.project_id.in_(ids))
                .order_by(ProjectUpdate.created_at))).all():
            last[u.project_id] = u
    out = [ProjectRow(p, b, last.get(p.id), counts.get(p.id, 0)) for p, b in rows]
    order = {"in_progress": 0, "paused": 1, "planned": 2, "done": 3, "cancelled": 4}
    out.sort(key=lambda r: (order[r.project.status],
                            -(r.last_update.created_at.timestamp() if r.last_update else 0),
                            r.project.name.lower()))
    if closed:
        out.sort(key=lambda r: r.project.finished_on or date.min, reverse=True)
    return out


async def project_counts(session: AsyncSession, residential_id: uuid.UUID) -> dict[str, int]:
    return dict((await session.execute(
        select(ResidentialProject.status, func.count()).where(ResidentialProject.residential_id == residential_id)
        .group_by(ResidentialProject.status))).all())


@dataclass
class UpdateItem:
    update: ProjectUpdate
    author: str | None
    sent_to: int | None = None  # residentes a los que se envió por WhatsApp
    send_total: int | None = None
    campaign_id: uuid.UUID | None = None


@dataclass
class ProjectDetail:
    project: ResidentialProject
    building: str | None
    created_by: str | None
    updates: list[UpdateItem] = field(default_factory=list)


async def get_project(session: AsyncSession, residential_id: uuid.UUID, project_id) -> ProjectDetail:
    p = await get_project_row(session, residential_id, project_id)
    building = (await session.get(Building, p.building_id)).name if p.building_id else None
    creator = (await session.get(User, p.created_by_id)).name if p.created_by_id else None
    d = ProjectDetail(p, building, creator)
    rows = (await session.execute(
        select(ProjectUpdate, User.name, Campaign)
        .outerjoin(User, User.id == ProjectUpdate.actor_user_id)
        .outerjoin(Campaign, Campaign.id == ProjectUpdate.campaign_id)
        .where(ProjectUpdate.residential_id == residential_id, ProjectUpdate.project_id == p.id)
        .order_by(ProjectUpdate.created_at.desc()))).all()
    for u, who, c in rows:
        d.updates.append(UpdateItem(u, who, c.sent_count if c else None, c.total_recipients if c else None,
                                    c.id if c else None))
    return d


# ─── WhatsApp ───────────────────────────────────────────────────────────


def whatsapp_text(res: Residential, p: ResidentialProject, body: str) -> str:
    """Mensaje para los residentes. {nombre} se rellena con el nombre de cada uno."""
    lines = [f"Hola, {{nombre}}. Te contamos cómo va *{p.name}*:", "", body.strip(), ""]
    if p.status == "done":
        lines.append("Estado: terminado ✅")
    else:
        lines.append(f"Estado: {STATUS_LABELS[p.status].lower()} · Avance: {p.progress} %")
        if p.end_date and p.status != "cancelled":
            lines.append(f"Terminación prevista: {long_date(p.end_date)}")
    lines += ["", f"Administración de {res.name}"]
    return "\n".join(lines)


def default_audience(p: ResidentialProject) -> Audience:
    return Audience("building", building_id=p.building_id.hex) if p.building_id else Audience("all")


async def send_update(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, update_id, body: str,
    audience: Audience, today: date,
) -> Campaign:
    """Prepara el envío asistido de una actualización y lo enlaza con ella."""
    u = await session.get(ProjectUpdate, uuid.UUID(str(update_id)))
    if u is None or u.residential_id != residential_id:
        raise ProjectError("Actualización no encontrada.")
    p = await get_project_row(session, residential_id, u.project_id)
    try:
        c = await create_send(session, residential_id=residential_id, actor_id=actor_id,
                              name=f"Proyecto: {p.name}", audience=audience, body=body, purpose="general",
                              today=today)
    except CommunicationError as e:
        raise ProjectError(str(e)) from e
    u.campaign_id = c.id
    await session.flush()
    return c


# ─── chatbot ────────────────────────────────────────────────────────────

BOT_LIMIT = 5
RECENTLY_DONE_DAYS = 60


async def resident_summary(session: AsyncSession, res: Residential, building_ids: set[uuid.UUID],
                           today: date) -> str:
    """Resumen para el residente: obras en marcha de todo el residencial y de sus edificios."""
    q = select(ResidentialProject, Building.name).outerjoin(Building, Building.id == ResidentialProject.building_id) \
        .where(ResidentialProject.residential_id == res.id, ResidentialProject.visible_to_residents.is_(True),
               ResidentialProject.status != "cancelled")
    rows = []
    for p, bname in (await session.execute(q)).all():
        if p.building_id and p.building_id not in building_ids:
            continue
        if p.status == "done" and (not p.finished_on or (today - p.finished_on).days > RECENTLY_DONE_DAYS):
            continue
        rows.append((p, bname))
    if not rows:
        return (f"Ahora mismo no hay obras ni proyectos en marcha en {res.name}. "
                "Cuando empiece alguno, lo verás aquí. Escribe «menú» para volver.")
    order = {"in_progress": 0, "paused": 1, "planned": 2, "done": 3}
    rows.sort(key=lambda r: (order.get(r[0].status, 9), r[0].name.lower()))
    last: dict[uuid.UUID, ProjectUpdate] = {}
    for u in (await session.scalars(select(ProjectUpdate).where(
            ProjectUpdate.residential_id == res.id, ProjectUpdate.project_id.in_([p.id for p, _ in rows]))
            .order_by(ProjectUpdate.created_at))).all():
        last[u.project_id] = u

    parts = [f"Obras y proyectos de {res.name}:"]
    for p, bname in rows[:BOT_LIMIT]:
        where = f" ({bname})" if bname else ""
        head = f"*{p.name}*{where}"
        if p.status == "done":
            status = f"Terminado el {long_date(p.finished_on)} ✅"
        elif p.status == "planned":
            status = "Planificado" + (f", empieza el {long_date(p.start_date)}" if p.start_date else "")
        else:
            status = f"{STATUS_LABELS[p.status]}, {p.progress} % de avance"
            if p.end_date:
                status += f". Terminación prevista: {long_date(p.end_date)}"
        block = [head, status]
        u = last.get(p.id)
        if u:
            text = u.body if len(u.body) <= 180 else u.body[:177].rstrip() + "…"
            block.append(f"Última novedad ({short_date(u.created_at, res.timezone)}): {text}")
        parts.append("\n".join(block))
    if len(rows) > BOT_LIMIT:
        parts.append(f"Y {len(rows) - BOT_LIMIT} más. Pregunta a la administración por los demás.")
    parts.append("Escribe «menú» para volver a las opciones.")
    return "\n\n".join(parts)
