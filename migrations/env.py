"""Entorno de Alembic: usa la configuración de la app y los modelos SQLAlchemy."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, event, pool

import app.db.models  # noqa: F401  (registra todas las tablas)
from app.config import get_settings
from app.db.base import Base

config = context.config
# Cuando la app aplica migraciones al arrancar no se toca su configuración de logs.
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _url() -> str:
    # Permite `alembic -x url=...` (lo usan los tests); si no, la de .env
    x_args = context.get_x_argument(as_dictionary=True) if config.cmd_opts else {}
    return x_args.get("url") or get_settings().migration_url


def run_migrations_offline() -> None:
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_engine(_url(), poolclass=pool.NullPool)
    if connectable.dialect.name == "sqlite":
        # En SQLite, para cambiar una tabla Alembic la copia y la recrea; con las claves
        # foráneas activas eso falla si otras tablas apuntan a ella (p. ej. «users»).
        # Durante las migraciones se desactivan; la aplicación las activa en cada conexión.
        event.listen(connectable, "connect", lambda c, _: c.execute("PRAGMA foreign_keys=OFF"))
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            # SQLite no admite ALTER TABLE completo: Alembic recrea la tabla.
            render_as_batch=connection.dialect.name == "sqlite",
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
