"""Persistent deployment monitoring and incidents."""

from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "monitoring_config",
        sa.Column("deployment_id", sa.String(), sa.ForeignKey("deployments.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("values", sa.JSON(), nullable=False),
    )
    op.create_table(
        "metric_samples",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("deployment_id", sa.String(), sa.ForeignKey("deployments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sampled_at", sa.Integer(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
    )
    op.create_index("ix_metric_samples_sampled_at", "metric_samples", ["sampled_at"])
    op.create_index("ix_metric_samples_deployment_time", "metric_samples", ["deployment_id", "sampled_at"])
    op.create_table(
        "incidents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("deployment_id", sa.String(), sa.ForeignKey("deployments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("severity", sa.String(), nullable=False),
        sa.Column("detected_at", sa.Integer(), nullable=False),
        sa.Column("last_seen_at", sa.Integer(), nullable=False),
        sa.Column("resolved_at", sa.Integer(), nullable=True),
        sa.Column("diagnosis", sa.JSON(), nullable=False),
    )
    op.create_index("ix_incidents_deployment_id", "incidents", ["deployment_id"])
    op.create_index("uq_incidents_active_condition", "incidents", ["deployment_id", "category"], unique=True,
                    sqlite_where=sa.text("resolved_at IS NULL"))
    op.create_table(
        "incident_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("incident_id", sa.Integer(), sa.ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("occurred_at", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("notify", sa.Boolean(), nullable=False),
        sa.Column("read_at", sa.Integer(), nullable=True),
    )
    op.create_index("ix_incident_events_incident_time", "incident_events", ["incident_id", "occurred_at"])


def downgrade():
    op.drop_table("incident_events")
    op.drop_table("incidents")
    op.drop_table("metric_samples")
    op.drop_table("monitoring_config")
