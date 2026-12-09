"""Preparación de la base de datos al arrancar."""

from __future__ import annotations

import logging
from pathlib import Path

from alembic import command
from alembic.config import Config

from app.auth.permissions import ensure_rbac
from app.config import get_settings
from app.db.session import platform_session

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]


def migrate() -> None:
    """Aplica las migraciones pendientes (alembic upgrade head)."""
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, "head")


async def bootstrap() -> None:
    """En desarrollo crea/actualiza la base de datos sola. En producción las
    migraciones se ejecutan en el despliegue (paso previo), no al arrancar."""
    settings = get_settings()
    if not settings.is_production:
        migrate()
    async with platform_session() as session:
        await ensure_rbac(session)
    log.info("Base de datos lista (%s)", "SQLite" if settings.is_sqlite else "PostgreSQL")
