"""Keep a conversation for each support request."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_0096"
down_revision = "20261223_0095"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "feedback_replies",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("feedback_id", sa.BigInteger(), sa.ForeignKey("feedbacks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("from_support", sa.Boolean(), nullable=False),
        sa.Column("created_date", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_date", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_feedback_replies_feedback_id", "feedback_replies", ["feedback_id"])


def downgrade():
    op.drop_table("feedback_replies")
