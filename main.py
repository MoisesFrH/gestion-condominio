"""Punto de entrada.

Desarrollo (en tu ordenador):   py main.py
Producción (Railway):           APP_ENV=production python main.py

La interfaz (NiceGUI) y la API (FastAPI) comparten servidor: ``app`` de NiceGUI
es una aplicación FastAPI, así que los webhooks se añaden con ``@app.post``.
"""

from __future__ import annotations

import logging

from nicegui import app, ui

from app.config import get_settings
from app.db.init import bootstrap
from app.pages import (  # noqa: F401  (registran las páginas)
    account_page,
    apartments_page,
    audit_page,
    auth_pages,
    billing_page,
    cases_page,
    dashboard_page,
    import_page,
    monthly_report_page,
    projects_page,
    bank_page,
    expenses_page,
    gas_page,
    reports_page,
    residentials_page,
    residents_page,
    settings_page,
    simulator_page,
    users_page,
    webhooks,
    whatsapp_page,
)
from app.ui.theme import install_shared_assets

settings = get_settings()
logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

app.on_startup(bootstrap)
app.on_startup(webhooks.process_pending)  # después de migrar: avisos de WhatsApp pendientes
install_shared_assets()


@app.get("/salud")
async def health() -> dict:
    """Comprobación de estado para el despliegue."""
    return {"ok": True}


if __name__ in {"__main__", "__mp_main__"}:
    ui.run(
        title="Condominios",
        favicon="🏘️",
        language="es",
        storage_secret=settings.app_secret_key.get_secret_value(),
        host="127.0.0.1" if not settings.is_production else "0.0.0.0",
        port=settings.port,
        reload=not settings.is_production,
        show=not settings.is_production,
        dark=False,
    )
