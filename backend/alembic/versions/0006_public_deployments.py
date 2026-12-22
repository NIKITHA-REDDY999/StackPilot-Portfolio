"""Store explicit consent for public deployment."""

from alembic import op
import sqlalchemy as sa

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("deployments", sa.Column("public_requested", sa.Boolean(), nullable=True))


def downgrade():
    op.drop_column("deployments", "public_requested")
