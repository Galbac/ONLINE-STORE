from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from source.api.api_v1.views.push_notifications import (
    broadcast_push,
    get_vapid_public_key,
    send_test_push,
    subscribe_push,
    unsubscribe_push,
)
from source.db.models.choises.enum import UserRole
from source.db.models.push_subscription import PushSubscription
from source.schemas.pydantic.push_subscription import (
    PushSubscriptionCreate,
    PushSubscriptionKeys,
    SendPushNotificationRequest,
)


def _unwrap(fn):
    return getattr(fn, "__dishka_orig_func__", fn)


@pytest.mark.asyncio
async def test_get_vapid_public_key():
    mock_service = MagicMock()
    mock_service.get_public_key.return_value = "test_vapid_public_key_123"

    response = await _unwrap(get_vapid_public_key)(web_push_service=mock_service)
    assert response.public_key == "test_vapid_public_key_123"


@pytest.mark.asyncio
async def test_subscribe_push_success():
    mock_session = AsyncMock()
    mock_commiter = AsyncMock()
    mock_repo = AsyncMock()

    now = datetime.now(timezone.utc)
    mock_subscription = PushSubscription(
        id=42,
        user_id=1,
        endpoint="https://fcm.googleapis.com/wp/audit-abc",
        p256dh="key1",
        auth="key2",
        is_active=True,
        created_date=now,
        updated_date=now,
    )
    mock_repo.get_by_endpoint.return_value = None
    mock_repo.save_or_update.return_value = mock_subscription

    payload = PushSubscriptionCreate(
        endpoint="https://fcm.googleapis.com/wp/audit-abc",
        keys=PushSubscriptionKeys(p256dh="key1", auth="key2"),
        user_agent="Mozilla/5.0",
    )
    user = SimpleNamespace(id=1, role=UserRole.CUSTOMER)

    response = await _unwrap(subscribe_push)(
        body=payload,
        current_user=user,
        session=mock_session,
        commiter=mock_commiter,
        push_subscription_repository=mock_repo,
    )

    assert response.id == 42
    assert response.endpoint == "https://fcm.googleapis.com/wp/audit-abc"
    assert response.is_active is True
    mock_commiter.commit.assert_called_once()


@pytest.mark.asyncio
async def test_unsubscribe_push_missing_endpoint():
    mock_session = AsyncMock()
    mock_commiter = AsyncMock()
    mock_repo = AsyncMock()

    with pytest.raises(HTTPException) as exc_info:
        await _unwrap(unsubscribe_push)(
            body={},
            session=mock_session,
            commiter=mock_commiter,
            push_subscription_repository=mock_repo,
        )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_unsubscribe_push_success():
    mock_session = AsyncMock()
    mock_commiter = AsyncMock()
    mock_repo = AsyncMock()

    mock_repo.get_by_endpoint.return_value = SimpleNamespace(user_id=1)
    res = await _unwrap(unsubscribe_push)(
        body={"endpoint": "https://fcm.googleapis.com/wp/audit-abc"},
        current_user=SimpleNamespace(id=1),
        session=mock_session,
        commiter=mock_commiter,
        push_subscription_repository=mock_repo,
    )
    assert res["success"] is True
    mock_repo.deactivate.assert_called_once_with(
        session=mock_session,
        endpoint="https://fcm.googleapis.com/wp/audit-abc",
    )
    mock_commiter.commit.assert_called_once()


@pytest.mark.asyncio
async def test_send_test_push_unauthorized():
    mock_session = AsyncMock()
    mock_commiter = AsyncMock()
    mock_repo = AsyncMock()
    mock_service = AsyncMock()

    with pytest.raises(HTTPException) as exc_info:
        await _unwrap(send_test_push)(
            body=SendPushNotificationRequest(title="Test", body="Body"),
            current_user=None,
            session=mock_session,
            commiter=mock_commiter,
            push_subscription_repository=mock_repo,
            web_push_service=mock_service,
        )
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("deliveries,expected_message", [
    ([], "Нет активных подписок для пользователя"),
    ([False, False], "Не удалось отправить тестовое уведомление"),
    ([True, False], "Отправлено: 1, ошибок: 1"),
    ([True, True], "Тестовое уведомление отправлено"),
])
async def test_test_push_counts_actual_recipient_results(deliveries, expected_message):
    repository = AsyncMock()
    subscriptions = [SimpleNamespace(id=index) for index in range(len(deliveries))]
    repository.get_active_by_user_id.return_value = subscriptions
    service = AsyncMock()
    service.send_to_subscription.side_effect = deliveries
    commiter = AsyncMock()
    session = AsyncMock()
    response = await _unwrap(send_test_push)(
        body=SendPushNotificationRequest(title="Test", body="Body"), current_user=SimpleNamespace(id=3),
        session=session, commiter=commiter, push_subscription_repository=repository, web_push_service=service,
    )
    repository.get_active_by_user_id.assert_awaited_once_with(session=session, user_id=3)
    assert response.sent_count == deliveries.count(True)
    assert response.failed_count == deliveries.count(False)
    assert response.success is any(deliveries)
    assert response.message == expected_message
    assert [call.kwargs["subscription"] for call in service.send_to_subscription.await_args_list] == subscriptions
    commiter.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("sent,failed", [(0, 0), (0, 2), (1, 1)])
async def test_broadcast_does_not_claim_success_when_no_notification_was_sent(sent, failed):
    service = AsyncMock()
    service.broadcast.return_value = (sent, failed)
    response = await _unwrap(broadcast_push)(
        body=SendPushNotificationRequest(title="Test", body="Body"), current_user=SimpleNamespace(id=1),
        session=AsyncMock(), commiter=AsyncMock(), push_subscription_repository=AsyncMock(), web_push_service=service,
    )
    assert response.success is (sent > 0)
    assert response.sent_count == sent
    assert response.failed_count == failed


@pytest.mark.asyncio
async def test_broadcast_push_success():
    mock_session = AsyncMock()
    mock_commiter = AsyncMock()
    mock_repo = AsyncMock()
    mock_service = AsyncMock()
    mock_service.broadcast.return_value = (5, 0)

    admin = SimpleNamespace(id=99, role=UserRole.ADMIN)
    response = await _unwrap(broadcast_push)(
        body=SendPushNotificationRequest(title="Акция", body="Скидка 20%"),
        current_user=admin,
        session=mock_session,
        commiter=mock_commiter,
        push_subscription_repository=mock_repo,
        web_push_service=mock_service,
    )

    assert response.success is True
    assert response.sent_count == 5
    assert response.failed_count == 0
    mock_commiter.commit.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('endpoint', [{'nested': 'object'}, ['array'], 123, True, ' ', 'x' * 2049])
async def test_unsubscribe_rejects_invalid_endpoint_before_repository_query(endpoint):
    repository = AsyncMock()
    with pytest.raises(HTTPException) as error:
        await _unwrap(unsubscribe_push)(body={'endpoint': endpoint}, current_user=SimpleNamespace(id=1), push_subscription_repository=repository)
    assert error.value.status_code == 400
    repository.get_by_endpoint.assert_not_awaited()
