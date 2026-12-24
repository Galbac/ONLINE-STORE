"""Optional delivery point confirmed by the customer."""

from alembic import op
import sqlalchemy as sa

revision = "20261224_0101"
down_revision = "20261223_0100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("addresses", sa.Column("latitude", sa.Float(), nullable=True))
    op.add_column("addresses", sa.Column("longitude", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("addresses", "longitude")
    op.drop_column("addresses", "latitude")
