"""Remember when processing an out-of-hours order may start."""

import sqlalchemy as sa
from alembic import op

revision = "20270101_0113"
down_revision = "20261231_0112"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("orders", sa.Column("preorder_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("orders", "preorder_at")
