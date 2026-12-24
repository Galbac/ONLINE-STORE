"""Private entrance photo for active courier deliveries."""
import sqlalchemy as sa
from alembic import op

revision = "20261224_0103"
down_revision = "20261224_0102"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("addresses", sa.Column("entrance_photo", sa.LargeBinary(), nullable=True))


def downgrade() -> None:
    op.drop_column("addresses", "entrance_photo")
