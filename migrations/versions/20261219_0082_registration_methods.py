"""Configure the allowed registration verification methods."""
from alembic import op
import sqlalchemy as sa

revision = "20261219_0082"
down_revision = "20261219_0081"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("store_settings", sa.Column(
        "registration_verification_methods", sa.JSON(), nullable=False, server_default='["email"]',
    ))


def downgrade():
    op.drop_column("store_settings", "registration_verification_methods")
