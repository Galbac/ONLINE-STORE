import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from source.config.settings import settings
from source.db.models.address import Address
from source.db.models.user import User
from source.errors.auth import InactiveUserError, UserAddressesLimitExceededError
from source.repositories.address import AddressRepository
from source.repositories.order import OrderRepository
from source.repositories.user import UserRepository
from source.schemas.pydantic.profile import AddressCreateRequest, AddressUpdateRequest
from source.services.profile import ProfileService
from source.services.profile_cache import ProfileCacheService
from source.tests.unit.services.test_profile_service import FakeRedisService


@pytest_asyncio.fixture
async def address_database():
    url = os.environ.get("GROCERY_AUDIT_DATABASE_URL")
    if not url:
        pytest.skip("Requires an explicitly selected local grocery_audit database")
    parsed = make_url(url)
    assert parsed.host in {"localhost", "127.0.0.1"}
    assert parsed.database in {"grocery_audit", "grocery_audit_concurrency_20261128"}
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = None
    try:
        async with factory() as session:
            for _ in range(5):
                user_id = await session.scalar(
                    insert(User)
                    .values(
                        name="Address concurrency regression",
                        phone="+7996" + str(uuid4().int % 10**7).zfill(7),
                        password_hash="audit-unused-password",
                    )
                    .on_conflict_do_nothing(index_elements=[User.phone])
                    .returning(User.id)
                )
                if user_id is not None:
                    break
            assert user_id is not None, "Не удалось подобрать свободный тестовый номер"
            await session.commit()
        yield factory, user_id
    finally:
        if user_id is not None:
            async with factory() as session:
                await session.execute(delete(User).where(User.id == user_id))
                await session.commit()
        await engine.dispose()


class DelayedAddressRepository(AddressRepository):
    async def count_by_user_id(self, **kwargs):
        result = await super().count_by_user_id(**kwargs)
        await asyncio.sleep(0.05)
        return result

    async def unset_default_by_user_id(self, **kwargs):
        await super().unset_default_by_user_id(**kwargs)
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 20])
async def test_parallel_first_addresses_preserve_one_default_and_limit(address_database, monkeypatch, limit):
    factory, user_id = address_database
    monkeypatch.setattr(settings.profile_addresses, "user_addresses_limit", limit)

    async def create(index):
        async with factory() as session:
            try:
                result = await ProfileService().create_address(
                    session=session,
                    redis_service=FakeRedisService(),
                    profile_cache_service=ProfileCacheService(),
                    user_repository=UserRepository(),
                    address_repository=DelayedAddressRepository(),
                    user_id=user_id,
                    data=AddressCreateRequest(city="Москва", street="Контрольная", house=str(index)),
                )
                await session.commit()
                return result.id
            except UserAddressesLimitExceededError:
                await session.rollback()
                return None

    results = await asyncio.wait_for(asyncio.gather(create(1), create(2)), timeout=5)
    async with factory() as session:
        addresses = (await session.scalars(select(Address).where(Address.user_id == user_id))).all()
        assert len(addresses) == min(limit, 2)
        assert sum(address.is_default for address in addresses) == 1
    assert sum(result is not None for result in results) == min(limit, 2)


@pytest.mark.asyncio
async def test_parallel_default_changes_preserve_one_default(address_database):
    factory, user_id = address_database
    async with factory() as session:
        addresses = [Address(user_id=user_id, city="Москва", street="Контрольная", house=str(i), is_default=i == 0) for i in range(3)]
        session.add_all(addresses)
        await session.commit()
        targets = [address.id for address in addresses[1:]]

    async def change(address_id):
        async with factory() as session:
            await ProfileService().update_address(
                session=session,
                redis_service=FakeRedisService(),
                profile_cache_service=ProfileCacheService(),
                user_repository=UserRepository(),
                address_repository=DelayedAddressRepository(),
                user_id=user_id,
                address_id=address_id,
                data=AddressUpdateRequest(is_default=True),
            )
            await session.commit()

    await asyncio.wait_for(asyncio.gather(*(change(target) for target in targets)), timeout=5)
    async with factory() as session:
        stored = (await session.scalars(select(Address).where(Address.user_id == user_id))).all()
        assert sum(address.is_default for address in stored) == 1
        assert next(address.id for address in stored if address.is_default) in targets


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["is_active", "is_blocked", "is_deleted"])
@pytest.mark.parametrize("action", ["create", "update", "delete"])
async def test_address_mutations_recheck_account_state_after_lock(address_database, state, action):
    factory, user_id = address_database
    async with factory() as session:
        address = Address(user_id=user_id, city="Москва", street="Контрольная", house="1", is_default=True)
        session.add(address)
        await session.commit()
        address_id = address.id

    class ChangedUserRepository(UserRepository):
        async def get_by_id(self, **kwargs):
            user = await super().get_by_id(**kwargs)
            async with factory() as other_session:
                await other_session.execute(update(User).where(User.id == user_id).values(**{state: state != "is_active"}))
                await other_session.commit()
            return user

    async with factory() as session:
        arguments = dict(
            session=session,
            redis_service=FakeRedisService(),
            profile_cache_service=ProfileCacheService(),
            user_repository=ChangedUserRepository(),
            address_repository=AddressRepository(),
            user_id=user_id,
        )
        with pytest.raises(InactiveUserError):
            if action == "create":
                await ProfileService().create_address(
                    **arguments, data=AddressCreateRequest(city="Москва", street="Новая", house="2"),
                )
            elif action == "update":
                await ProfileService().update_address(
                    **arguments, address_id=address_id, data=AddressUpdateRequest(house="2"),
                )
            else:
                await ProfileService().delete_address(
                    **arguments, address_id=address_id, order_repository=OrderRepository(),
                )
        await session.rollback()
    async with factory() as session:
        addresses = (await session.scalars(select(Address).where(Address.user_id == user_id))).all()
        assert len(addresses) == 1
        assert addresses[0].house == "1"
        assert addresses[0].is_deleted is False
