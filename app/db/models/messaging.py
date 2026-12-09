"""WhatsApp: canal, contactos, conversaciones, mensajes y verificación del bot."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import NOW, Base, CreatedAt, JSONType, Timestamps, UUIDPk, tenant_fk, tenant_rel
from app.db.enums import (
    ConversationStatus,
    MessageDirection,
    MessageSender,
    MessageStatus,
    MessagingProvider,
    VerificationChannel,
    pg_enum,
)


class MessagingChannel(UUIDPk, Timestamps, Base):
    """Número de WhatsApp de un residencial (de residentes o del personal). El token va cifrado."""

    __tablename__ = "messaging_channels"
    __table_args__ = (UniqueConstraint("residential_id", "id"),)

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    provider: Mapped[MessagingProvider] = mapped_column(
        pg_enum(MessagingProvider),
        default=MessagingProvider.WHATSAPP_CLOUD,
        server_default="whatsapp_cloud",
    )
    display_phone: Mapped[str] = mapped_column(String(20))
    phone_number_id: Mapped[str] = mapped_column(String(50), unique=True)  # enruta webhooks
    business_account_id: Mapped[str] = mapped_column(String(50))
    access_token_enc: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # «residents»: el número del chatbot de los residentes. «staff»: el número del personal, que solo
    # atiende a quienes toman las lecturas del gas.
    purpose: Mapped[str] = mapped_column(String(20), default="residents", server_default="residents")


class WhatsAppContact(UUIDPk, Timestamps, Base):
    __tablename__ = "whatsapp_contacts"
    __table_args__ = (
        tenant_fk("resident_id", "residents"),
        UniqueConstraint("residential_id", "wa_id"),
        UniqueConstraint("residential_id", "id"),
        Index(None, "residential_id", "resident_id"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    wa_id: Mapped[str] = mapped_column(String(20))  # número sin "+", tal como lo envía Meta
    profile_name: Mapped[str | None] = mapped_column(String(200))
    resident_id: Mapped[uuid.UUID | None]  # NULL → número no registrado
    last_inbound_at: Mapped[datetime | None] = mapped_column(  # abre la ventana de 24 h
        DateTime(timezone=True)
    )
    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    resident = tenant_rel("WhatsAppContact", "resident_id", "Resident")


class WhatsAppConversation(UUIDPk, Timestamps, Base):
    __tablename__ = "whatsapp_conversations"
    __table_args__ = (
        tenant_fk("channel_id", "messaging_channels"),
        tenant_fk("contact_id", "whatsapp_contacts", ondelete="CASCADE"),
        tenant_fk("verified_resident_id", "residents"),
        UniqueConstraint("residential_id", "id"),
        Index(None, "residential_id", "status", "last_message_at"),
        Index(None, "residential_id", "contact_id"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    channel_id: Mapped[uuid.UUID]
    contact_id: Mapped[uuid.UUID]
    status: Mapped[ConversationStatus] = mapped_column(
        pg_enum(ConversationStatus), default=ConversationStatus.BOT, server_default="bot"
    )
    assigned_to_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    # Sesión verificada del bot: para qué residente y hasta cuándo.
    verified_resident_id: Mapped[uuid.UUID | None]
    verified_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    handoff_reason: Mapped[str | None] = mapped_column(Text)
    bot_state: Mapped[dict | None] = mapped_column(JSONType)  # paso en curso del chatbot
    last_message_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=NOW
    )

    contact = tenant_rel("WhatsAppConversation", "contact_id", "WhatsAppContact")
    verified_resident = tenant_rel("WhatsAppConversation", "verified_resident_id", "Resident")


class WhatsAppMessage(UUIDPk, CreatedAt, Base):
    __tablename__ = "whatsapp_messages"
    __table_args__ = (
        tenant_fk("conversation_id", "whatsapp_conversations", ondelete="CASCADE"),
        Index(None, "residential_id", "conversation_id", "created_at"),
        Index(None, "residential_id", "status"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    conversation_id: Mapped[uuid.UUID]
    direction: Mapped[MessageDirection] = mapped_column(pg_enum(MessageDirection))
    sender: Mapped[MessageSender] = mapped_column(pg_enum(MessageSender))
    provider_message_id: Mapped[str | None] = mapped_column(  # wamid: idempotencia de webhooks
        String(128), unique=True
    )
    type: Mapped[str] = mapped_column(String(30))  # text | template | interactive | document …
    body: Mapped[str | None] = mapped_column(Text)
    template_name: Mapped[str | None] = mapped_column(String(100))
    payload: Mapped[dict | None] = mapped_column(JSONType)  # sin secretos
    bot_tool_calls: Mapped[list | None] = mapped_column(JSONType)  # trazabilidad del bot
    status: Mapped[MessageStatus] = mapped_column(pg_enum(MessageStatus))
    error_code: Mapped[str | None] = mapped_column(String(50))
    error_message: Mapped[str | None] = mapped_column(Text)
    sent_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    campaign_recipient_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("campaign_recipients.id", ondelete="SET NULL"), unique=True
    )
    status_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VerificationChallenge(UUIDPk, CreatedAt, Base):
    """Reto del chatbot: OTP enviado al email o PIN personal."""

    __tablename__ = "verification_challenges"
    __table_args__ = (
        tenant_fk("conversation_id", "whatsapp_conversations", ondelete="CASCADE"),
        tenant_fk("resident_id", "residents", ondelete="CASCADE"),
        Index(None, "residential_id", "conversation_id", "created_at"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    conversation_id: Mapped[uuid.UUID]
    resident_id: Mapped[uuid.UUID]
    channel: Mapped[VerificationChannel] = mapped_column(pg_enum(VerificationChannel))
    code_hash: Mapped[str | None] = mapped_column(Text)  # NULL si es PIN
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, default=5, server_default="5")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
