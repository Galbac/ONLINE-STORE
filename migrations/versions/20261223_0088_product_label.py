"""Optional structured food label for product details."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_0088"
down_revision = "20261223_0087"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("products", sa.Column("food_info", sa.JSON()))


def downgrade():
    op.drop_column("products", "food_info")
