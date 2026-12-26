"""Mobile banner button counters."""
import sqlalchemy as sa
from alembic import op

revision = "20261225_0105"
down_revision = "20261224_0104"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "banner_clicks",
        sa.Column("banner_id", sa.BigInteger(), sa.ForeignKey("banners.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("placement", sa.String(8), primary_key=True),
        sa.Column("visitor_key", sa.String(34), primary_key=True),
        sa.Column("click_count", sa.BigInteger(), nullable=False, server_default="1"),
    )


def downgrade() -> None:
    op.drop_table("banner_clicks")
