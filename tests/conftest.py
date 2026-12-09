"""Configuración común de las pruebas.

Las pruebas de la aplicación usan una base de datos SQLite temporal que se
vacía y se vuelve a crear con las migraciones antes de cada test.
(Las pruebas de PostgreSQL están en tests/postgres y tienen su propia base.)
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

# Debe definirse ANTES de importar la app: el motor se crea al importar.
_DB = Path(tempfile.mkdtemp(prefix="gc-tests-")) / "test.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_DB.as_posix()}"
os.environ["APP_ENV"] = "test"
os.environ["APP_SECRET_KEY"] = "clave-de-pruebas-no-usar-en-produccion"

import pytest  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402

from app.db.init import ROOT, migrate  # noqa: E402


def _reset_database() -> None:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.attributes["configure_logger"] = False
    command.downgrade(cfg, "base")
    migrate()


@pytest.fixture(autouse=True)
def fresh_sqlite(request):
    """Base de datos vacía en cada test (salvo los de PostgreSQL)."""
    if "postgres" not in str(request.node.path):
        _reset_database()
    yield
