"""Optional mobile artwork and call to action for store campaigns."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_0087"
down_revision = "20261222_0086"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("banners", sa.Column("mobile_image_url", sa.String(500)))
    op.add_column("banners", sa.Column("button_text", sa.String(32)))


def downgrade():
    op.drop_column("banners", "button_text")
    op.drop_column("banners", "mobile_image_url")
