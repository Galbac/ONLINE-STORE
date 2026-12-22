"""Count daily product opens by visitor."""
from alembic import op
import sqlalchemy as sa

revision = "20261221_0083"
down_revision = "20261219_0082"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "product_views",
        sa.Column("product_id", sa.BigInteger(), sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False),
        sa.Column("view_date", sa.Date(), nullable=False),
        sa.Column("visitor_key", sa.String(34), nullable=False),
        sa.Column("view_count", sa.BigInteger(), nullable=False, server_default="1"),
        sa.PrimaryKeyConstraint("product_id", "view_date", "visitor_key"),
    )


def downgrade():
    op.drop_table("product_views")
