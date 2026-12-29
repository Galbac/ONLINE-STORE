"""Notify open document views when a publication changes."""

from alembic import op

revision = "20261229_0109"
down_revision = "20261229_0108"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TRIGGER grocery_live AFTER INSERT OR DELETE OR UPDATE ON legal_documents
        FOR EACH ROW EXECUTE FUNCTION grocery_live_event('settings')""")


def downgrade():
    op.execute("DROP TRIGGER grocery_live ON legal_documents")
