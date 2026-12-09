"""Motores de base de datos y sesiones con aislamiento por residencial.

Toda la lógica de negocio usa ``tenant_session(residential_id)``: abre una
transacción y, en PostgreSQL, fija ``app.residential_id`` con ``SET LOCAL``
para que las políticas de Row Level Security (migración 0003) se apliquen.
En SQLite (desarrollo) no hay RLS: el aislamiento lo dan los servicios y las
claves foráneas compuestas.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import create_engine, event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.config import get_settings

_settings = get_settings()


def _enable_sqlite_fks(dbapi_connection, _record) -> None:
    # SQLite no aplica claves foráneas salvo que se active en cada conexión.
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


# SQLite: sin pool (abrir el archivo es instantáneo y evita conexiones compartidas
# entre bucles de eventos distintos, p. ej. en las pruebas).
# Si otro proceso está escribiendo (p. ej. la carga de datos de demostración con la app abierta),
# SQLite espera hasta 30 s en lugar de fallar enseguida con «database is locked».
_pool = ({"poolclass": NullPool, "connect_args": {"timeout": 30}} if _settings.is_sqlite
         else {"pool_pre_ping": True})
engine = create_async_engine(_settings.async_database_url, **_pool)
sync_engine = create_engine(_settings.migration_url, **_pool)

if _settings.is_sqlite:
    event.listen(engine.sync_engine, "connect", _enable_sqlite_fks)
    event.listen(sync_engine, "connect", _enable_sqlite_fks)

SessionFactory = async_sessionmaker(engine, expire_on_commit=False)
SyncSessionFactory = sessionmaker(sync_engine, expire_on_commit=False)


@asynccontextmanager
async def tenant_session(residential_id: uuid.UUID) -> AsyncIterator[AsyncSession]:
    """Sesión transaccional limitada a un residencial. Hace commit al salir
    sin errores y rollback si se lanza una excepción."""
    async with SessionFactory() as session, session.begin():
        if not _settings.is_sqlite:
            await session.execute(
                text("SELECT set_config('app.residential_id', :rid, true)"),
                {"rid": str(residential_id)},
            )
        session.info["residential_id"] = residential_id
        yield session


@asynccontextmanager
async def platform_session() -> AsyncIterator[AsyncSession]:
    """Sesión sin residencial: tablas globales (usuarios, sesiones, permisos,
    lista de residenciales) y resolución inicial de webhooks."""
    async with SessionFactory() as session, session.begin():
        yield session
