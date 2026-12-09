"""Catálogo de permisos y roles de sistema (RBAC).

Los permisos se guardan en la base de datos para poder crear roles a medida
por residencial. ``ensure_rbac()`` sincroniza este catálogo al arrancar
(idempotente).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Permission, Role, RolePermission

# clave → (módulo, descripción)
PERMISSIONS: dict[str, tuple[str, str]] = {
    "dashboard.read": ("dashboard", "Ver el panel principal"),
    "residentials.manage": ("residentials", "Crear y configurar residenciales"),
    "settings.manage": ("settings", "Configuración del residencial"),
    "users.manage": ("users", "Gestionar usuarios y roles"),
    "apartments.read": ("apartments", "Ver apartamentos"),
    "apartments.write": ("apartments", "Crear y editar apartamentos"),
    "residents.read": ("residents", "Ver residentes"),
    "residents.write": ("residents", "Crear y editar residentes"),
    "invoices.read": ("invoices", "Ver cuotas"),
    "invoices.write": ("invoices", "Generar y emitir cuotas"),
    "invoices.void": ("invoices", "Anular cuotas"),
    "payments.read": ("payments", "Ver pagos"),
    "payments.create": ("payments", "Registrar pagos"),
    "payments.reverse": ("payments", "Revertir pagos"),
    "ledger.adjust": ("ledger", "Ajustes manuales de saldo"),
    "reports.read": ("reports", "Ver y exportar informes"),
    "inbox.read": ("inbox", "Ver conversaciones de WhatsApp"),
    "inbox.reply": ("inbox", "Responder conversaciones"),
    "campaigns.manage": ("campaigns", "Plantillas, campañas y grupos"),
    "cases.read": ("cases", "Ver casos y averías"),
    "cases.manage": ("cases", "Atender casos: estado, severidad, asignación y respuesta"),
    "projects.read": ("projects", "Ver proyectos y obras"),
    "projects.manage": ("projects", "Crear proyectos, publicar avances y avisar a los residentes"),
    "expenses.read": ("expenses", "Ver gastos, caja chica e informe mensual"),
    "expenses.manage": ("expenses", "Registrar gastos y movimientos de caja chica"),
    "gas.read": ("gas", "Ver lecturas del gas"),
    "gas.manage": ("gas", "Registrar lecturas del gas"),
    "knowledge.manage": ("knowledge", "Base de conocimiento del chatbot"),
    "automations.manage": ("automations", "Recordatorios automáticos"),
    "audit.read": ("audit", "Ver registro de auditoría"),
}

ALL = set(PERMISSIONS)

# Permisos que exigen 2FA cuando REQUIRE_2FA está activo
FINANCIAL = {"payments.create", "payments.reverse", "invoices.void", "ledger.adjust", "users.manage"}

SYSTEM_ROLES: dict[str, tuple[str, str, set[str]]] = {
    "admin": (
        "Administrador",
        "Gestión completa del residencial salvo usuarios",
        ALL - {"residentials.manage", "users.manage"},
    ),
    "staff": (
        "Personal de administración",
        "Consulta, registro de pagos y bandeja de WhatsApp",
        {
            "dashboard.read", "apartments.read", "residents.read", "invoices.read",
            "payments.read", "payments.create", "inbox.read", "inbox.reply", "cases.read", "cases.manage",
            "projects.read", "expenses.read", "expenses.manage", "gas.read", "gas.manage",
        },
    ),
    "resident": ("Residente", "Acceso al portal de residentes", set()),
}


async def ensure_rbac(session: AsyncSession) -> None:
    """Crea o actualiza permisos y roles de sistema. Seguro de repetir."""
    existing = {p.key: p for p in (await session.scalars(select(Permission))).all()}
    for key, (module, description) in PERMISSIONS.items():
        if key in existing:
            existing[key].module, existing[key].description = module, description
        else:
            existing[key] = Permission(key=key, module=module, description=description)
            session.add(existing[key])
    await session.flush()

    roles = {
        r.key: r
        for r in (
            await session.scalars(select(Role).where(Role.residential_id.is_(None)))
        ).all()
    }
    for key, (name, description, perms) in SYSTEM_ROLES.items():
        role = roles.get(key)
        if role is None:
            role = Role(key=key, name=name, description=description, is_system=True)
            session.add(role)
            await session.flush()
        role.name, role.description = name, description
        current = set(
            (
                await session.scalars(
                    select(Permission.key)
                    .join(RolePermission, RolePermission.permission_id == Permission.id)
                    .where(RolePermission.role_id == role.id)
                )
            ).all()
        )
        for perm in perms - current:
            session.add(RolePermission(role_id=role.id, permission_id=existing[perm].id))
    await session.flush()


async def system_role(session: AsyncSession, key: str) -> Role:
    return (
        await session.scalars(select(Role).where(Role.residential_id.is_(None), Role.key == key))
    ).one()
