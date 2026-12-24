"""Configurable WhatsApp support contact."""
import sqlalchemy as sa
from alembic import op

revision = "20261224_0104"
down_revision = "20261224_0103"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("store_settings", sa.Column("whatsapp_phone", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("store_settings", "whatsapp_phone")
