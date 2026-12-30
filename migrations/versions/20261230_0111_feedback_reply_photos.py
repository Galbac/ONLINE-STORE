"""Keep chat photos with their reply and deduplicate mobile retries."""

import sqlalchemy as sa
from alembic import op

revision = "20261230_0111"
down_revision = "20261230_0110"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("feedback_replies", sa.Column("client_message_id", sa.Uuid(), nullable=True))
    op.create_unique_constraint(
        "uq_feedback_reply_client_message", "feedback_replies",
        ["feedback_id", "from_support", "client_message_id"],
    )
    op.add_column("feedback_attachments", sa.Column("reply_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        "fk_feedback_attachments_reply", "feedback_attachments", "feedback_replies",
        ["reply_id"], ["id"], ondelete="CASCADE",
    )
    op.create_index("ix_feedback_attachments_reply_id", "feedback_attachments", ["reply_id"])
    op.add_column("feedback_attachments", sa.Column("preview", sa.LargeBinary(), nullable=True))


def downgrade():
    # Older versions can still open the originals as part of the same ticket.
    op.drop_column("feedback_attachments", "preview")
    op.drop_index("ix_feedback_attachments_reply_id", table_name="feedback_attachments")
    op.drop_constraint("fk_feedback_attachments_reply", "feedback_attachments", type_="foreignkey")
    op.drop_column("feedback_attachments", "reply_id")
    op.drop_constraint("uq_feedback_reply_client_message", "feedback_replies", type_="unique")
    op.drop_column("feedback_replies", "client_message_id")
