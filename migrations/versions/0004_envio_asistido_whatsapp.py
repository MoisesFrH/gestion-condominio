"""envio_asistido_whatsapp

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-07 22:08:36.208107

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0004'
down_revision: Union[str, Sequence[str], None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # batch_alter_table funciona en PostgreSQL (ALTER directo) y en SQLite (recrea la tabla).
    with op.batch_alter_table("campaign_recipients") as batch:
        batch.add_column(sa.Column("body", sa.Text(), nullable=True))
        batch.add_column(sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("sent_by_id", sa.Uuid(), nullable=True))
        batch.create_foreign_key("fk_campaign_recipients_sent_by_id_users", "users", ["sent_by_id"], ["id"],
                                 ondelete="SET NULL")
    with op.batch_alter_table("campaigns") as batch:
        batch.add_column(sa.Column("channel", sa.String(length=20), server_default="whatsapp_web", nullable=False))
        batch.add_column(sa.Column("purpose", sa.String(length=20), server_default="billing", nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("campaigns") as batch:
        batch.drop_column("purpose")
        batch.drop_column("channel")
    with op.batch_alter_table("campaign_recipients") as batch:
        batch.drop_constraint("fk_campaign_recipients_sent_by_id_users", type_="foreignkey")
        batch.drop_column("sent_by_id")
        batch.drop_column("opened_at")
        batch.drop_column("body")
