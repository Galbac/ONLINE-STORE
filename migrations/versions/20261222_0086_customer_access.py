"""Shared customer profiles and per-client authentication settings."""
from alembic import op
import sqlalchemy as sa

revision = "20261222_0086"
down_revision = "20261222_0085"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("store_settings", sa.Column("customer_auth", sa.JSON()))
    for field in ("surname", "patronymic", "city"):
        op.add_column("users", sa.Column(field, sa.String(100)))
    op.add_column("users", sa.Column("birth_date", sa.Date()))
    op.add_column("users", sa.Column("is_email_verified", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.alter_column("users", "password_hash", nullable=True)


def downgrade():
    # Do not silently disable passwordless accounts during a rollback.
    op.alter_column("users", "password_hash", nullable=False)
    for field in ("is_email_verified", "birth_date", "city", "patronymic", "surname"):
        op.drop_column("users", field)
    op.drop_column("store_settings", "customer_auth")
