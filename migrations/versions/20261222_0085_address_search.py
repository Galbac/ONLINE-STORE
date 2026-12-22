"""Per-channel address provider preferences."""
from alembic import op
import sqlalchemy as sa

revision = "20261222_0085"
down_revision = "20261222_0084"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("delivery_settings", sa.Column("address_search", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("delivery_settings", "address_search")
