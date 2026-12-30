"""Per-market release policies and installation statistics."""

import sqlalchemy as sa
from alembic import op

revision = "20261231_0112"
down_revision = "20261230_0111"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "app_releases",
        sa.Column("store", sa.String(16), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("policy", sa.JSON(), nullable=False),
    )
    op.create_table(
        "app_installations",
        sa.Column("store", sa.String(16), primary_key=True),
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("build", sa.Integer(), nullable=False),
        sa.Column("first_build", sa.Integer(), nullable=False),
        sa.Column("clicks", sa.BigInteger(), nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_app_installations_user_id", "app_installations", ["user_id"])


def downgrade():
    op.drop_table("app_installations")
    op.drop_table("app_releases")
