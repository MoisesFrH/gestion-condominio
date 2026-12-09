"""operación interna: gastos, caja chica, informe mensual y lecturas del gas.

Revision ID: 0008
Revises: 0007
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from migrations.sql_runner import is_postgres

TABLES = ("expenses", "petty_cash_movements", "monthly_reports", "gas_rounds", "gas_readings")


# revision identifiers, used by Alembic.
revision: str = '0008'
down_revision: str | Sequence[str] | None = '0007'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('gas_rounds',
    sa.Column('residential_id', sa.Uuid(), nullable=False),
    sa.Column('period', sa.Date(), nullable=False),
    sa.Column('unit', sa.String(length=20), nullable=False),
    sa.Column('price_cents', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=20), server_default='open', nullable=False),
    sa.Column('billed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('notice_campaign_id', sa.Uuid(), nullable=True),
    sa.Column('created_by_id', sa.Uuid(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.CheckConstraint('price_cents >= 0', name=op.f('ck_gas_rounds_price')),
    sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], name=op.f('fk_gas_rounds_created_by_id_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['notice_campaign_id'], ['campaigns.id'], name=op.f('fk_gas_rounds_notice_campaign_id_campaigns'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['residential_id'], ['residentials.id'], name=op.f('fk_gas_rounds_residential_id_residentials'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_gas_rounds')),
    sa.UniqueConstraint('residential_id', 'id', name=op.f('uq_gas_rounds_residential_id_id')),
    sa.UniqueConstraint('residential_id', 'period', name=op.f('uq_gas_rounds_residential_id_period'))
    )
    op.create_table('monthly_reports',
    sa.Column('residential_id', sa.Uuid(), nullable=False),
    sa.Column('period', sa.Date(), nullable=False),
    sa.Column('campaign_id', sa.Uuid(), nullable=True),
    sa.Column('created_by_id', sa.Uuid(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['campaign_id'], ['campaigns.id'], name=op.f('fk_monthly_reports_campaign_id_campaigns'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], name=op.f('fk_monthly_reports_created_by_id_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['residential_id'], ['residentials.id'], name=op.f('fk_monthly_reports_residential_id_residentials'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_monthly_reports')),
    sa.UniqueConstraint('residential_id', 'period', name=op.f('uq_monthly_reports_residential_id_period'))
    )
    op.create_table('expenses',
    sa.Column('residential_id', sa.Uuid(), nullable=False),
    sa.Column('spent_on', sa.Date(), nullable=False),
    sa.Column('description', sa.String(length=300), nullable=False),
    sa.Column('category', sa.String(length=60), nullable=False),
    sa.Column('supplier', sa.String(length=200), nullable=True),
    sa.Column('amount_cents', sa.BigInteger(), nullable=False),
    sa.Column('source', sa.String(length=20), server_default='bank', nullable=False),
    sa.Column('receipt_document_id', sa.Uuid(), nullable=True),
    sa.Column('ticket_id', sa.Uuid(), nullable=True),
    sa.Column('project_id', sa.Uuid(), nullable=True),
    sa.Column('created_by_id', sa.Uuid(), nullable=True),
    sa.Column('voided_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('voided_by_id', sa.Uuid(), nullable=True),
    sa.Column('void_reason', sa.Text(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.CheckConstraint('(voided_at IS NULL) = (void_reason IS NULL)', name=op.f('ck_expenses_void')),
    sa.CheckConstraint('amount_cents > 0', name=op.f('ck_expenses_amount')),
    sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], name=op.f('fk_expenses_created_by_id_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['receipt_document_id'], ['documents.id'], name=op.f('fk_expenses_receipt_document_id_documents'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['residential_id', 'project_id'], ['residential_projects.residential_id', 'residential_projects.id'], name='fk_expenses_project'),
    sa.ForeignKeyConstraint(['residential_id', 'ticket_id'], ['support_tickets.residential_id', 'support_tickets.id'], name='fk_expenses_ticket'),
    sa.ForeignKeyConstraint(['residential_id'], ['residentials.id'], name=op.f('fk_expenses_residential_id_residentials'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['voided_by_id'], ['users.id'], name=op.f('fk_expenses_voided_by_id_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_expenses')),
    sa.UniqueConstraint('residential_id', 'id', name=op.f('uq_expenses_residential_id_id'))
    )
    with op.batch_alter_table('expenses', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_expenses_residential_id_spent_on'), ['residential_id', 'spent_on'], unique=False)

    op.create_table('gas_readings',
    sa.Column('residential_id', sa.Uuid(), nullable=False),
    sa.Column('round_id', sa.Uuid(), nullable=False),
    sa.Column('apartment_id', sa.Uuid(), nullable=False),
    sa.Column('reading', sa.Numeric(precision=12, scale=3), nullable=True),
    sa.Column('previous_reading', sa.Numeric(precision=12, scale=3), nullable=True),
    sa.Column('photo_document_id', sa.Uuid(), nullable=True),
    sa.Column('source', sa.String(length=20), server_default='web', nullable=False),
    sa.Column('reported_by', sa.String(length=120), nullable=True),
    sa.Column('invoice_id', sa.Uuid(), nullable=True),
    sa.Column('amount_cents', sa.Integer(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.CheckConstraint('reading IS NULL OR reading >= 0', name=op.f('ck_gas_readings_reading')),
    sa.ForeignKeyConstraint(['photo_document_id'], ['documents.id'], name=op.f('fk_gas_readings_photo_document_id_documents'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['residential_id', 'apartment_id'], ['apartments.residential_id', 'apartments.id'], name='fk_gas_readings_apartment'),
    sa.ForeignKeyConstraint(['residential_id', 'invoice_id'], ['invoices.residential_id', 'invoices.id'], name='fk_gas_readings_invoice'),
    sa.ForeignKeyConstraint(['residential_id', 'round_id'], ['gas_rounds.residential_id', 'gas_rounds.id'], name='fk_gas_readings_round'),
    sa.ForeignKeyConstraint(['residential_id'], ['residentials.id'], name=op.f('fk_gas_readings_residential_id_residentials'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_gas_readings')),
    sa.UniqueConstraint('round_id', 'apartment_id', name=op.f('uq_gas_readings_round_id_apartment_id'))
    )
    with op.batch_alter_table('gas_readings', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_gas_readings_residential_id_apartment_id'), ['residential_id', 'apartment_id'], unique=False)

    op.create_table('petty_cash_movements',
    sa.Column('residential_id', sa.Uuid(), nullable=False),
    sa.Column('occurred_on', sa.Date(), nullable=False),
    sa.Column('kind', sa.String(length=20), nullable=False),
    sa.Column('amount_cents', sa.BigInteger(), nullable=False),
    sa.Column('description', sa.String(length=300), nullable=False),
    sa.Column('expense_id', sa.Uuid(), nullable=True),
    sa.Column('created_by_id', sa.Uuid(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.CheckConstraint('amount_cents <> 0', name=op.f('ck_petty_cash_movements_amount')),
    sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], name=op.f('fk_petty_cash_movements_created_by_id_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['residential_id', 'expense_id'], ['expenses.residential_id', 'expenses.id'], name='fk_petty_cash_expense'),
    sa.ForeignKeyConstraint(['residential_id'], ['residentials.id'], name=op.f('fk_petty_cash_movements_residential_id_residentials'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_petty_cash_movements')),
    )
    with op.batch_alter_table('petty_cash_movements', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_petty_cash_movements_residential_id_occurred_on'), ['residential_id', 'occurred_on'], unique=False)

    if is_postgres():
        for table in TABLES:
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"""
                CREATE POLICY tenant_isolation ON {table}
                  USING (residential_id::text = current_setting('app.residential_id', true))
                  WITH CHECK (residential_id::text = current_setting('app.residential_id', true))
            """)


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('petty_cash_movements', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_petty_cash_movements_residential_id_occurred_on'))

    op.drop_table('petty_cash_movements')
    with op.batch_alter_table('gas_readings', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_gas_readings_residential_id_apartment_id'))

    op.drop_table('gas_readings')
    with op.batch_alter_table('expenses', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_expenses_residential_id_spent_on'))

    op.drop_table('expenses')
    op.drop_table('monthly_reports')
    op.drop_table('gas_rounds')
