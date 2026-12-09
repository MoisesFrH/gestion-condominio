"""Enumeraciones del dominio. Se guardan como tipos ENUM de PostgreSQL."""

from __future__ import annotations

import enum

from sqlalchemy import Enum as SAEnum


def pg_enum(cls: type[enum.Enum]) -> SAEnum:
    """ENUM nativo con el nombre en snake_case y los valores (no los nombres) del enum."""
    name = "".join("_" + c.lower() if c.isupper() else c for c in cls.__name__).lstrip("_")
    return SAEnum(cls, name=name, values_callable=lambda e: [m.value for m in e])


class ApartmentStatus(enum.StrEnum):
    OCCUPIED = "occupied"
    AVAILABLE = "available"
    MAINTENANCE = "maintenance"


class ResidentRelation(enum.StrEnum):
    OWNER = "owner"
    TENANT = "tenant"
    AUTHORIZED_FAMILY = "authorized_family"


class RecordStatus(enum.StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"


class InvoiceStatus(enum.StrEnum):
    PENDING = "pending"
    PARTIALLY_PAID = "partially_paid"
    PAID = "paid"
    OVERDUE = "overdue"  # lo marca un job diario; la verdad está en importes y fechas
    VOID = "void"


class InvoiceSource(enum.StrEnum):
    RECURRING = "recurring"
    MANUAL = "manual"


class PaymentStatus(enum.StrEnum):
    CONFIRMED = "confirmed"
    REVERSED = "reversed"


class PaymentMethodKind(enum.StrEnum):
    BANK_TRANSFER = "bank_transfer"
    CASH = "cash"
    CARD = "card"
    OTHER = "other"


class MovementType(enum.StrEnum):
    CHARGE = "charge"  # +  emisión de cuota
    PAYMENT = "payment"  # −  pago recibido
    ADJUSTMENT = "adjustment"  # ±  ajuste manual autorizado
    VOID_CHARGE = "void_charge"  # −  anulación de cuota
    PAYMENT_REVERSAL = "payment_reversal"  # +  reversión de pago


class ActorType(enum.StrEnum):
    USER = "user"
    SYSTEM = "system"
    BOT = "bot"
    WEBHOOK = "webhook"


class MessagingProvider(enum.StrEnum):
    WHATSAPP_CLOUD = "whatsapp_cloud"
    SIMULATOR = "simulator"  # canal de pruebas dentro del sistema (no envía nada a WhatsApp)


class MessageDirection(enum.StrEnum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


class MessageStatus(enum.StrEnum):
    RECEIVED = "received"
    QUEUED = "queued"
    SENT = "sent"
    DELIVERED = "delivered"
    READ = "read"
    FAILED = "failed"


class MessageSender(enum.StrEnum):
    RESIDENT = "resident"
    BOT = "bot"
    USER = "user"
    SYSTEM = "system"
    CAMPAIGN = "campaign"


class ConversationStatus(enum.StrEnum):
    BOT = "bot"
    HUMAN = "human"
    CLOSED = "closed"


class VerificationChannel(enum.StrEnum):
    EMAIL_OTP = "email_otp"
    PIN = "pin"


class TemplateCategory(enum.StrEnum):
    UTILITY = "utility"
    MARKETING = "marketing"
    AUTHENTICATION = "authentication"


class TemplateProviderStatus(enum.StrEnum):
    DRAFT = "draft"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    PAUSED = "paused"
    DISABLED = "disabled"


class CampaignStatus(enum.StrEnum):
    DRAFT = "draft"
    SCHEDULED = "scheduled"
    SENDING = "sending"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class RecipientStatus(enum.StrEnum):
    PENDING = "pending"
    SKIPPED = "skipped"
    SENT = "sent"
    DELIVERED = "delivered"
    READ = "read"
    FAILED = "failed"


class KnowledgeCategory(enum.StrEnum):
    FAQ = "faq"
    REGULATION = "regulation"
    COEXISTENCE_RULES = "coexistence_rules"
    SCHEDULE = "schedule"
    BANKING = "banking"
    PROCEDURE = "procedure"
    CONTACT = "contact"
    NOTICE = "notice"
    OTHER = "other"


class KnowledgeVisibility(enum.StrEnum):
    RESIDENTS = "residents"  # el chatbot puede usarlo
    INTERNAL = "internal"  # solo personal administrativo


class NotificationType(enum.StrEnum):
    PAYMENT_RECORDED = "payment_recorded"
    PAYMENT_REVERSED = "payment_reversed"
    HANDOFF_REQUESTED = "handoff_requested"
    INVOICE_OVERDUE = "invoice_overdue"
    DELIVERY_FAILED = "delivery_failed"
    BALANCE_ADJUSTED = "balance_adjusted"
    TICKET_CREATED = "ticket_created"
    DEBT_ESCALATION = "debt_escalation"
    SYSTEM = "system"


class AutomationTrigger(enum.StrEnum):
    INVOICE_DUE_OFFSET = "invoice_due_offset"


class AutomationAction(enum.StrEnum):
    SEND_WHATSAPP_TEMPLATE = "send_whatsapp_template"
    NOTIFY_ADMIN = "notify_admin"


class AutomationAudience(enum.StrEnum):
    BILLING_RESPONSIBLE = "billing_responsible"
    FINANCIAL_CONTACTS = "financial_contacts"


class ExecutionStatus(enum.StrEnum):
    PENDING = "pending"
    SENT = "sent"
    SKIPPED = "skipped"
    FAILED = "failed"


class DocumentKind(enum.StrEnum):
    PAYMENT_RECEIPT = "payment_receipt"
    ACCOUNT_STATEMENT = "account_statement"
    REGULATION = "regulation"
    KNOWLEDGE_ATTACHMENT = "knowledge_attachment"
    REPORT_EXPORT = "report_export"
    OTHER = "other"


class TicketStatus(enum.StrEnum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"
    CLOSED = "closed"


class TicketPriority(enum.StrEnum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"


class GroupPostStatus(enum.StrEnum):
    DRAFT = "draft"
    PUBLISHED_MANUALLY = "published_manually"
    DISCARDED = "discarded"


class OutboxStatus(enum.StrEnum):
    PENDING = "pending"
    DISPATCHED = "dispatched"
    FAILED = "failed"
