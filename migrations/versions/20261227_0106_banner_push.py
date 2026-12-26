"""One FCM announcement per published banner."""
import sqlalchemy as sa
from alembic import op

revision = "20261227_0106"
down_revision = "20261225_0105"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("banners", sa.Column("push_title", sa.String(65)))
    op.add_column("banners", sa.Column("push_body", sa.String(180)))
    op.add_column("banners", sa.Column("push_sent", sa.Boolean(), nullable=False, server_default="false"))


def downgrade() -> None:
    op.execute("DELETE FROM push_jobs WHERE kind='banner' AND status='pending'")
    for field in ("push_sent", "push_body", "push_title"):
        op.drop_column("banners", field)
