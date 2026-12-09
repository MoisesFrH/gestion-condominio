"""Usuarios del panel y roles por residencial.

- Cada persona tiene un único usuario (email) y puede pertenecer a varios
  residenciales, con un rol en cada uno (``memberships``).
- Roles de sistema (Administrador, Personal, Residente): comunes y no editables.
- Roles personalizados: propios de cada residencial, con los permisos que se elijan.
- Al crear un usuario o restablecer su contraseña, el administrador pone una
  contraseña provisional y el sistema obliga a cambiarla en el primer acceso.
"""

from __future__ import annotations

import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.auth.permissions import PERMISSIONS
from app.auth.service import AuthError, hash_password, normalize_email
from app.db.enums import RecordStatus
from app.db.models import Membership, Permission, Role, RolePermission, User, UserSession


class UserAdminError(Exception):
    """Error mostrado tal cual al usuario."""


ROLE_ORDER = {"admin": 0, "staff": 1, "resident": 2}
MODULE_LABELS = {
    "dashboard": "Panel", "residentials": "Residenciales", "settings": "Configuración", "users": "Usuarios",
    "apartments": "Apartamentos", "residents": "Residentes", "invoices": "Cuotas", "payments": "Pagos",
    "ledger": "Saldos", "reports": "Informes", "inbox": "WhatsApp", "campaigns": "Envíos y grupos",
    "knowledge": "Chatbot", "automations": "Recordatorios", "audit": "Auditoría", "cases": "Casos", "projects": "Proyectos", "expenses": "Gastos", "gas": "Gas",
}


def suggest_password() -> str:
    """Contraseña provisional fácil de dictar: 3 bloques de 4 caracteres sin ambiguos."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3))


# ─── roles ──────────────────────────────────────────────────────────────


@dataclass
class RoleView:
    id: uuid.UUID
    key: str
    name: str
    description: str | None
    is_system: bool
    permissions: set[str]
    members: int


async def list_roles(session: AsyncSession, residential_id: uuid.UUID, *, include_resident: bool = False
                     ) -> list[RoleView]:
    roles = (await session.scalars(select(Role).where(
        or_(Role.residential_id.is_(None), Role.residential_id == residential_id)))).all()
    out = []
    for r in roles:
        if r.key == "resident" and not include_resident:
            continue
        perms = set((await session.scalars(select(Permission.key).join(
            RolePermission, RolePermission.permission_id == Permission.id).where(
            RolePermission.role_id == r.id))).all())
        members = await session.scalar(select(func.count()).where(
            Membership.role_id == r.id, Membership.residential_id == residential_id,
            Membership.status == RecordStatus.ACTIVE)) or 0
        out.append(RoleView(r.id, r.key, r.name, r.description, r.residential_id is None, perms, members))
    out.sort(key=lambda x: (not x.is_system, ROLE_ORDER.get(x.key, 9), x.name))
    return out


async def save_role(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, name: str,
    permissions: set[str], description: str | None = None, role_id: uuid.UUID | None = None,
) -> Role:
    name = (name or "").strip()
    if not name:
        raise UserAdminError("Ponle un nombre al rol.")
    unknown = permissions - set(PERMISSIONS)
    if unknown:
        raise UserAdminError("Permisos no válidos.")
    if "residentials.manage" in permissions:
        raise UserAdminError("Crear residenciales solo puede hacerlo el superadministrador.")
    if not permissions:
        raise UserAdminError("Marca al menos un permiso.")
    if role_id:
        role = await session.get(Role, role_id)
        if role is None or role.residential_id != residential_id:
            raise UserAdminError("Los roles de sistema no se pueden modificar.")
    else:
        key = "custom_" + (re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:30] or "rol") + "_" + uuid.uuid4().hex[:6]
        role = Role(residential_id=residential_id, key=key, name=name, is_system=False)
        session.add(role)
        await session.flush()
    clash = await session.scalar(select(Role.id).where(
        or_(Role.residential_id.is_(None), Role.residential_id == residential_id),
        func.lower(Role.name) == name.lower(), Role.id != role.id))
    if clash:
        raise UserAdminError(f"Ya existe un rol llamado «{name}».")
    role.name, role.description = name, (description or "").strip() or None
    by_key = {p.key: p.id for p in (await session.scalars(select(Permission))).all()}
    current = {rp.permission_id: rp for rp in (await session.scalars(
        select(RolePermission).where(RolePermission.role_id == role.id))).all()}
    wanted = {by_key[k] for k in permissions}
    for pid, rp in current.items():
        if pid not in wanted:
            await session.delete(rp)
    for pid in wanted - set(current):
        session.add(RolePermission(role_id=role.id, permission_id=pid))
    await session.flush()
    await audit(session, action="role.save", entity_type="role", entity_id=role.id, residential_id=residential_id,
                actor_user_id=actor_id, after={"name": name, "permissions": sorted(permissions)})
    return role


async def delete_role(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                      role_id: uuid.UUID) -> None:
    role = await session.get(Role, role_id)
    if role is None or role.residential_id != residential_id:
        raise UserAdminError("Los roles de sistema no se pueden eliminar.")
    if await session.scalar(select(func.count()).where(Membership.role_id == role.id)):
        raise UserAdminError("Hay usuarios con este rol. Cámbiales el rol antes de eliminarlo.")
    await audit(session, action="role.delete", entity_type="role", entity_id=role.id, residential_id=residential_id,
                actor_user_id=actor_id, before={"name": role.name})
    await session.delete(role)


# ─── usuarios ───────────────────────────────────────────────────────────


@dataclass
class MemberView:
    membership_id: uuid.UUID | None
    user_id: uuid.UUID
    name: str
    email: str
    role_id: uuid.UUID | None
    role: str
    active: bool
    is_platform_admin: bool
    totp: bool
    last_login: datetime | None
    must_change_password: bool


async def list_members(session: AsyncSession, residential_id: uuid.UUID) -> list[MemberView]:
    out = []
    for m, u, r in (await session.execute(
            select(Membership, User, Role).join(User, User.id == Membership.user_id)
            .join(Role, Role.id == Membership.role_id)
            .where(Membership.residential_id == residential_id).order_by(User.name))).all():
        if r.key == "resident":
            continue
        out.append(MemberView(m.id, u.id, u.name, u.email, r.id, r.name,
                              m.status == RecordStatus.ACTIVE and u.status == RecordStatus.ACTIVE,
                              u.is_platform_admin, u.totp_enabled, u.last_login_at, u.must_change_password))
    shown = {m.user_id for m in out}
    for u in (await session.scalars(select(User).where(User.is_platform_admin.is_(True)))).all():
        if u.id not in shown:
            out.insert(0, MemberView(None, u.id, u.name, u.email, None, "Superadministrador",
                                     u.status == RecordStatus.ACTIVE, True, u.totp_enabled, u.last_login_at,
                                     u.must_change_password))
    return out


async def _role_for(session: AsyncSession, residential_id: uuid.UUID, role_id: uuid.UUID) -> Role:
    role = await session.get(Role, role_id)
    if role is None or (role.residential_id not in (None, residential_id)) or role.key == "resident":
        raise UserAdminError("Elige un rol válido.")
    return role


async def add_member(
    session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID, name: str, email: str,
    role_id: uuid.UUID, temp_password: str | None,
) -> tuple[User, bool]:
    """Da acceso a una persona. Si el email ya existe (p. ej. trabaja en otro
    residencial), solo se añade el acceso; si no, se crea el usuario con una
    contraseña provisional. Devuelve (usuario, creado)."""
    try:
        email = normalize_email(email)
    except AuthError as e:
        raise UserAdminError(str(e)) from None
    role = await _role_for(session, residential_id, role_id)
    user = await session.scalar(select(User).where(User.email == email))
    created = user is None
    if created:
        if not (name or "").strip():
            raise UserAdminError("Escribe el nombre.")
        try:
            pwd_hash = hash_password(temp_password or "")
        except AuthError as e:
            raise UserAdminError(str(e)) from None
        user = User(name=name.strip(), email=email, password_hash=pwd_hash, must_change_password=True)
        session.add(user)
        await session.flush()
    else:
        existing = await session.scalar(select(Membership).where(
            Membership.user_id == user.id, Membership.residential_id == residential_id))
        if existing:
            raise UserAdminError(f"{user.name} ya tiene acceso a este residencial.")
    session.add(Membership(user_id=user.id, residential_id=residential_id, role_id=role.id))
    await session.flush()
    await audit(session, action="user.add_member", entity_type="user", entity_id=user.id,
                residential_id=residential_id, actor_user_id=actor_id,
                after={"email": email, "role": role.name, "new_user": created})
    return user, created


async def _membership(session: AsyncSession, residential_id: uuid.UUID, membership_id: uuid.UUID) -> Membership:
    m = await session.get(Membership, membership_id)
    if m is None or m.residential_id != residential_id:
        raise UserAdminError("Usuario no encontrado.")
    return m


async def change_role(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                      membership_id: uuid.UUID, role_id: uuid.UUID) -> None:
    m = await _membership(session, residential_id, membership_id)
    if m.user_id == actor_id:
        raise UserAdminError("No puedes cambiar tu propio rol.")
    role = await _role_for(session, residential_id, role_id)
    before = m.role_id
    m.role_id = role.id
    await audit(session, action="user.change_role", entity_type="user", entity_id=m.user_id,
                residential_id=residential_id, actor_user_id=actor_id,
                before={"role_id": before}, after={"role": role.name})


async def set_member_active(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                            membership_id: uuid.UUID, active: bool) -> None:
    m = await _membership(session, residential_id, membership_id)
    if m.user_id == actor_id:
        raise UserAdminError("No puedes quitarte el acceso a ti mismo.")
    m.status = RecordStatus.ACTIVE if active else RecordStatus.INACTIVE
    if not active:
        await _revoke_sessions(session, m.user_id)
    await audit(session, action="user.activate" if active else "user.deactivate", entity_type="user",
                entity_id=m.user_id, residential_id=residential_id, actor_user_id=actor_id)


async def reset_password(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                         membership_id: uuid.UUID, temp_password: str) -> None:
    m = await _membership(session, residential_id, membership_id)
    user = await session.get(User, m.user_id)
    if user.is_platform_admin and user.id != actor_id:
        raise UserAdminError("La contraseña de un superadministrador solo la puede cambiar él mismo.")
    try:
        user.password_hash = hash_password(temp_password)
    except AuthError as e:
        raise UserAdminError(str(e)) from None
    user.must_change_password = True
    user.failed_login_count, user.locked_until = 0, None
    await _revoke_sessions(session, user.id)
    await audit(session, action="user.reset_password", entity_type="user", entity_id=user.id,
                residential_id=residential_id, actor_user_id=actor_id)


async def _revoke_sessions(session: AsyncSession, user_id: uuid.UUID) -> None:
    from datetime import UTC

    for s in (await session.scalars(select(UserSession).where(
            UserSession.user_id == user_id, UserSession.revoked_at.is_(None)))).all():
        s.revoked_at = datetime.now(UTC)


def permission_groups() -> dict[str, list[tuple[str, str]]]:
    """Permisos agrupados por módulo para el editor de roles."""
    out: dict[str, list[tuple[str, str]]] = {}
    for key, (module, desc) in PERMISSIONS.items():
        if key == "residentials.manage":
            continue
        out.setdefault(MODULE_LABELS.get(module, module), []).append((key, desc))
    return out
