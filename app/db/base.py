"""Base declarativa, convenciones de nombres y utilidades comunes a los modelos.

Convenciones
- Tablas y columnas en snake_case.
- IDs UUID generados en la aplicación.
- Portable: PostgreSQL en producción, SQLite en desarrollo local. Lo que solo
  existe en PostgreSQL (triggers, RLS) va en migraciones SQL aparte.
- Toda tabla de negocio lleva ``residential_id`` (aislamiento multi-residencial).
- Las relaciones dentro de un residencial usan claves foráneas COMPUESTAS
  ``(residential_id, x_id) → tabla(residential_id, id)``: la base de datos
  impide enlazar filas de residenciales distintos.
- Importes en céntimos (``int``). Nunca ``float``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, ForeignKeyConstraint, MetaData, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# Nombres estables de restricciones: Alembic genera migraciones deterministas
# y los mensajes de error son legibles.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


# JSON portable: JSONB en PostgreSQL, JSON (texto) en SQLite.
JSONType = JSON().with_variant(JSONB(), "postgresql")


def datetime_now() -> datetime:
    return datetime.now(UTC)


# Marca de tiempo por defecto válida en PostgreSQL y en SQLite.
NOW = text("CURRENT_TIMESTAMP")


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class UUIDPk:
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)


class CreatedAt:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=NOW, nullable=False
    )


class Timestamps(CreatedAt):
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=NOW, onupdate=datetime_now, nullable=False
    )


def tenant_fk(local: str, target_table: str, ondelete: str = "RESTRICT") -> ForeignKeyConstraint:
    """FK compuesta (residential_id, local) → target_table(residential_id, id)."""
    return ForeignKeyConstraint(
        ["residential_id", local],
        [f"{target_table}.residential_id", f"{target_table}.id"],
        ondelete=ondelete,
    )


def tenant_rel(owner: str, local: str, target: str, **kw):
    """Relación many-to-one por FK compuesta.

    Solo ``local`` se marca como columna foránea: así SQLAlchemy no intenta
    escribir ``residential_id`` desde varias relaciones a la vez, y la
    condición de join sigue incluyendo el residencial.
    """
    return relationship(
        target,
        primaryjoin=(
            f"and_(foreign({owner}.{local}) == {target}.id, "
            f"{owner}.residential_id == {target}.residential_id)"
        ),
        **kw,
    )
