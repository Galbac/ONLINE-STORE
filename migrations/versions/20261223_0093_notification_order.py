"""Link new inbox entries to their orders without parsing historical messages."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_0093"
down_revision = "20261223_0092"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("notifications", sa.Column("order_id", sa.BigInteger(), sa.ForeignKey("orders.id", ondelete="SET NULL")))
    op.create_index("ix_notifications_order_id", "notifications", ["order_id"])


def downgrade():
    op.drop_index("ix_notifications_order_id", table_name="notifications")
    op.drop_column("notifications", "order_id")
