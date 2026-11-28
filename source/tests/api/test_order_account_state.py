import pytest
from sqlalchemy import update

from source.db.models.user import User
from source.errors.auth import InactiveUserError
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.unit.services import test_order_service


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["is_active", "is_blocked", "is_deleted"])
async def test_order_rechecks_account_changed_after_authentication(address_database, monkeypatch, state):
    factory, user_id = address_database
    async with factory() as session:
        user = await session.get(User, user_id)
        async with factory() as other:
            await other.execute(update(User).where(User.id == user_id).values(**{state: state != "is_active"}))
            await other.commit()

        monkeypatch.setattr(test_order_service, "product_session", lambda *args, **kwargs: session)
        with pytest.raises(InactiveUserError):
            await test_order_service.execute_create_order(user=user)
        await session.rollback()
