"""Remove default contact placeholders and set the initial order sound volume."""
from alembic import op

revision = "20261219_0081"
down_revision = "20261219_0080"
branch_labels = None
depends_on = None


OLD_DEFAULTS = {
    "legal_name": "ИП Победа",
    "inn": "000000000000",
    "ogrn": "000000000000000",
    "phone": "+79990000000",
    "email": "info@example.com",
    "address": "Москва, ул. Тверская, 10",
    "working_hours": "Пн-Вс 09:00-22:00",
}


def upgrade():
    for field in OLD_DEFAULTS:
        op.alter_column("store_settings", field, server_default=None)
    op.alter_column("delivery_settings", "default_city", server_default=None)
    op.alter_column("notification_settings", "admin_order_sound_volume", server_default="1")


def downgrade():
    for field, value in OLD_DEFAULTS.items():
        op.alter_column("store_settings", field, server_default=value)
    op.alter_column("delivery_settings", "default_city", server_default="Москва")
    op.alter_column("notification_settings", "admin_order_sound_volume", server_default="0.5")
