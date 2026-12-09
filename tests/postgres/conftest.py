"""Pruebas de la capa de integridad de PostgreSQL (triggers, RLS…).

Crean una base de datos temporal, aplican TODAS las migraciones (igual que en
producción) y la eliminan al terminar. Se OMITEN si no hay PostgreSQL
configurado. Para ejecutarlas, define en .env o en el entorno:

    TEST_ADMIN_DATABASE_URL=postgresql://postgres:TU_CLAVE@localhost:5432/postgres

El usuario debe poder crear bases de datos y roles.
"""

from __future__ import annotations

import os
import uuid
from datetime import date
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import with_driver
from app.db.enums import PaymentMethodKind
from app.db.models import (
    Apartment,
    Building,
    MonthlyFee,
    PaymentMethod,
    Resident,
    Residential,
    User,
)

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")

_RAW_ADMIN_URL = os.environ.get("TEST_ADMIN_DATABASE_URL", "").strip()
ADMIN_URL = with_driver(_RAW_ADMIN_URL, async_=False) if _RAW_ADMIN_URL else ""
APP_ROLE = "gc_test_app_runtime"


@pytest.fixture(scope="session")
def db_url():
    if not ADMIN_URL:
        pytest.skip("Sin PostgreSQL de pruebas (TEST_ADMIN_DATABASE_URL no definido)")
    admin = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    name = f"gc_test_{uuid.uuid4().hex[:8]}"
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
        exists = c.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": APP_ROLE}).scalar()
        if not exists:
            c.execute(text(f'CREATE ROLE "{APP_ROLE}" NOLOGIN'))
    url = make_url(ADMIN_URL).set(database=name).render_as_string(hide_password=False)

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.cmd_opts = type("o", (), {"x": [f"url={url}"]})()
    command.upgrade(cfg, "head")

    eng = create_engine(url)
    with eng.begin() as c:  # rol de aplicación sin privilegios, para probar RLS
        c.execute(text(f'GRANT USAGE ON SCHEMA public TO "{APP_ROLE}"'))
        c.execute(text(f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{APP_ROLE}"'))
    eng.dispose()

    yield url

    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture(scope="session")
def engine(db_url):
    eng = create_engine(db_url)
    yield eng
    eng.dispose()


@pytest.fixture
def world(engine):
    """Dos residenciales (A y B) con edificio, 2 apartamentos, residente,
    método de pago y cuota recurrente de 100,00. Datos nuevos en cada test."""
    with Session(engine) as s, s.begin():
        admin = User(name="Admin", email=f"admin-{uuid.uuid4().hex[:6]}@test.local")
        s.add(admin)
        out = {"user": admin}
        for key in ("A", "B"):
            r = Residential(name=f"Residencial {key}", slug=f"res-{key}-{uuid.uuid4().hex[:6]}")
            s.add(r)
            s.flush()
            b = Building(residential_id=r.id, code="A", name="Bloque A")
            s.add(b)
            s.flush()
            a1 = Apartment(residential_id=r.id, building_id=b.id, number="A-101", floor=1)
            a2 = Apartment(residential_id=r.id, building_id=b.id, number="A-102", floor=1)
            res = Resident(residential_id=r.id, full_name="Ana Pérez",
                           whatsapp_phone=f"+1809{uuid.uuid4().int % 10**7:07d}")
            pm = PaymentMethod(residential_id=r.id, kind=PaymentMethodKind.BANK_TRANSFER,
                               name="Transferencia")
            s.add_all([a1, a2, res, pm])
            s.flush()
            fee = MonthlyFee(residential_id=r.id, apartment_id=a1.id, amount_cents=10000,
                             due_day=10, effective_from=date(2026, 9, 1))
            s.add(fee)
            s.flush()
            out[key] = dict(res=r.id, building=b.id, apt1=a1.id, apt2=a2.id, resident=res.id,
                            pm=pm.id, fee=fee.id)
        out["user"] = admin.id
    return out
