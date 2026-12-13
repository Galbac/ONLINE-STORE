from uuid import uuid4

import pytest
from sqlalchemy import select

from source.db.models.push_subscription import PushSubscription
from source.db.models.user import User
from source.repositories.push_subscription import PushSubscriptionRepository
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


def new_subscription(user_id):
    return PushSubscription(
        user_id=user_id,
        endpoint=f"https://fcm.googleapis.com/fcm/send/{uuid4().hex}",
        p256dh="fixture",
        auth="fixture",
    )


@pytest.mark.asyncio
async def test_account_delete_removes_device_subscriptions_only_after_confirmation(address_database, staff_api):
    factory, user_id = address_database
    api, _ = staff_api
    password = "Local8" + uuid4().hex
    auth = AuthService()
    async with factory() as session:
        owner = await session.get(User, user_id)
        owner.password_hash = auth.hash_password(password)
        active = new_subscription(user_id)
        inactive = new_subscription(user_id)
        inactive.is_active = False
        session.add_all([active, inactive])
        await session.commit()
        token = auth.create_access_token(user_id=user_id, role=owner.role)

    for confirm, expected in [(False, 400), (True, 200)]:
        status, _ = await call(
            api, "/api/users/me", "DELETE", {"confirm": confirm, "password": password}, token,
        )
        assert status == expected
        async with factory() as session:
            ids = await session.scalars(select(PushSubscription.id).where(PushSubscription.user_id == user_id))
            assert set(ids) == (set() if confirm else {active.id, inactive.id})


@pytest.mark.asyncio
async def test_push_recipients_exclude_ineligible_accounts(address_database):
    factory, user_id = address_database
    repository = PushSubscriptionRepository()
    async with factory() as session:
        owner = await session.get(User, user_id)
        device = new_subscription(user_id)
        orphan = new_subscription(None)
        session.add_all([device, orphan])
        await session.flush()
        for active, blocked, deleted, eligible in [
            (True, False, False, True),
            (False, False, False, False),
            (True, True, False, False),
            (True, False, True, False),
        ]:
            owner.is_active, owner.is_blocked, owner.is_deleted = active, blocked, deleted
            await session.flush()
            personal = await repository.get_active_by_user_id(session=session, user_id=user_id)
            broadcast = await repository.get_all_active(session=session)
            assert (device in personal) is eligible
            assert (device in broadcast) is eligible
            assert orphan not in broadcast
