"""Base de conocimiento, incidencias, notificaciones, documentos, auditoría e
infraestructura (outbox y webhooks)."""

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
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import NOW, Base, CreatedAt, JSONType, Timestamps, UUIDPk, tenant_fk
from app.db.enums import (
    ActorType,
    DocumentKind,
    KnowledgeCategory,
    KnowledgeVisibility,
    NotificationType,
    OutboxStatus,
    TicketPriority,
    TicketStatus,
    pg_enum,
)


class KnowledgeBaseEntry(UUIDPk, Timestamps, Base):
    __tablename__ = "knowledge_base"
    __table_args__ = (
        Index(None, "residential_id", "visibility", "is_active"),
        Index(None, "residential_id", "category"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    category: Mapped[KnowledgeCategory] = mapped_column(pg_enum(KnowledgeCategory))
    title: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text)
    visibility: Mapped[KnowledgeVisibility] = mapped_column(
        pg_enum(KnowledgeVisibility),
        default=KnowledgeVisibility.RESIDENTS,
        server_default="residents",
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # avisos temporales
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("documents.id", ondelete="SET NULL")
    )
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )


class SupportTicket(UUIDPk, Timestamps, Base):
    """Incidencias y derivaciones del chatbot a una persona."""

    __tablename__ = "support_tickets"
    __table_args__ = (
        tenant_fk("conversation_id", "whatsapp_conversations"),
        tenant_fk("resident_id", "residents"),
        tenant_fk("apartment_id", "apartments"),
        Index(None, "residential_id", "status", "priority"),
        UniqueConstraint("residential_id", "id"),
        UniqueConstraint("residential_id", "number"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    conversation_id: Mapped[uuid.UUID | None]
    resident_id: Mapped[uuid.UUID | None]
    apartment_id: Mapped[uuid.UUID | None]
    subject: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[TicketStatus] = mapped_column(
        pg_enum(TicketStatus), default=TicketStatus.OPEN, server_default="open"
    )
    priority: Mapped[TicketPriority] = mapped_column(
        pg_enum(TicketPriority), default=TicketPriority.NORMAL, server_default="normal"
    )
    assigned_to_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Casos (averías y comprobantes) abiertos desde el chatbot o a mano
    number: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # nº de caso del residencial
    category: Mapped[str | None] = mapped_column(String(50))  # clave del tipo («agua», «electricidad»…)
    category_name: Mapped[str | None] = mapped_column(String(100))  # nombre del tipo al abrirlo
    location: Mapped[str | None] = mapped_column(String(200))
    channel: Mapped[str] = mapped_column(String(20), default="manual", server_default="manual")
    response_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # plazo de respuesta
    first_response_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    photo_document_ids: Mapped[list | None] = mapped_column(JSONType)  # fotos enviadas por el residente


class TicketEvent(UUIDPk, CreatedAt, Base):
    """Historial de un caso: apertura, cambios, notas internas y mensajes con el residente."""

    __tablename__ = "ticket_events"
    __table_args__ = (
        tenant_fk("ticket_id", "support_tickets", ondelete="CASCADE"),
        Index(None, "residential_id", "ticket_id", "created_at"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    ticket_id: Mapped[uuid.UUID]
    kind: Mapped[str] = mapped_column(String(30))  # created | status | priority | assigned | note | reply | resident
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    body: Mapped[str | None] = mapped_column(Text)
    data: Mapped[dict | None] = mapped_column(JSONType)


class Notification(UUIDPk, CreatedAt, Base):
    __tablename__ = "notifications"
    __table_args__ = (
        Index(None, "residential_id", "user_id", "read_at"),
        Index(None, "residential_id", "created_at"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(  # NULL → todos los usuarios con permiso
        ForeignKey("users.id", ondelete="CASCADE")
    )
    type: Mapped[NotificationType] = mapped_column(pg_enum(NotificationType))
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str | None] = mapped_column(Text)
    link: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict | None] = mapped_column(JSONType)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Document(UUIDPk, CreatedAt, Base):
    __tablename__ = "documents"
    __table_args__ = (Index(None, "residential_id", "kind"),)

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="RESTRICT")
    )
    kind: Mapped[DocumentKind] = mapped_column(pg_enum(DocumentKind))
    storage_key: Mapped[str] = mapped_column(Text, unique=True)  # ruta en el bucket privado
    file_name: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    uploaded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )


class AuditLog(UUIDPk, CreatedAt, Base):
    """Auditoría de solo inserción (trigger)."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index(None, "residential_id", "entity_type", "entity_id"),
        Index(None, "residential_id", "created_at"),
        Index(None, "actor_user_id", "created_at"),
    )

    residential_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("residentials.id", ondelete="RESTRICT")
    )
    actor_type: Mapped[ActorType] = mapped_column(pg_enum(ActorType))
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    action: Mapped[str] = mapped_column(String(100))  # "payment.create", "invoice.void"…
    entity_type: Mapped[str] = mapped_column(String(50))
    entity_id: Mapped[str] = mapped_column(String(64))
    before: Mapped[dict | None] = mapped_column(JSONType)
    after: Mapped[dict | None] = mapped_column(JSONType)
    ip_address: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(String(64))


class OutboxEvent(UUIDPk, CreatedAt, Base):
    """Evento escrito en la MISMA transacción que el cambio de negocio; un
    despachador lo pasa a la cola. Así ningún envío se pierde ni se duplica."""

    __tablename__ = "outbox_events"
    __table_args__ = (Index(None, "status", "available_at"),)

    residential_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    topic: Mapped[str] = mapped_column(String(100))  # "whatsapp.send", "notification.create"…
    payload: Mapped[dict] = mapped_column(JSONType)
    status: Mapped[OutboxStatus] = mapped_column(
        pg_enum(OutboxStatus), default=OutboxStatus.PENDING, server_default="pending"
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=NOW)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WebhookEvent(UUIDPk, Base):
    """Webhooks recibidos (firma ya verificada): idempotencia y reprocesado."""

    __tablename__ = "webhook_events"
    __table_args__ = (UniqueConstraint("provider", "external_id"),)

    provider: Mapped[str] = mapped_column(String(30))
    external_id: Mapped[str] = mapped_column(String(128))  # hash del cuerpo o id del evento
    payload: Mapped[dict] = mapped_column(JSONType)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=NOW)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    error: Mapped[str | None] = mapped_column(Text)
