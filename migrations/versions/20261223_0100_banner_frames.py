"""Ordered mobile story frames and advertiser disclosure."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261223_0100"
down_revision = "20261223_0099"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("banners", sa.Column("story_frames", JSONB, nullable=False, server_default="[]"))
    op.add_column("banners", sa.Column("advertiser", sa.String(255)))
    op.add_column("banners", sa.Column("erid", sa.String(100)))


def downgrade() -> None:
    for field in ("erid", "advertiser", "story_frames"):
        op.drop_column("banners", field)
