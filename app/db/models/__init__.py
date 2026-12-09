"""Importa todos los modelos para que queden registrados en ``Base.metadata``
(lo necesita Alembic para autogenerar migraciones)."""

from app.db.models.communications import (
    AutomationExecution,
    AutomationRule,
    Campaign,
    CampaignRecipient,
    GroupPost,
    MessageTemplate,
    WhatsAppGroup,
)
from app.db.models.finance import (
    AccountMovement,
    Invoice,
    MonthlyFee,
    Payment,
    PaymentAllocation,
    PaymentMethod,
)
from app.db.models.identity import (
    Membership,
    Permission,
    Role,
    RolePermission,
    User,
    UserSession,
)
from app.db.models.messaging import (
    MessagingChannel,
    VerificationChallenge,
    WhatsAppContact,
    WhatsAppConversation,
    WhatsAppMessage,
)
from app.db.models.operations import Expense, GasReading, GasRound, MonthlyReport, PettyCashMovement
from app.db.models.projects import ProjectUpdate, ResidentialProject
from app.db.models.structure import (
    Apartment,
    ApartmentResident,
    Building,
    Resident,
    Residential,
)
from app.db.models.support import (
    AuditLog,
    Document,
    KnowledgeBaseEntry,
    Notification,
    OutboxEvent,
    SupportTicket,
    TicketEvent,
    WebhookEvent,
)

__all__ = [
    "AccountMovement",
    "Apartment",
    "ApartmentResident",
    "AuditLog",
    "AutomationExecution",
    "AutomationRule",
    "Building",
    "Campaign",
    "CampaignRecipient",
    "Document",
    "Expense",
    "GasReading",
    "GasRound",
    "GroupPost",
    "Invoice",
    "KnowledgeBaseEntry",
    "Membership",
    "MessageTemplate",
    "MessagingChannel",
    "MonthlyFee",
    "MonthlyReport",
    "Notification",
    "OutboxEvent",
    "Payment",
    "PaymentAllocation",
    "PaymentMethod",
    "Permission",
    "PettyCashMovement",
    "ProjectUpdate",
    "Resident",
    "Residential",
    "ResidentialProject",
    "Role",
    "RolePermission",
    "SupportTicket",
    "TicketEvent",
    "User",
    "UserSession",
    "VerificationChallenge",
    "WebhookEvent",
    "WhatsAppContact",
    "WhatsAppConversation",
    "WhatsAppGroup",
    "WhatsAppMessage",
]
