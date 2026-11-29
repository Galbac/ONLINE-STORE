from datetime import datetime, timezone

import pytest

from source.db.models.notification import Notification
from source.repositories.notification import NotificationRepository
from source.schemas.pydantic.notifications import NotificationQueryParams
from source.tests.api.test_profile_address_concurrency import address_database


@pytest.mark.asyncio
@pytest.mark.parametrize('unread_only,limit,records_count', [(False, 7, 47), (True, 11, 47), (False, 100, 1001), (True, 100, 1001)])
async def test_notification_pages_have_stable_order_when_timestamps_are_equal(address_database, unread_only, limit, records_count):
    factory, user_id = address_database
    timestamp = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
    async with factory() as session:
        records = [Notification(user_id=user_id, type='order_status', title=f'Equal timestamp {index}', message='Pagination regression', is_read=index % 3 == 0, created_date=timestamp) for index in range(records_count)]
        session.add_all(records)
        await session.commit()
        expected = sorted((row.id for row in records if not unread_only or not row.is_read), reverse=True)
    repository = NotificationRepository()
    actual = []
    for page in range(1, (len(expected) + limit - 1) // limit + 1):
        async with factory() as session:
            query = NotificationQueryParams(page=page, limit=limit, unread_only=unread_only)
            rows = await repository.get_by_user_id(session=session, user_id=user_id, query=query)
            assert await repository.count_by_user_id(session=session, user_id=user_id, query=query) == len(expected)
            assert [row.id for row in rows] == expected[(page - 1) * limit:page * limit]
            actual.extend(row.id for row in rows)
    assert actual == expected
    assert len(set(actual)) == len(actual)
    async with factory() as session:
        query = NotificationQueryParams(page=(len(expected) + limit - 1) // limit + 1, limit=limit, unread_only=unread_only)
        assert await repository.get_by_user_id(session=session, user_id=user_id, query=query) == []
        assert await repository.count_by_user_id(session=session, user_id=user_id, query=query) == len(expected)
