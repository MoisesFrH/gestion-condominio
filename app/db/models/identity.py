"""Usuarios del panel, sesiones y control de acceso (RBAC)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAt, Timestamps, UUIDPk
from app.db.enums import RecordStatus, pg_enum


class User(UUIDPk, Timestamps, Base):
    """Persona que entra al panel (administración) o al portal (residente)."""

    __tablename__ = "users"

    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(320), unique=True)
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    password_hash: Mapped[str | None] = mapped_column(Text)  # argon2id
    totp_secret_enc: Mapped[str | None] = mapped_column(Text)  # cifrado AES-GCM
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    is_platform_admin: Mapped[bool] = mapped_column(  # Superadministrador
        Boolean, default=False, server_default=false()
    )
    status: Mapped[RecordStatus] = mapped_column(
        pg_enum(RecordStatus), default=RecordStatus.ACTIVE, server_default="active"
    )
    # Contraseña provisional puesta por un administrador: se pide cambiarla al entrar.
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    failed_login_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    memberships: Mapped[list[Membership]] = relationship(back_populates="user")


class UserSession(UUIDPk, CreatedAt, Base):
    """Sesión en servidor, revocable. La cookie solo lleva un token aleatorio;
    aquí se guarda su hash (SHA-256), nunca el token."""

    __tablename__ = "user_sessions"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    mfa_passed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    active_residential_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("residentials.id", ondelete="SET NULL")
    )
    ip_address: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(Text)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Role(UUIDPk, Timestamps, Base):
    """Rol. ``residential_id`` NULL → rol de sistema (plantilla común)."""

    __tablename__ = "roles"
    __table_args__ = (
        UniqueConstraint("residential_id", "key", postgresql_nulls_not_distinct=True),
    )

    residential_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    key: Mapped[str] = mapped_column(String(50))  # superadmin | admin | staff | resident | …
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(Text)
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    permissions: Mapped[list[Permission]] = relationship(secondary="role_permissions")


class Permission(UUIDPk, Base):
    """Catálogo global, p. ej. ``payments.create``, ``residents.read``."""

    __tablename__ = "permissions"

    key: Mapped[str] = mapped_column(String(100), unique=True)
    module: Mapped[str] = mapped_column(String(50))
    description: Mapped[str | None] = mapped_column(Text)


class RolePermission(Base):
    __tablename__ = "role_permissions"

    role_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True
    )
    permission_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("permissions.id", ondelete="CASCADE"), primary_key=True
    )


class Membership(UUIDPk, Timestamps, Base):
    """Pertenencia de un usuario a un residencial con un rol."""

    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("user_id", "residential_id"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE"), index=True
    )
    role_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("roles.id", ondelete="RESTRICT"))
    status: Mapped[RecordStatus] = mapped_column(
        pg_enum(RecordStatus), default=RecordStatus.ACTIVE, server_default="active"
    )

    user: Mapped[User] = relationship(back_populates="memberships")
    role: Mapped[Role] = relationship()
