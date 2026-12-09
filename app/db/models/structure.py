"""Residencial, edificios, apartamentos y residentes."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import NOW, Base, JSONType, Timestamps, UUIDPk, tenant_fk, tenant_rel
from app.db.enums import ApartmentStatus, RecordStatus, ResidentRelation, pg_enum


class Residential(UUIDPk, Timestamps, Base):
    __tablename__ = "residentials"

    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    legal_name: Mapped[str | None] = mapped_column(String(200))
    tax_id: Mapped[str | None] = mapped_column(String(50))
    address: Mapped[str | None] = mapped_column(Text)
    city: Mapped[str | None] = mapped_column(String(100))
    country: Mapped[str] = mapped_column(String(2), default="DO", server_default="DO")  # ISO-3166
    currency: Mapped[str] = mapped_column(String(3), default="DOP", server_default="DOP")  # ISO-4217
    timezone: Mapped[str] = mapped_column(
        String(64), default="America/Santo_Domingo", server_default="America/Santo_Domingo"
    )
    default_due_day: Mapped[int] = mapped_column(Integer, default=10, server_default="10")
    payment_instructions: Mapped[str | None] = mapped_column(Text)  # "¿cómo pago?" del bot
    contact_info: Mapped[str | None] = mapped_column(Text)  # "¿a quién contacto?"
    settings: Mapped[dict] = mapped_column(JSONType, default=dict, server_default="{}")
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class Building(UUIDPk, Timestamps, Base):
    __tablename__ = "buildings"
    __table_args__ = (
        UniqueConstraint("residential_id", "code"),
        UniqueConstraint("residential_id", "id"),  # destino de FKs compuestas
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    code: Mapped[str] = mapped_column(String(20))  # "A", "B", "Torre 1"
    name: Mapped[str] = mapped_column(String(100))
    floors: Mapped[int | None] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(Text)


class Apartment(UUIDPk, Timestamps, Base):
    __tablename__ = "apartments"
    __table_args__ = (
        tenant_fk("building_id", "buildings"),
        UniqueConstraint("residential_id", "number"),
        UniqueConstraint("residential_id", "id"),
        Index(None, "residential_id", "building_id", "floor"),
        Index(None, "residential_id", "status"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    building_id: Mapped[uuid.UUID]
    number: Mapped[str] = mapped_column(String(30))  # "A-101"
    floor: Mapped[int | None] = mapped_column(Integer)
    area_sqm: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    status: Mapped[ApartmentStatus] = mapped_column(
        pg_enum(ApartmentStatus), default=ApartmentStatus.AVAILABLE, server_default="available"
    )
    joined_at: Mapped[date] = mapped_column(Date, server_default=func.current_date())
    notes: Mapped[str | None] = mapped_column(Text)

    building: Mapped[Building] = tenant_rel("Apartment", "building_id", "Building")
    residents: Mapped[list[ApartmentResident]] = relationship(
        primaryjoin="and_(Apartment.id == foreign(ApartmentResident.apartment_id), "
        "Apartment.residential_id == ApartmentResident.residential_id)",
        viewonly=True,
    )


class Resident(UUIDPk, Timestamps, Base):
    __tablename__ = "residents"
    __table_args__ = (
        UniqueConstraint("residential_id", "id"),
        UniqueConstraint("residential_id", "whatsapp_phone"),
        Index(None, "residential_id", "status"),
        Index(None, "residential_id", "full_name"),
        Index(None, "residential_id", "document_id_hash"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(  # acceso opcional al portal
        ForeignKey("users.id", ondelete="SET NULL"), unique=True
    )
    full_name: Mapped[str] = mapped_column(String(200))
    document_id_enc: Mapped[str | None] = mapped_column(Text)  # cifrado AES-256-GCM
    document_id_hash: Mapped[str | None] = mapped_column(String(64))  # HMAC para búsqueda exacta
    phone: Mapped[str | None] = mapped_column(String(20))  # E.164
    whatsapp_phone: Mapped[str | None] = mapped_column(String(20))  # E.164, identifica en el bot
    email: Mapped[str | None] = mapped_column(String(320))
    status: Mapped[RecordStatus] = mapped_column(
        pg_enum(RecordStatus), default=RecordStatus.ACTIVE, server_default="active"
    )
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=NOW
    )
    # Consentimientos de comunicación
    whatsapp_opt_in: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    whatsapp_opt_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    whatsapp_opt_in_source: Mapped[str | None] = mapped_column(String(50))
    email_opt_in: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    marketing_opt_in: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # Segundo factor del chatbot (si se usa PIN en lugar de OTP por email)
    chat_pin_hash: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)


class ApartmentResident(UUIDPk, Timestamps, Base):
    """Vínculo residente ↔ apartamento con sus permisos."""

    __tablename__ = "apartment_residents"
    __table_args__ = (
        tenant_fk("apartment_id", "apartments", ondelete="CASCADE"),
        tenant_fk("resident_id", "residents", ondelete="CASCADE"),
        UniqueConstraint("apartment_id", "resident_id"),
        Index(None, "residential_id", "resident_id"),
        Index(None, "residential_id", "relation"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    apartment_id: Mapped[uuid.UUID]
    resident_id: Mapped[uuid.UUID]
    relation: Mapped[ResidentRelation] = mapped_column(pg_enum(ResidentRelation))
    is_primary_contact: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    is_billing_responsible: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    can_view_financials: Mapped[bool] = mapped_column(  # bot y portal
        Boolean, default=False, server_default=false()
    )
    receives_communications: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true()
    )
    start_date: Mapped[date] = mapped_column(Date, server_default=func.current_date())
    end_date: Mapped[date | None] = mapped_column(Date)  # vínculo histórico si no es NULL

    apartment: Mapped[Apartment] = tenant_rel("ApartmentResident", "apartment_id", "Apartment")
    resident: Mapped[Resident] = tenant_rel("ApartmentResident", "resident_id", "Resident")
