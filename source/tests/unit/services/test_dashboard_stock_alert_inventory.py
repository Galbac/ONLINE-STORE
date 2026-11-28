import sqlite3
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import sqlite

from source.services.admin_dashboard import AdminDashboardService


@pytest.mark.asyncio
async def test_inventory_excludes_pending_alerts_for_deleted_products() -> None:
    database = sqlite3.connect(':memory:')
    database.row_factory = sqlite3.Row
    database.executescript('''
        CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, is_deleted BOOLEAN);
        CREATE TABLE stock_alerts (id INTEGER PRIMARY KEY, product_id INTEGER, is_notified BOOLEAN);
        INSERT INTO products VALUES (1, 'Existing product', 0), (2, 'Deleted product', 1);
        INSERT INTO stock_alerts VALUES
            (1, 1, 0), (2, 1, 0), (3, 1, 1),
            (4, 2, 0), (5, 2, 0), (6, 2, 0);
    ''')
    session = AsyncMock()

    async def execute(statement):
        response = MagicMock()
        response.all.return_value = []
        response.scalars.return_value.all.return_value = []
        response.scalar.return_value = 0
        response.one.return_value = (None, 0)
        if 'stock_alerts' in str(statement):
            query = str(statement.compile(dialect=sqlite.dialect(), compile_kwargs={'literal_binds': True}))
            rows = database.execute(query).fetchall()
            response.scalar.return_value = rows[0][0] if rows else 0
            response.all.return_value = [SimpleNamespace(**dict(row)) for row in rows]
        return response

    session.execute.side_effect = execute
    permissions = MagicMock()
    permissions.get_user_permissions.return_value = ['admin:dashboard:read']
    try:
        analytics = await AdminDashboardService().get_full_analytics(
            session=session, redis_service=AsyncMock(), permission_service=permissions,
            user=SimpleNamespace(is_active=True, is_deleted=False, role='admin'),
            period='custom', date_from=date(2000, 2, 10), date_to=date(2000, 2, 11),
        )
        assert analytics.inventory.active_stock_alerts == 2
        assert [(item.product_id, item.product_name, item.waiting_users_count)
                for item in analytics.inventory.top_stock_alerts] == [(1, 'Existing product', 2)]
    finally:
        database.close()
