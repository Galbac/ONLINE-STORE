"""Keep the campaign picture when the customer reopens a message."""

import sqlalchemy as sa
from alembic import op

revision = "20261230_0110"
down_revision = "20261229_0109"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("notifications", sa.Column("image_url", sa.String(1000), nullable=True))


def downgrade():
    op.drop_column("notifications", "image_url")
