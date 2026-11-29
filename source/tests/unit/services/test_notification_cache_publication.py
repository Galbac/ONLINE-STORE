import asyncio
from datetime import datetime

import pytest

from source.services.notification_cache import NotificationCacheService
from source.tests.unit.services.test_notification_service import (
    FakeNotificationRepository,
    FakeRedisService,
    build_notification,
    get_notifications,
)


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation', ['read', 'created'])
async def test_late_notification_reader_does_not_restore_pre_mutation_list(mutation):
    captured, release = asyncio.Event(), asyncio.Event()
    redis = FakeRedisService()

    class Repository(FakeNotificationRepository):
        async def get_by_user_id(self, *, session, user_id, query):
            result = await super().get_by_user_id(session=session, user_id=user_id, query=query)
            if not captured.is_set():
                captured.set()
                await release.wait()
            return result

    repository = Repository()
    task = asyncio.create_task(get_notifications(repository=repository, redis_service=redis))
    try:
        await asyncio.wait_for(captured.wait(), 1)
        if mutation == 'read':
            await repository.mark_as_read(session=None, notification=repository.notifications[0])
        else:
            repository.notifications.append(build_notification(notification_id=4, user_id=1, type='payment', is_read=False, created_at=datetime(2026, 5, 12, 12)))
        await NotificationCacheService().invalidate_user(redis_service=redis, user_id=1)
        release.set()
        await task
        for _ in range(2):
            current = await get_notifications(repository=repository, redis_service=redis)
            if mutation == 'read':
                assert all(item.is_read for item in current.items)
                assert current.unread_count == 0
            else:
                assert {item.id for item in current.items} == {1, 2, 4}
                assert current.total == 3
                assert current.unread_count == 2
    finally:
        release.set()
        await task
