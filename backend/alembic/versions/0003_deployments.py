"""Persist local Docker deployments.

Revision ID: 0003
Revises: 0002
"""
from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "deployments",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("plan_id", sa.String(), sa.ForeignKey("deployment_plans.id"), nullable=False),
        sa.Column("replaces_id", sa.String(), sa.ForeignKey("deployments.id"), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=False),
        sa.Column("app_port", sa.Integer(), nullable=False),
        sa.Column("host_port", sa.Integer(), nullable=True),
        sa.Column("container_id", sa.String(), nullable=True),
        sa.Column("image_id", sa.String(), nullable=True),
        sa.Column("cleanup_pending", sa.Boolean(), nullable=False),
        sa.Column("error_code", sa.String(), nullable=True),
        sa.Column("build_log", sa.Text(), nullable=False),
        sa.Column("runtime_log", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_deployments_project_id", "deployments", ["project_id"])
    op.execute("""CREATE UNIQUE INDEX uq_deployment_builder ON deployments (1)
        WHERE status IN ('queued','building','starting','cancelling')""")


def downgrade():
    op.drop_table("deployments")
