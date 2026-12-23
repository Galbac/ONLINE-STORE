"""Publish individual promo codes as online coupons only with explicit opt-in."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_0095"
down_revision = "20261223_0094"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("promo_codes", sa.Column("show_in_app", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade():
    op.drop_column("promo_codes", "show_in_app")
