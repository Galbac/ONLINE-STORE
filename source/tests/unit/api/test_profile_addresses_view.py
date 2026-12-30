from datetime import datetime, UTC
from fnmatch import fnmatchcase
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from source.api.api_v1.views.profile import (
    create_profile_address,
    delete_profile_address,
    get_profile_addresses,
    update_profile_address,
)
from source.db.models.choises.enum import UserRole
from source.db.models.user import User
from source.errors.auth import (
    AddressActiveOrderExistsError,
    AddressNotFoundError,
)
from source.schemas.pydantic.profile import (
    AddressCreateRequest,
    AddressListResponse,
    AddressResponse,
    AddressUpdateRequest,
)
from source.services.profile_cache import ProfileCacheService


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "update", "update_default", "delete"])
@pytest.mark.parametrize("commit_fails", [False, True])
async def test_address_changes_refresh_customer_and_admin_caches_after_commit(operation, commit_fails, active_user, fake_address):
    values = {
        "admin:users:detail:net-v3:1": "old customer addresses",
        "admin:users:detail:net-v3:2": "other customer addresses",
        "profile:addresses:2:include_deleted:false:limit:50:offset:0": "other addresses",
        "profile:summary:2": "other summary",
        "orders:detail:1:101": "old address in customer order",
        "orders:detail:2:102": "other customer order",
        "admin:orders:detail:101": "old address in admin order",
    }
    before = values.copy()
    committed = False

    async def commit():
        nonlocal committed
        if commit_fails:
            raise RuntimeError("database unavailable")
        values.update({
            "profile:addresses:1:include_deleted:false:limit:50:offset:0": "old addresses repopulated during commit",
            "profile:summary:1": "old default address repopulated during commit",
        })
        committed = True

    versions = []

    async def set_version(key, value, *, ttl_seconds):
        assert committed and ttl_seconds > 0
        assert key == "profile:address-change:1" and value
        versions.append(value)

    async def delete(key):
        assert committed
        values.pop(key, None)

    async def delete_by_pattern(pattern):
        assert committed
        for key in list(values):
            if fnmatchcase(key, pattern):
                values.pop(key)

    service = AsyncMock()
    service.create_address.return_value = fake_address
    service.update_address.return_value = fake_address
    kwargs = dict(
        current_user=active_user, session=AsyncMock(),
        commiter=SimpleNamespace(commit=commit),
        redis_service=SimpleNamespace(set=set_version, delete=delete, delete_by_pattern=delete_by_pattern),
        profile_service=service, profile_cache_service=ProfileCacheService(),
        user_repository=AsyncMock(), address_repository=AsyncMock(),
    )
    if operation == "create":
        fn = create_profile_address
        kwargs["body"] = AddressCreateRequest(city="Москва", street="Тверская", house="1")
    elif operation in {"update", "update_default"}:
        fn = update_profile_address
        kwargs.update(address_id=10, body=AddressUpdateRequest(house="2") if operation == "update" else AddressUpdateRequest(is_default=True))
    else:
        fn = delete_profile_address
        kwargs.update(address_id=10, order_repository=AsyncMock())

    if commit_fails:
        with pytest.raises(RuntimeError, match="database unavailable"):
            await unwrap(fn)(**kwargs)
        assert values == before
        assert not versions
    else:
        await unwrap(fn)(**kwargs)
        assert len(versions) == 1
        removed = {"admin:users:detail:net-v3:1"}
        if operation == "update":
            removed.update({"orders:detail:1:101", "admin:orders:detail:101"})
        assert values == {key: value for key, value in before.items() if key not in removed}


def unwrap(fn):
    return getattr(fn, "__dishka_orig_func__", fn)


@pytest.fixture
def active_user():
    return User(id=1, name="Иван", role=UserRole.CUSTOMER, is_active=True)


@pytest.fixture
def fake_address():
    now = datetime.now(UTC)
    return AddressResponse(
        id=10,
        title="Дом",
        city="Кизляр",
        street="Ленина",
        house="45",
        apartment="12",
        is_default=True,
        created_at=now,
        updated_at=now,
    )


# ---------------------------------------------------------
# GET /profile/addresses
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_get_profile_addresses_success(active_user, fake_address):
    service = AsyncMock()
    service.get_user_addresses.return_value = AddressListResponse(
        items=[fake_address],
        total=1,
        limit=50,
        offset=0,
    )

    response = await unwrap(get_profile_addresses)(
        current_user=active_user,
        include_deleted=False,
        limit=50,
        offset=0,
        session=AsyncMock(),
        redis_service=AsyncMock(),
        profile_service=service,
        profile_cache_service=AsyncMock(),
        user_repository=AsyncMock(),
        address_repository=AsyncMock(),
    )

    assert response.total == 1
    assert response.items[0].city == "Кизляр"


# ---------------------------------------------------------
# POST /profile/addresses
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_create_profile_address_success(active_user, fake_address):
    service = AsyncMock()
    service.create_address.return_value = fake_address
    commiter = AsyncMock()

    body = AddressCreateRequest(
        title="Дом",
        city="Кизляр",
        street="Ленина",
        house="45",
        apartment="12",
        is_default=True,
    )

    response = await unwrap(create_profile_address)(
        body=body,
        current_user=active_user,
        session=AsyncMock(),
        commiter=commiter,
        redis_service=AsyncMock(),
        profile_service=service,
        profile_cache_service=ProfileCacheService(),
        user_repository=AsyncMock(),
        address_repository=AsyncMock(),
    )

    assert response.id == 10
    commiter.commit.assert_awaited_once_with()


# ---------------------------------------------------------
# PATCH /profile/addresses/{id}
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_update_profile_address_success(active_user, fake_address):
    service = AsyncMock()
    updated = fake_address.model_copy(update={"house": "47"})
    service.update_address.return_value = updated
    commiter = AsyncMock()

    body = AddressUpdateRequest(house="47")
    response = await unwrap(update_profile_address)(
        address_id=10,
        body=body,
        current_user=active_user,
        session=AsyncMock(),
        commiter=commiter,
        redis_service=AsyncMock(),
        profile_service=service,
        profile_cache_service=ProfileCacheService(),
        user_repository=AsyncMock(),
        address_repository=AsyncMock(),
    )

    assert response.house == "47"
    commiter.commit.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_update_profile_address_not_found(active_user):
    service = AsyncMock()
    service.update_address.side_effect = AddressNotFoundError
    commiter = AsyncMock()

    body = AddressUpdateRequest(house="47")
    with pytest.raises(HTTPException) as exc:
        await unwrap(update_profile_address)(
            address_id=999,
            body=body,
            current_user=active_user,
            session=AsyncMock(),
            commiter=commiter,
            redis_service=AsyncMock(),
            profile_service=service,
            profile_cache_service=AsyncMock(),
            user_repository=AsyncMock(),
            address_repository=AsyncMock(),
        )
    assert exc.value.status_code == 404
    assert commiter.rollback.called


# ---------------------------------------------------------
# DELETE /profile/addresses/{id}
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_delete_profile_address_success(active_user):
    service = AsyncMock()
    commiter = AsyncMock()

    response = await unwrap(delete_profile_address)(
        address_id=10,
        current_user=active_user,
        session=AsyncMock(),
        commiter=commiter,
        redis_service=AsyncMock(),
        profile_service=service,
        profile_cache_service=ProfileCacheService(),
        user_repository=AsyncMock(),
        address_repository=AsyncMock(),
        order_repository=AsyncMock(),
    )

    assert response.message == "Адрес успешно удалён"
    commiter.commit.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_delete_profile_address_active_order_conflict(active_user):
    service = AsyncMock()
    service.delete_address.side_effect = AddressActiveOrderExistsError
    commiter = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await unwrap(delete_profile_address)(
            address_id=10,
            current_user=active_user,
            session=AsyncMock(),
            commiter=commiter,
            redis_service=AsyncMock(),
            profile_service=service,
            profile_cache_service=AsyncMock(),
            user_repository=AsyncMock(),
            address_repository=AsyncMock(),
            order_repository=AsyncMock(),
        )
    assert exc.value.status_code == 409
    assert commiter.rollback.called
