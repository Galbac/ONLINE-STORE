"""Scope ads and mobile subscriptions to a store."""

import sqlalchemy as sa
from alembic import op

revision = "20261227_0107"
down_revision = "20261227_0106"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table, action in (("banners", "RESTRICT"), ("push_devices", "SET NULL")):
        op.add_column(table, sa.Column("store_id", sa.BigInteger(), sa.ForeignKey("pickup_points.id", ondelete=action)))
        op.create_index(f"ix_{table}_store_id", table, ["store_id"])


def downgrade() -> None:
    # Never make local ads or their pending notifications global on rollback.
    op.execute("UPDATE banners SET is_active=false WHERE store_id IS NOT NULL")
    op.execute("""DELETE FROM push_jobs j USING banners b
                  WHERE j.event='banner:'||b.id AND b.store_id IS NOT NULL AND j.status='pending'""")
    for table in ("push_devices", "banners"):
        op.drop_index(f"ix_{table}_store_id", table)
        op.drop_column(table, "store_id")
