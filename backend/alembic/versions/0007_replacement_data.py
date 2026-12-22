"""Track data copies and interrupted replacement recovery."""

from alembic import op
import sqlalchemy as sa

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("projects", sa.Column("data_revision", sa.String(), nullable=True))
    op.add_column("deployments", sa.Column("data_revision", sa.String(), nullable=True))
    op.add_column("deployments", sa.Column("restore_previous", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("deployments", sa.Column("rollback_recovery_id", sa.String(), nullable=True))


def downgrade():
    op.drop_column("deployments", "rollback_recovery_id")
    op.drop_column("deployments", "restore_previous")
    op.drop_column("deployments", "data_revision")
    op.drop_column("projects", "data_revision")
