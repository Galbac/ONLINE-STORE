import sqlite3

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import sqlite

from source.db.models.notification import Notification
from source.repositories.notification import NotificationRepository
from source.schemas.pydantic.notifications import NotificationQueryParams


@pytest.mark.parametrize(('prefix', 'expected'), [('order', [1, 2]), ('payment', [3]), ('%', []), ('_', []), ('promo%', [4]), ('promo_', [5]), ('promo/', [6]), ('', [1, 2, 3, 4, 5, 6]), (None, [1, 2, 3, 4, 5, 6])])
def test_notification_type_filter_treats_prefix_as_literal(prefix, expected):
    with sqlite3.connect(':memory:') as connection:
        connection.execute('CREATE TABLE notifications (id INTEGER, type TEXT, is_read BOOLEAN)')
        connection.executemany('INSERT INTO notifications VALUES (?, ?, ?)', [(1, 'order_status', False), (2, 'order_created', False), (3, 'payment', False), (4, 'promo%literal', False), (5, 'promo_literal', False), (6, 'promo/literal', False)])
        query = NotificationQueryParams(type=prefix)
        statement = NotificationRepository()._apply_filters(select(Notification.id), query=query).order_by(Notification.id)
        sql = str(statement.compile(dialect=sqlite.dialect(), compile_kwargs={'literal_binds': True}))
        actual = [row[0] for row in connection.execute(sql)]
        assert actual == expected
