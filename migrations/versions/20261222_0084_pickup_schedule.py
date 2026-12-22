"""Optional weekly opening hours for each pickup point."""
from alembic import op
import sqlalchemy as sa

revision = "20261222_0084"
down_revision = "20261221_0083"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("pickup_points", sa.Column("schedule", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("pickup_points", "schedule")
