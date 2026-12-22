"""Configure the last booking time for delivery and pickup intervals."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_0092"
down_revision = "20261223_0091"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("delivery_settings", sa.Column("slot_lead_minutes", sa.Integer(), nullable=False, server_default="45"))


def downgrade():
    op.drop_column("delivery_settings", "slot_lead_minutes")
