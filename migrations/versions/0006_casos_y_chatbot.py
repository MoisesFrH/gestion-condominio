"""casos_y_chatbot: casos de avería con plazo de respuesta, historial y estado del chatbot.

Revision ID: 0006
Revises: 0005
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from app.db.base import JSONType
from migrations.sql_runner import is_postgres

revision: str = "0006"
down_revision: Union[str, Sequence[str], None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if is_postgres():
        # Canal de pruebas del chatbot. ADD VALUE puede ir en la transacción (PG ≥ 12) si no se usa en ella.
        op.execute("ALTER TYPE messaging_provider ADD VALUE IF NOT EXISTS 'simulator'")

    with op.batch_alter_table("support_tickets") as batch:
        batch.add_column(sa.Column("number", sa.Integer(), server_default="0", nullable=False))
        batch.add_column(sa.Column("category", sa.String(50), nullable=True))
        batch.add_column(sa.Column("category_name", sa.String(100), nullable=True))
        batch.add_column(sa.Column("location", sa.String(200), nullable=True))
        batch.add_column(sa.Column("channel", sa.String(20), server_default="manual", nullable=False))
        batch.add_column(sa.Column("response_due_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("first_response_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("photo_document_ids", JSONType, nullable=True))
        batch.create_unique_constraint("uq_support_tickets_residential_id_id", ["residential_id", "id"])
        batch.create_unique_constraint("uq_support_tickets_residential_id_number", ["residential_id", "number"])

    with op.batch_alter_table("whatsapp_conversations") as batch:
        batch.add_column(sa.Column("bot_state", JSONType, nullable=True))

    op.create_table(
        "ticket_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"),
                  nullable=False),
        sa.Column("residential_id", sa.Uuid(), sa.ForeignKey("residentials.id", ondelete="CASCADE",
                                                             name="fk_ticket_events_residential_id_residentials"),
                  nullable=False),
        sa.Column("ticket_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL",
                                                            name="fk_ticket_events_actor_user_id_users"),
                  nullable=True),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("data", JSONType, nullable=True),
        sa.ForeignKeyConstraint(["residential_id", "ticket_id"],
                                ["support_tickets.residential_id", "support_tickets.id"], ondelete="CASCADE",
                                name="fk_ticket_events_residential_id_ticket_id_support_tickets"),
        sa.PrimaryKeyConstraint("id", name="pk_ticket_events"),
    )
    op.create_index("ix_ticket_events_residential_id_ticket_id_created_at", "ticket_events",
                    ["residential_id", "ticket_id", "created_at"])
    if is_postgres():
        op.execute("ALTER TABLE ticket_events ENABLE ROW LEVEL SECURITY")
        op.execute("""
            CREATE POLICY tenant_isolation ON ticket_events
              USING (residential_id::text = current_setting('app.residential_id', true))
              WITH CHECK (residential_id::text = current_setting('app.residential_id', true))
        """)


def downgrade() -> None:
    op.drop_table("ticket_events")
    with op.batch_alter_table("whatsapp_conversations") as batch:
        batch.drop_column("bot_state")
    with op.batch_alter_table("support_tickets") as batch:
        batch.drop_constraint("uq_support_tickets_residential_id_number", type_="unique")
        batch.drop_constraint("uq_support_tickets_residential_id_id", type_="unique")
        for col in ("photo_document_ids", "first_response_at", "response_due_at", "channel", "location",
                    "category_name", "category", "number"):
            batch.drop_column(col)
