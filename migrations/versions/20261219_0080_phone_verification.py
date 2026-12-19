"""Choose the customer phone verification channel."""
from alembic import op
import sqlalchemy as sa

revision = "20261219_0080"
down_revision = "20261126_0079"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("store_settings", sa.Column("phone_verification_method", sa.String(8), nullable=False, server_default="sms"))


def downgrade():
    op.drop_column("store_settings", "phone_verification_method")
