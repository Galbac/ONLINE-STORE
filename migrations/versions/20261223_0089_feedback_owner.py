"""Owner for feedback sent from an authenticated customer profile."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_0089"
down_revision = "20261223_0088"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("feedbacks", sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="SET NULL")))
    op.create_index("ix_feedbacks_user_id", "feedbacks", ["user_id"])


def downgrade():
    op.drop_index("ix_feedbacks_user_id", table_name="feedbacks")
    op.drop_column("feedbacks", "user_id")
