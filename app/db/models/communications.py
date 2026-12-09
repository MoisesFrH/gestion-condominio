"""Plantillas, campañas, grupos (publicación manual) y recordatorios automáticos."""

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

from app.db.base import Base, CreatedAt, JSONType, Timestamps, UUIDPk, tenant_fk, tenant_rel
from app.db.enums import (
    AutomationAction,
    AutomationAudience,
    AutomationTrigger,
    CampaignStatus,
    ExecutionStatus,
    GroupPostStatus,
    RecipientStatus,
    TemplateCategory,
    TemplateProviderStatus,
    pg_enum,
)


class MessageTemplate(UUIDPk, Timestamps, Base):
    __tablename__ = "message_templates"
    __table_args__ = (
        UniqueConstraint("residential_id", "provider_name", "language"),
        UniqueConstraint("residential_id", "id"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(String(100))
    provider_name: Mapped[str] = mapped_column(String(100))  # nombre en Meta (snake_case)
    category: Mapped[TemplateCategory] = mapped_column(pg_enum(TemplateCategory))
    language: Mapped[str] = mapped_column(String(10), default="es", server_default="es")
    body: Mapped[str] = mapped_column(Text)  # "Hola, {{nombre}}. Tu cuota del apartamento…"
    variables: Mapped[list] = mapped_column(JSONType, default=list, server_default="[]")
    header: Mapped[str | None] = mapped_column(Text)
    footer: Mapped[str | None] = mapped_column(Text)
    provider_template_id: Mapped[str | None] = mapped_column(String(64))
    provider_status: Mapped[TemplateProviderStatus] = mapped_column(
        pg_enum(TemplateProviderStatus),
        default=TemplateProviderStatus.DRAFT,
        server_default="draft",
    )
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())


class Campaign(UUIDPk, Timestamps, Base):
    __tablename__ = "campaigns"
    __table_args__ = (
        tenant_fk("template_id", "message_templates"),
        UniqueConstraint("residential_id", "id"),
        Index(None, "residential_id", "status", "scheduled_at"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(String(200))
    # whatsapp_web: lo envía una persona desde su WhatsApp Web (envío asistido)
    # cloud_api: lo envía el sistema por la API oficial (fase posterior)
    channel: Mapped[str] = mapped_column(String(20), default="whatsapp_web", server_default="whatsapp_web")
    # billing: relacionado con pagos (cuotas, recordatorios) · general: avisos del residencial
    purpose: Mapped[str] = mapped_column(String(20), default="billing", server_default="billing")
    template_id: Mapped[uuid.UUID | None]
    free_text_body: Mapped[str | None] = mapped_column(Text)  # solo con ventana de 24 h abierta
    audience_filter: Mapped[dict] = mapped_column(JSONType)
    status: Mapped[CampaignStatus] = mapped_column(
        pg_enum(CampaignStatus), default=CampaignStatus.DRAFT, server_default="draft"
    )
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    total_recipients: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    sent_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    failed_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    skipped_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))

    template = tenant_rel("Campaign", "template_id", "MessageTemplate")


class CampaignRecipient(UUIDPk, Timestamps, Base):
    __tablename__ = "campaign_recipients"
    __table_args__ = (
        tenant_fk("campaign_id", "campaigns", ondelete="CASCADE"),
        tenant_fk("resident_id", "residents", ondelete="CASCADE"),
        tenant_fk("contact_id", "whatsapp_contacts"),
        UniqueConstraint("campaign_id", "resident_id"),  # control de duplicados
        Index(None, "residential_id", "campaign_id", "status"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    campaign_id: Mapped[uuid.UUID]
    resident_id: Mapped[uuid.UUID]
    contact_id: Mapped[uuid.UUID | None]
    phone: Mapped[str] = mapped_column(String(20))  # congelado al construir la audiencia
    rendered_variables: Mapped[dict] = mapped_column(JSONType, default=dict, server_default="{}")
    body: Mapped[str | None] = mapped_column(Text)  # mensaje final, con las variables ya sustituidas
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # abierto en WhatsApp Web
    sent_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    status: Mapped[RecipientStatus] = mapped_column(
        pg_enum(RecipientStatus), default=RecipientStatus.PENDING, server_default="pending"
    )
    skip_reason: Mapped[str | None] = mapped_column(String(100))
    error_code: Mapped[str | None] = mapped_column(String(50))
    error_message: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WhatsAppGroup(UUIDPk, Timestamps, Base):
    """Registro interno de grupos. Publicación manual (ver arquitectura §3.9)."""

    __tablename__ = "whatsapp_groups"
    __table_args__ = (UniqueConstraint("residential_id", "id"),)

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    invite_link: Mapped[str | None] = mapped_column(Text)
    provider_group_id: Mapped[str | None] = mapped_column(String(100))  # reservado
    audience_note: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())


class GroupPost(UUIDPk, Timestamps, Base):
    __tablename__ = "group_posts"
    __table_args__ = (
        tenant_fk("group_id", "whatsapp_groups", ondelete="CASCADE"),
        Index(None, "residential_id", "group_id", "status"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    group_id: Mapped[uuid.UUID]
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[GroupPostStatus] = mapped_column(
        pg_enum(GroupPostStatus), default=GroupPostStatus.DRAFT, server_default="draft"
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )


class AutomationRule(UUIDPk, Timestamps, Base):
    __tablename__ = "automation_rules"
    __table_args__ = (
        tenant_fk("template_id", "message_templates"),
        UniqueConstraint("residential_id", "id"),
        Index(None, "residential_id", "is_active"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(String(200))
    trigger: Mapped[AutomationTrigger] = mapped_column(
        pg_enum(AutomationTrigger),
        default=AutomationTrigger.INVOICE_DUE_OFFSET,
        server_default="invoice_due_offset",
    )
    offset_days: Mapped[int] = mapped_column(Integer)  # −5 antes; 0 el día; +30 después
    action: Mapped[AutomationAction] = mapped_column(pg_enum(AutomationAction))
    template_id: Mapped[uuid.UUID | None]
    audience: Mapped[AutomationAudience] = mapped_column(
        pg_enum(AutomationAudience),
        default=AutomationAudience.BILLING_RESPONSIBLE,
        server_default="billing_responsible",
    )
    send_window_start: Mapped[str] = mapped_column(String(5), default="09:00", server_default="09:00")
    send_window_end: Mapped[str] = mapped_column(String(5), default="20:00", server_default="20:00")
    allowed_weekdays: Mapped[list[int]] = mapped_column(  # ISO: 1 = lunes
        JSONType, default=lambda: [1, 2, 3, 4, 5, 6], server_default="[1,2,3,4,5,6]"
    )
    min_outstanding_cents: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class AutomationExecution(UUIDPk, CreatedAt, Base):
    """Un envío por (regla, cuota, residente). NULLS NOT DISTINCT: los avisos al
    administrador (resident_id NULL) tampoco se duplican."""

    __tablename__ = "automation_executions"
    __table_args__ = (
        tenant_fk("rule_id", "automation_rules", ondelete="CASCADE"),
        tenant_fk("invoice_id", "invoices", ondelete="CASCADE"),
        tenant_fk("resident_id", "residents"),
        UniqueConstraint(
            "rule_id", "invoice_id", "resident_id", postgresql_nulls_not_distinct=True
        ),
        Index(None, "residential_id", "status"),
    )

    residential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("residentials.id", ondelete="CASCADE")
    )
    rule_id: Mapped[uuid.UUID]
    invoice_id: Mapped[uuid.UUID]
    resident_id: Mapped[uuid.UUID | None]
    status: Mapped[ExecutionStatus] = mapped_column(
        pg_enum(ExecutionStatus), default=ExecutionStatus.PENDING, server_default="pending"
    )
    skip_reason: Mapped[str | None] = mapped_column(String(100))
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("whatsapp_messages.id", ondelete="SET NULL"), unique=True
    )
    error: Mapped[str | None] = mapped_column(Text)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
