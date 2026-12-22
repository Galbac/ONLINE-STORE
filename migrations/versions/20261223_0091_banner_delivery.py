"""Schedule campaign visibility on the website, mobile hero and story feed."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_0091"
down_revision = "20261223_0090"
branch_labels = None
depends_on = None


def upgrade():
    for column in ("web_enabled", "hero_enabled", "stories_enabled"):
        op.add_column("banners", sa.Column(column, sa.Boolean(), server_default=sa.true(), nullable=False))
    for column in ("starts_at", "ends_at"):
        op.add_column("banners", sa.Column(column, sa.DateTime(timezone=True)))
    op.create_check_constraint("banner_period", "banners", "starts_at < ends_at")
    op.create_check_constraint("banner_placement", "banners", "web_enabled OR hero_enabled OR stories_enabled")


def downgrade():
    op.drop_constraint("banner_placement", "banners", type_="check")
    op.drop_constraint("banner_period", "banners", type_="check")
    for column in ("ends_at", "starts_at", "stories_enabled", "hero_enabled", "web_enabled"):
        op.drop_column("banners", column)
