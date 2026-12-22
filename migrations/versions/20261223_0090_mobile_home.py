"""Store the configurable layout of the mobile storefront."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_0090"
down_revision = "20261223_0089"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("store_settings", sa.Column("mobile_home", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("store_settings", "mobile_home")
