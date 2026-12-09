"""proyectos: obras del residencial y sus avances.

Revision ID: 0007
Revises: 0006
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from migrations.sql_runner import is_postgres

revision: str = "0007"
down_revision: Union[str, Sequence[str], None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NOW = sa.text("CURRENT_TIMESTAMP")


def _rls(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY tenant_isolation ON {table}
          USING (residential_id::text = current_setting('app.residential_id', true))
          WITH CHECK (residential_id::text = current_setting('app.residential_id', true))
    """)


def upgrade() -> None:
    op.create_table(
        "residential_projects",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("residential_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("status", sa.String(20), server_default="planned", nullable=False),
        sa.Column("progress", sa.Integer(), server_default="0", nullable=False),
        sa.Column("building_id", sa.Uuid(), nullable=True),
        sa.Column("location", sa.String(200), nullable=True),
        sa.Column("contractor", sa.String(200), nullable=True),
        sa.Column("budget_cents", sa.BigInteger(), nullable=True),
        sa.Column("start_date", sa.Date(), nullable=True),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("finished_on", sa.Date(), nullable=True),
        sa.Column("visible_to_residents", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("created_by_id", sa.Uuid(), nullable=True),
        sa.CheckConstraint("progress >= 0 AND progress <= 100", name="ck_residential_projects_progress"),
        sa.CheckConstraint("budget_cents IS NULL OR budget_cents >= 0", name="ck_residential_projects_budget"),
        sa.ForeignKeyConstraint(["residential_id"], ["residentials.id"], ondelete="CASCADE",
                                name="fk_residential_projects_residential_id_residentials"),
        sa.ForeignKeyConstraint(["residential_id", "building_id"], ["buildings.residential_id", "buildings.id"],
                                ondelete="SET NULL",
                                name="fk_residential_projects_residential_id_building_id_buildings"),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"], ondelete="SET NULL",
                                name="fk_residential_projects_created_by_id_users"),
        sa.PrimaryKeyConstraint("id", name="pk_residential_projects"),
        sa.UniqueConstraint("residential_id", "id", name="uq_residential_projects_residential_id_id"),
    )
    op.create_index("ix_residential_projects_residential_id_status", "residential_projects",
                    ["residential_id", "status"])

    op.create_table(
        "project_updates",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("residential_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(20), nullable=True),
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column("campaign_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(["residential_id"], ["residentials.id"], ondelete="CASCADE",
                                name="fk_project_updates_residential_id_residentials"),
        sa.ForeignKeyConstraint(["residential_id", "project_id"],
                                ["residential_projects.residential_id", "residential_projects.id"],
                                ondelete="CASCADE",
                                name="fk_project_updates_project_id_residential_projects"),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], ondelete="SET NULL",
                                name="fk_project_updates_actor_user_id_users"),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"], ondelete="SET NULL",
                                name="fk_project_updates_campaign_id_campaigns"),
        sa.PrimaryKeyConstraint("id", name="pk_project_updates"),
    )
    op.create_index("ix_project_updates_residential_id_project_id_created_at", "project_updates",
                    ["residential_id", "project_id", "created_at"])
    if is_postgres():
        _rls("residential_projects")
        _rls("project_updates")


def downgrade() -> None:
    op.drop_table("project_updates")
    op.drop_table("residential_projects")
