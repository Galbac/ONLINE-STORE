"""Aggregated house and entrance reviews, without customer identifiers."""
import sqlalchemy as sa
from alembic import op

revision = "20261224_0102"
down_revision = "20261224_0101"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "address_reviews",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("key", sa.String(400), unique=True, nullable=False),
        sa.Column("city", sa.String(100), nullable=False),
        sa.Column("street", sa.String(150), nullable=False),
        sa.Column("house", sa.String(50), nullable=False),
        sa.Column("building", sa.String(50), nullable=False),
        sa.Column("entrance", sa.String(20), nullable=False),
        sa.Column("latitude", sa.Float),
        sa.Column("longitude", sa.Float),
        sa.Column("verified", sa.Boolean, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("deliveries", sa.Integer, nullable=False),
        sa.Column("reason", sa.String(160), nullable=False),
        sa.Column("created_date", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_date", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_address_reviews_verified", "address_reviews", ["verified"])


def downgrade() -> None:
    op.drop_table("address_reviews")
