"""Integridad financiera: tablas de solo inserción, inmutabilidad de pagos y
cuotas, coherencia de asignaciones y vista de saldos.

Revision ID: 0002
Revises: 0001
"""

from alembic import op

from migrations.sql_runner import is_postgres, run_sql_file

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0002_integridad_financiera.sql")


def downgrade() -> None:
    if not is_postgres():
        return
    op.execute("DROP VIEW IF EXISTS v_apartment_balances")
    op.execute("DROP TRIGGER IF EXISTS payment_allocations_consistency ON payment_allocations")
    op.execute("DROP TRIGGER IF EXISTS invoices_guard ON invoices")
    op.execute("DROP TRIGGER IF EXISTS payments_guard ON payments")
    op.execute("DROP TRIGGER IF EXISTS audit_logs_append_only ON audit_logs")
    op.execute("DROP TRIGGER IF EXISTS payment_allocations_append_only ON payment_allocations")
    op.execute("DROP TRIGGER IF EXISTS account_movements_append_only ON account_movements")
    op.execute("DROP FUNCTION IF EXISTS app_check_allocation()")
    op.execute("DROP FUNCTION IF EXISTS app_guard_invoice()")
    op.execute("DROP FUNCTION IF EXISTS app_guard_payment()")
    op.execute("DROP FUNCTION IF EXISTS app_forbid_mutation()")
    op.execute("ALTER TABLE invoices DROP CONSTRAINT IF EXISTS ck_invoices_period_first_day")
    op.execute("ALTER TABLE monthly_fees DROP CONSTRAINT IF EXISTS ck_monthly_fees_from_month")
