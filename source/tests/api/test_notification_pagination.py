from datetime import datetime, timezone

import pytest
from sqlalchemy import update

from source.db.models.notification import Notification
from source.repositories.notification import NotificationRepository
from source.schemas.pydantic.notifications import NotificationQueryParams
from source.tests.api.test_profile_address_concurrency import address_database


@pytest.mark.asyncio
async def test_read_visible_notifications_does_not_consume_new_arrivals(address_database):
    factory, user_id = address_database
    repository = NotificationRepository()
    async with factory() as session:
        visible = await repository.create(
            session=session, user_id=user_id, type="payment", title="Оплата", message="Чек",
        )
        late = await repository.create(
            session=session, user_id=user_id, type="delivery", title="Доставка", message="Курьер",
        )
        for expected in [1, 0]:
            assert await repository.mark_all_as_read(
                session=session, user_id=user_id, notification_ids=[visible.id],
            ) == expected
        await session.commit()
        await session.refresh(visible)
        assert visible.is_read and visible.read_at is not None
        remaining = await repository.get_by_user_id(
            session=session, user_id=user_id, query=NotificationQueryParams(unread_only=True),
        )
        assert [row.id for row in remaining] == [late.id]
        assert await repository.mark_all_as_read(session=session, user_id=user_id) == 1
        assert await repository.count_unread_by_user_id(session=session, user_id=user_id) == 0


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


@pytest.mark.asyncio
async def test_notification_offset_pages_reflect_insertions_and_read_changes(address_database):
    factory, user_id = address_database
    timestamp = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
    repository = NotificationRepository()
    async with factory() as session:
        records = [Notification(user_id=user_id, type='order_status', title=f'Paging change {index}', message='Committed paging state', is_read=False, created_date=timestamp) for index in range(21)]
        session.add_all(records)
        await session.commit()
        ids = sorted((row.id for row in records), reverse=True)
        first = await repository.get_by_user_id(session=session, user_id=user_id, query=NotificationQueryParams())
        assert [row.id for row in first] == ids[:20]
    async with factory() as session:
        inserted = await repository.create(session=session, user_id=user_id, type='order_status', title='New event between page reads', message='New committed state', is_read=False, created_date=timestamp)
        await session.commit()
        current_ids = [inserted.id, *ids]
        second = await repository.get_by_user_id(session=session, user_id=user_id, query=NotificationQueryParams(page=2))
        assert [row.id for row in second] == current_ids[20:]
        assert await repository.count_by_user_id(session=session, user_id=user_id) == 22
        read_ids = [row.id for row in second]
        await session.execute(update(Notification).where(Notification.id.in_(read_ids)).values(is_read=True, read_at=timestamp))
        await session.commit()
    async with factory() as session:
        query = NotificationQueryParams(page=2, unread_only=True)
        assert await repository.get_by_user_id(session=session, user_id=user_id, query=query) == []
        assert await repository.count_by_user_id(session=session, user_id=user_id, query=query) == 20
        remaining = await repository.get_by_user_id(session=session, user_id=user_id, query=NotificationQueryParams(unread_only=True))
        assert [row.id for row in remaining] == current_ids[:20]
