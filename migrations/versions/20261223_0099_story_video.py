"""Optional MP4 for mobile stories."""

import sqlalchemy as sa
from alembic import op

revision = "20261223_0099"
down_revision = "20261223_0098"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("banners", sa.Column("story_video_url", sa.String(500), nullable=True))


def downgrade() -> None:
    op.drop_column("banners", "story_video_url")
