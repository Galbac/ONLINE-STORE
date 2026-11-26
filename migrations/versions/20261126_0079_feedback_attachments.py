"""Store private feedback images atomically with their feedback."""
from alembic import op
import sqlalchemy as sa

revision = "20261126_0079"
down_revision = "20261006_0078"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "feedback_attachments",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("feedback_id", sa.BigInteger(), sa.ForeignKey("feedbacks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("mime_type", sa.String(100), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
    )
    op.create_index("ix_feedback_attachments_feedback_id", "feedback_attachments", ["feedback_id"])


def downgrade() -> None:
    op.drop_table("feedback_attachments")
