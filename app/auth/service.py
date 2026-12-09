"""Usuarios, contraseñas, sesiones, 2FA y permisos efectivos."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.auth.permissions import ALL, system_role
from app.db.enums import RecordStatus
from app.db.models import Membership, Permission, Residential, RolePermission, User, UserSession
from app.lib import crypto

SESSION_DAYS = 7
MAX_FAILED_LOGINS = 5
LOCKOUT_MINUTES = 15
MIN_PASSWORD_LENGTH = 10

_hasher = PasswordHasher()


class AuthError(Exception):
    """Error mostrado al usuario tal cual (mensajes en español)."""


@dataclass
class AuthContext:
    user: User
    session: UserSession
    residentials: list[Residential]
    active: Residential | None
    permissions: set[str] = field(default_factory=set)

    def can(self, permission: str) -> bool:
        return permission in self.permissions


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime | None) -> datetime | None:
    # SQLite devuelve fechas sin zona horaria; se tratan como UTC.
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def validate_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(f"La contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres.")


def hash_password(password: str) -> str:
    validate_password(password)
    return _hasher.hash(password)


# ─── primer arranque ────────────────────────────────────────────────────


async def needs_setup(session: AsyncSession) -> bool:
    return (await session.scalar(select(func.count(User.id)))) == 0


async def create_first_admin(
    session: AsyncSession, *, name: str, email: str, password: str, residential_name: str
) -> User:
    """Crea el superadministrador y el primer residencial. Solo si no hay usuarios."""
    if not await needs_setup(session):
        raise AuthError("La configuración inicial ya se realizó.")
    if not name.strip() or not residential_name.strip():
        raise AuthError("Completa todos los campos.")
    user = User(
        name=name.strip(),
        email=normalize_email(email),
        password_hash=hash_password(password),
        is_platform_admin=True,
        email_verified=True,
    )
    session.add(user)
    from app.modules.residentials.service import create_residential  # evita import circular

    await session.flush()
    await create_residential(session, actor=user, name=residential_name)
    await audit(session, action="user.create_first_admin", entity_type="user",
                entity_id=user.id, actor_user_id=user.id, after={"email": user.email})
    return user


def normalize_email(email: str) -> str:
    email = email.strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise AuthError("Introduce un email válido.")
    return email


# ─── login y sesiones ───────────────────────────────────────────────────


async def authenticate(session: AsyncSession, email: str, password: str) -> User:
    generic = AuthError("Email o contraseña incorrectos.")
    try:
        email = normalize_email(email)
    except AuthError:
        raise generic from None
    user = await session.scalar(select(User).where(User.email == email))
    if user is None or not user.password_hash:
        _hasher.hash("tiempo-constante")  # no revelar si el email existe
        raise generic
    if user.status != RecordStatus.ACTIVE:
        raise AuthError("Este usuario está desactivado.")
    locked_until = _aware(user.locked_until)
    if locked_until and locked_until > _now():
        minutes = int((locked_until - _now()).total_seconds() // 60) + 1
        raise AuthError(f"Demasiados intentos. Vuelve a intentarlo en {minutes} min.")
    try:
        _hasher.verify(user.password_hash, password)
    except (VerificationError, InvalidHashError):
        await _record_failed_login(user.id)
        raise generic from None
    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = _hasher.hash(password)
    user.failed_login_count = 0
    user.locked_until = None
    return user


async def _record_failed_login(user_id: uuid.UUID) -> None:
    """Se guarda en una transacción propia: el error que se lanza después hace
    rollback de la del login, y el contador no debe perderse con ella."""
    from app.db.session import platform_session

    async with platform_session() as s:
        user = await s.get(User, user_id, with_for_update=True)
        user.failed_login_count += 1
        if user.failed_login_count >= MAX_FAILED_LOGINS:
            user.locked_until = _now() + timedelta(minutes=LOCKOUT_MINUTES)
            user.failed_login_count = 0


async def start_session(
    session: AsyncSession, user: User, *, ip: str | None = None, user_agent: str | None = None
) -> str:
    """Crea la sesión y devuelve el token (solo se guarda su hash)."""
    token = crypto.new_token()
    session.add(
        UserSession(
            user_id=user.id,
            token_hash=crypto.sha256_hex(token),
            expires_at=_now() + timedelta(days=SESSION_DAYS),
            mfa_passed=not user.totp_enabled,
            ip_address=ip,
            user_agent=user_agent,
        )
    )
    if not user.totp_enabled:
        user.last_login_at = _now()
    return token


async def get_session(session: AsyncSession, token: str | None) -> UserSession | None:
    if not token:
        return None
    s = await session.scalar(
        select(UserSession).where(UserSession.token_hash == crypto.sha256_hex(token))
    )
    if s is None or s.revoked_at is not None or _aware(s.expires_at) < _now():
        return None
    return s


async def verify_second_factor(session: AsyncSession, token: str, code: str) -> None:
    s = await get_session(session, token)
    if s is None:
        raise AuthError("La sesión ha caducado. Vuelve a iniciar sesión.")
    user = await session.get(User, s.user_id)
    if not user or not user.totp_enabled or not user.totp_secret_enc:
        raise AuthError("Este usuario no tiene la verificación en dos pasos activada.")
    if not pyotp.TOTP(crypto.decrypt(user.totp_secret_enc)).verify(code.strip(), valid_window=1):
        raise AuthError("Código incorrecto.")
    s.mfa_passed = True
    user.last_login_at = _now()


async def logout(session: AsyncSession, token: str | None) -> None:
    s = await get_session(session, token)
    if s:
        s.revoked_at = _now()


async def load_context(
    session: AsyncSession, token: str | None, requested_residential: str | None
) -> AuthContext | None:
    """Usuario, residenciales accesibles, residencial activo y permisos."""
    s = await get_session(session, token)
    if s is None:
        return None
    user = await session.get(User, s.user_id)
    if user is None or user.status != RecordStatus.ACTIVE:
        return None

    if user.is_platform_admin:
        residentials = list(
            (await session.scalars(select(Residential).order_by(Residential.name))).all()
        )
    else:
        residentials = list(
            (
                await session.scalars(
                    select(Residential)
                    .join(Membership, Membership.residential_id == Residential.id)
                    .where(Membership.user_id == user.id, Membership.status == RecordStatus.ACTIVE)
                    .order_by(Residential.name)
                )
            ).all()
        )

    by_id = {str(r.id): r for r in residentials}
    wanted = requested_residential or (str(s.active_residential_id) if s.active_residential_id else None)
    active = by_id.get(wanted) if wanted else None
    active = active or (residentials[0] if residentials else None)
    if active and s.active_residential_id != active.id:
        s.active_residential_id = active.id

    permissions: set[str] = set()
    if user.is_platform_admin:
        permissions = set(ALL)
    elif active:
        permissions = set(
            (
                await session.scalars(
                    select(Permission.key)
                    .join(RolePermission, RolePermission.permission_id == Permission.id)
                    .join(Membership, Membership.role_id == RolePermission.role_id)
                    .where(
                        Membership.user_id == user.id,
                        Membership.residential_id == active.id,
                        Membership.status == RecordStatus.ACTIVE,
                    )
                )
            ).all()
        )
    s.last_seen_at = _now()
    return AuthContext(user=user, session=s, residentials=residentials, active=active,
                       permissions=permissions)


# ─── cuenta: contraseña y 2FA ───────────────────────────────────────────


async def change_password(session: AsyncSession, user: User, current: str, new: str) -> None:
    try:
        _hasher.verify(user.password_hash or "", current)
    except (VerificationError, InvalidHashError):
        raise AuthError("La contraseña actual no es correcta.") from None
    if new == current:
        raise AuthError("La nueva contraseña debe ser distinta de la actual.")
    user.password_hash = hash_password(new)
    user.must_change_password = False
    await audit(session, action="user.change_password", entity_type="user", entity_id=user.id,
                actor_user_id=user.id)


def new_totp_secret() -> str:
    return pyotp.random_base32()


def totp_uri(secret: str, email: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name="Gestión Condominios")


async def enable_totp(session: AsyncSession, user: User, secret: str, code: str) -> None:
    if not pyotp.TOTP(secret).verify(code.strip(), valid_window=1):
        raise AuthError("Código incorrecto. Revisa la hora del teléfono y vuelve a intentarlo.")
    user.totp_secret_enc = crypto.encrypt(secret)
    user.totp_enabled = True
    await audit(session, action="user.enable_2fa", entity_type="user", entity_id=user.id,
                actor_user_id=user.id)


async def disable_totp(session: AsyncSession, user: User, code: str) -> None:
    if not user.totp_enabled or not user.totp_secret_enc:
        return
    if not pyotp.TOTP(crypto.decrypt(user.totp_secret_enc)).verify(code.strip(), valid_window=1):
        raise AuthError("Código incorrecto.")
    user.totp_enabled = False
    user.totp_secret_enc = None
    await audit(session, action="user.disable_2fa", entity_type="user", entity_id=user.id,
                actor_user_id=user.id)


async def add_membership(
    session: AsyncSession, *, user_id: uuid.UUID, residential_id: uuid.UUID, role_key: str
) -> Membership:
    role = await system_role(session, role_key)
    m = Membership(user_id=user_id, residential_id=residential_id, role_id=role.id)
    session.add(m)
    return m
