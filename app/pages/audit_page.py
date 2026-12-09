"""Auditoría: quién hizo qué y cuándo."""

from __future__ import annotations

from datetime import timedelta

from nicegui import ui

from app.db.session import tenant_session
from app.lib.dates import today_in
from app.modules.audit_log.service import AREAS, AuditFilters, audit_users, list_audit
from app.ui.components import empty_state, parse_date
from app.ui.context import page_context, require
from app.ui.layout import page_header, shell


@ui.page("/auditoria")
async def audit_page() -> None:
    ctx = await page_context()
    if ctx is None:
        return
    with shell(ctx, "Auditoría", "/auditoria"):
        if not require(ctx, "audit.read") or ctx.active is None:
            return
        res = ctx.active
        today = today_in(res.timezone)
        async with tenant_session(res.id) as s:
            users = await audit_users(s, res.id)
        page_header("Auditoría", "Registro de todos los cambios. No se puede modificar ni borrar.")
        f = AuditFilters(date_from=today - timedelta(days=30), date_to=today)

        @ui.refreshable
        async def area() -> None:
            async with tenant_session(res.id) as s:
                rows = await list_audit(s, res.id, f, res.currency, include_platform=ctx.user.is_platform_admin)
            if not rows:
                empty_state("No hay registros con estos filtros.")
                return
            ui.label(f"{len(rows)} registro{'s' if len(rows) != 1 else ''}"
                     + (" (se muestran los 500 más recientes)" if len(rows) == 500 else "")).classes("text-sm muted")
            t = ui.table(rows=[{
                "id": str(r.id), "when": r.when.strftime("%d/%m/%Y %H:%M"), "who": r.who, "area": r.area,
                "action": r.action, "details": "\n".join(r.details),
            } for r in rows], columns=[
                {"name": "when", "label": "Fecha y hora (UTC)", "field": "when", "align": "left"},
                {"name": "who", "label": "Usuario", "field": "who", "align": "left"},
                {"name": "area", "label": "Área", "field": "area", "align": "left"},
                {"name": "action", "label": "Acción", "field": "action", "align": "left"},
                {"name": "details", "label": "Detalle", "field": "details", "align": "left"},
            ], row_key="id", pagination={"rowsPerPage": 50}).classes("panel-flat w-full").props("flat")
            t.add_slot("body-cell-details", """
                <q-td :props="props"><div class="text-xs whitespace-pre-line max-w-[420px]"
                     style="color:var(--muted)">{{ props.value }}</div></q-td>""")

        def set_(key, value) -> None:
            setattr(f, key, value)
            area.refresh()

        with ui.row().classes("w-full gap-3 items-center flex-wrap"):
            ui.date_input("Desde", value=f.date_from.isoformat(),
                          on_change=lambda e: set_("date_from", parse_date(e.value))).props("dense outlined") \
                .classes("w-44")
            ui.date_input("Hasta", value=f.date_to.isoformat(),
                          on_change=lambda e: set_("date_to", parse_date(e.value))).props("dense outlined") \
                .classes("w-44")
            ui.select(users, label="Usuario", clearable=True, on_change=lambda e: set_("user_id", e.value)) \
                .props("dense outlined").classes("w-52")
            ui.select(sorted(set(AREAS.values())), label="Área", clearable=True,
                      on_change=lambda e: set_("area", e.value)).props("dense outlined").classes("w-44")
        await area()
