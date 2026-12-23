"""Publish mobile feed cards independently of the hero and stories."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_0094"
down_revision = "20261223_0093"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("banners", sa.Column("feed_enabled", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.drop_constraint("banner_placement", "banners", type_="check")
    op.create_check_constraint("banner_placement", "banners", "web_enabled OR hero_enabled OR stories_enabled OR feed_enabled")


def downgrade():
    # Keep feed-only campaigns unpublished on clients that cannot display them.
    op.execute("""
        UPDATE banners SET is_active = false, stories_enabled = true
        WHERE NOT (web_enabled OR hero_enabled OR stories_enabled)
    """)
    op.drop_constraint("banner_placement", "banners", type_="check")
    op.create_check_constraint("banner_placement", "banners", "web_enabled OR hero_enabled OR stories_enabled")
    op.drop_column("banners", "feed_enabled")
    op.execute("""
        UPDATE store_settings SET mobile_home = jsonb_set(
            mobile_home::jsonb, '{sections}',
            CASE WHEN (mobile_home->'sections')::jsonb = '["feed"]'::jsonb THEN '["catalog"]'::jsonb
                 ELSE (mobile_home->'sections')::jsonb - 'feed' END
        )::json WHERE (mobile_home->'sections')::jsonb ? 'feed'
    """)
