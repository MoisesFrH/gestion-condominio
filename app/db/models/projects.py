"""Proyectos y obras del residencial (pintura, parque, impermeabilización…) y sus avances."""

from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, CreatedAt, Timestamps, UUIDPk, tenant_fk


class ResidentialProject(UUIDPk, Timestamps, Base):
    __tablename__ = "residential_projects"
    __table_args__ = (
        tenant_fk("building_id", "buildings", ondelete="SET NULL"),
        UniqueConstraint("residential_id", "id"),
        Index(None, "residential_id", "status"),
        CheckConstraint("progress >= 0 AND progress <= 100", name="progress"),
        CheckConstraint("budget_cents IS NULL OR budget_cents >= 0", name="budget"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("residentials.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    # planned | in_progress | paused | done | cancelled
    status: Mapped[str] = mapped_column(String(20), default="planned", server_default="planned")
    progress: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # % de avance
    building_id: Mapped[uuid.UUID | None]  # vacío → todo el residencial
    location: Mapped[str | None] = mapped_column(String(200))  # «Parque infantil», «Fachadas»
    contractor: Mapped[str | None] = mapped_column(String(200))
    budget_cents: Mapped[int | None] = mapped_column(BigInteger)
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)  # fecha prevista de terminación
    finished_on: Mapped[date | None] = mapped_column(Date)
    visible_to_residents: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class ProjectUpdate(UUIDPk, CreatedAt, Base):
    """Avance publicado de un proyecto; puede enviarse a los residentes por WhatsApp."""

    __tablename__ = "project_updates"
    __table_args__ = (
        # Nombre explícito: el automático pasa de los 63 caracteres que admite PostgreSQL.
        ForeignKeyConstraint(["residential_id", "project_id"],
                             ["residential_projects.residential_id", "residential_projects.id"],
                             ondelete="CASCADE", name="fk_project_updates_project_id_residential_projects"),
        Index(None, "residential_id", "project_id", "created_at"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("residentials.id", ondelete="CASCADE"))
    project_id: Mapped[uuid.UUID]
    body: Mapped[str] = mapped_column(Text)
    progress: Mapped[int | None] = mapped_column(Integer)  # avance tras esta actualización
    status: Mapped[str | None] = mapped_column(String(20))  # estado nuevo, si cambió
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("campaigns.id", ondelete="SET NULL"))
