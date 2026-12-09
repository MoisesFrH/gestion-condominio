"""número de WhatsApp del personal: los canales tienen un propósito (residentes o personal).

Revision ID: 0009
Revises: 0008
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '0009'
down_revision: str | Sequence[str] | None = '0008'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('messaging_channels') as batch:
        batch.add_column(sa.Column('purpose', sa.String(length=20), server_default='residents', nullable=False))


def downgrade() -> None:
    with op.batch_alter_table('messaging_channels') as batch:
        batch.drop_column('purpose')
