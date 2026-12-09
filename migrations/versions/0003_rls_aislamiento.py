"""Aislamiento entre residenciales con Row Level Security.

Revision ID: 0003
Revises: 0002
"""

from alembic import op

from migrations.sql_runner import is_postgres, run_sql_file

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TENANT_TABLES = [
    "buildings", "apartments", "residents", "apartment_residents", "monthly_fees",
    "invoices", "payment_methods", "payments", "payment_allocations", "account_movements",
    "messaging_channels", "whatsapp_contacts", "whatsapp_conversations", "whatsapp_messages",
    "verification_challenges", "message_templates", "campaigns", "campaign_recipients",
    "whatsapp_groups", "group_posts", "knowledge_base", "notifications", "automation_rules",
    "automation_executions", "documents", "support_tickets", "memberships", "audit_logs",
]


def upgrade() -> None:
    run_sql_file("0003_rls_aislamiento.sql")


def downgrade() -> None:
    if not is_postgres():
        return
    op.execute("DROP FUNCTION IF EXISTS app_resolve_channel(text)")
    for t in TENANT_TABLES:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {t}")
        op.execute(f"ALTER TABLE {t} DISABLE ROW LEVEL SECURITY")
