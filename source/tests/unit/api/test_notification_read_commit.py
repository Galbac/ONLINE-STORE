from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from source.api.api_v1.views.notifications import mark_notification_as_read
from source.common.commiter import Commiter
from source.repositories.notification import NotificationRepository
from source.schemas.pydantic.notifications import NotificationListResponse, NotificationResponse
from source.services.notification_cache import NotificationCacheService
from source.services.notifications import NotificationService
from source.services.redis import RedisService
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
@pytest.mark.parametrize('commit_fails', [False, True])
async def test_notification_read_invalidates_after_commit_and_preserves_cache_on_failure(commit_fails):
    now = datetime(2026, 11, 28, tzinfo=timezone.utc)
    notification = SimpleNamespace(id=7, user_id=11, order_id=None, type='order_status', title='Заказ', message='Собирается', image_url=None, is_read=False, read_at=None, created_date=now)
    original = NotificationListResponse(items=[NotificationResponse(id=7, type=notification.type, title=notification.title, message=notification.message, is_read=False, read_at=None, created_at=now)], total=1, unread_count=1, page=1, limit=20, pages=1)
    values = {'notifications:11:warm': original.model_dump_json(), 'notifications:12:warm': 'foreign-cache'}
    events = []

    class Redis:
        async def set(self, key, value, *, ttl_seconds=None):
            assert events == ['commit']
            values[key] = value

        async def delete_by_pattern(self, pattern):
            events.append('invalidate')
            for key in list(values):
                if key.startswith(pattern.removesuffix('*')):
                    del values[key]

    class Repository:
        async def get_by_id(self, **kwargs):
            return notification

        async def mark_as_read(self, **kwargs):
            notification.is_read = True
            notification.read_at = now
            return notification

    class Transaction:
        async def commit(self):
            events.append('commit')
            if commit_fails:
                raise RuntimeError('Commit failed')
            # A separate reader completes with the old snapshot before commit.
            values['notifications:11:concurrent'] = original.model_dump_json()

        async def rollback(self):
            events.append('rollback')

    dependencies = {AsyncSession: None, RedisService: Redis(), Commiter: Transaction(), NotificationService: NotificationService(), NotificationRepository: Repository(), NotificationCacheService: NotificationCacheService()}

    class Container:
        async def get(self, key, component):
            return dependencies[key]

    request = Request({'type': 'http', 'state': {'dishka_container': Container()}})
    call = mark_notification_as_read(notification_id=7, current_user=SimpleNamespace(id=11, is_active=True, is_deleted=False), ___dishka_request=request, ___dishka_websocket=None)
    if commit_fails:
        with pytest.raises(RuntimeError, match='Commit failed'):
            await call
        assert events == ['commit', 'rollback']
        assert values['notifications:11:warm'] == original.model_dump_json()
    else:
        response = await call
        assert response.is_read is True
        assert events == ['commit', 'invalidate']
        assert not any(key.startswith('notifications:11:') for key in values)
    assert values['notifications:12:warm'] == 'foreign-cache'
