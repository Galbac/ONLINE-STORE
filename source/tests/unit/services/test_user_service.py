from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from jose import jwt
from pydantic import ValidationError

from source.api.dependencies import resolve_access_token
from source.config.settings import settings
from source.db.models.choises.enum import UserRole
from source.db.models.user import User
from source.errors.auth import (
    CurrentUserNotFoundError,
    EmptyUserProfileUpdateError,
    ActiveOrdersExistError,
    InvalidCurrentPasswordError,
    InactiveUserError,
    LastActiveAdminDeleteError,
    UserDeleteConfirmationRequiredError,
    UserEmailAlreadyExistsError,
    UserPhoneAlreadyExistsError,
)
from source.db.models.refresh_token import RefreshToken
from source.repositories.user import UserRepository
from source.schemas.pydantic.user import UserMeDeleteRequest, UserMeResponse, UserMeUpdateRequest
from source.services.auth_cache import AuthCacheService
from source.services.auth import AuthService
from source.services.profile_cache import ProfileCacheService
from source.schemas.pydantic.customer_access import ProfileEmailStart
from source.services.customer_access import CustomerAccessService
from source.services.user import UserService
from source.services.user_cache import UserCacheService


class FakeScalarResult:
    def __init__(self, value) -> None:
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class FakeSession:
    def __init__(self, execute_results: list | None = None, refresh_tokens: list[RefreshToken] | None = None) -> None:
        self.execute_results = execute_results or []
        self.refresh_tokens = refresh_tokens or []
        self.executed_count = 0
        self.added = []
        self.flush_called = False
        self.refresh_called = False
        self.deleted = []
        self.revoked_refresh_tokens_count = 0

    async def execute(self, statement):
        self.executed_count += 1
        if getattr(statement, "is_update", False) and statement.table.name == RefreshToken.__tablename__:
            now = datetime.now(UTC)
            for refresh_token in self.refresh_tokens:
                if refresh_token.revoked_at is None:
                    refresh_token.revoked_at = now
                    self.revoked_refresh_tokens_count += 1
            return FakeScalarResult(None)
        value = self.execute_results.pop(0) if self.execute_results else None
        return FakeScalarResult(value)

    def add(self, instance) -> None:
        self.added.append(instance)

    async def flush(self) -> None:
        self.flush_called = True

    async def refresh(self, instance, *, with_for_update=None) -> None:
        self.refresh_called = True

    async def delete(self, instance) -> None:
        self.deleted.append(instance)


class FakeRedisService:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.deleted: list[str] = []

    async def mget(self, *keys):
        return [self.values.get(key) for key in keys]

    async def get(self, key: str):
        return self.values.get(key)

    async def set(self, key: str, value: str, *, ttl_seconds: int | None = None) -> None:
        self.values[key] = value
        if ttl_seconds is not None:
            self.ttls[key] = ttl_seconds

    async def delete(self, key: str) -> None:
        self.deleted.append(key)
        self.values.pop(key, None)
        self.ttls.pop(key, None)

    async def exists(self, key: str) -> bool:
        return key in self.values


def build_user(
    *,
    user_id: int = 1,
    is_active: bool = True,
    is_deleted: bool = False,
    password_hash: str = "password_hash",
) -> User:
    user = User(
        name="Иван Иванов",
        phone="+79990000000",
        email="ivan@example.com",
        password_hash=password_hash,
        role=UserRole.CUSTOMER,
        is_active=is_active,
        is_deleted=is_deleted,
    )
    user.id = user_id
    user.created_date = datetime(2026, 5, 12, 10, 0, 0, tzinfo=UTC)
    user.updated_date = datetime(2026, 5, 12, 10, 0, 0, tzinfo=UTC)
    user.deleted_at = None
    return user


def build_refresh_token(*, revoked_at: datetime | None = None) -> RefreshToken:
    refresh_token = RefreshToken(
        user_id=1,
        token_hash="refresh_token_hash",
        expires_at=datetime.now(UTC) + timedelta(days=30),
        revoked_at=revoked_at,
    )
    refresh_token.id = 1
    return refresh_token


async def execute_get_current_user_profile(
    *,
    session: FakeSession,
    redis_service: FakeRedisService | None = None,
) -> UserMeResponse:
    return await UserService().get_current_user_profile(
        session=session,
        redis_service=redis_service or FakeRedisService(),
        user_cache_service=UserCacheService(),
        user_id=1,
    )


async def execute_update_current_user_profile(
    *,
    session: FakeSession,
    redis_service: FakeRedisService | None = None,
    data: UserMeUpdateRequest,
) -> UserMeResponse:
    return await UserService().update_current_user_profile(
        session=session,
        redis_service=redis_service or FakeRedisService(),
        user_cache_service=UserCacheService(),
        auth_cache_service=AuthCacheService(),
        profile_cache_service=ProfileCacheService(),
        user_repository=UserRepository(),
        user_id=1,
        data=data,
    )


async def execute_delete_current_user_account(
    *,
    session: FakeSession,
    redis_service: FakeRedisService | None = None,
    auth_service: AuthService | None = None,
    data: UserMeDeleteRequest | None = None,
    access_token: str | None = None,
) -> FakeRedisService:
    redis_service = redis_service or FakeRedisService()
    await UserService().delete_current_user_account(
        session=session,
        redis_service=redis_service,
        user_cache_service=UserCacheService(),
        auth_cache_service=AuthCacheService(),
        profile_cache_service=ProfileCacheService(),
        auth_service=auth_service or AuthService(),
        user_repository=UserRepository(),
        user_id=1,
        data=data or UserMeDeleteRequest(password="StrongPassword123", confirm=True),
        access_token=access_token,
    )
    return redis_service


@pytest.mark.asyncio
async def test_get_user_me_from_postgresql_success() -> None:
    session = FakeSession(execute_results=[build_user()])

    response = await execute_get_current_user_profile(session=session)

    assert response.id == 1
    assert response.name == "Иван Иванов"
    assert response.role == UserRole.CUSTOMER
    assert response.is_active is True
    assert response.is_verified is False
    assert response.created_at == datetime(2026, 5, 12, 10, 0, 0, tzinfo=UTC)
    assert response.updated_at == datetime(2026, 5, 12, 10, 0, 0, tzinfo=UTC)
    assert session.executed_count == 1


@pytest.mark.asyncio
async def test_get_user_me_from_redis_cache_success() -> None:
    session = FakeSession()
    redis_service = FakeRedisService()
    cached_response = UserMeResponse(
        id=1,
        name="Иван Иванов",
        phone="+79990000000",
        email="ivan@example.com",
        role=UserRole.CUSTOMER,
        is_active=True,
        is_verified=False,
        created_at=datetime(2026, 5, 12, 10, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 5, 12, 10, 0, 0, tzinfo=UTC),
    )
    redis_service.values["users:me:1"] = cached_response.model_dump_json()

    response = await execute_get_current_user_profile(
        session=session,
        redis_service=redis_service,
    )

    assert response.id == 1
    assert response.email == "ivan@example.com"
    assert session.executed_count == 0


@pytest.mark.asyncio
async def test_get_user_me_user_not_found() -> None:
    with pytest.raises(CurrentUserNotFoundError):
        await execute_get_current_user_profile(session=FakeSession(execute_results=[None]))


@pytest.mark.asyncio
async def test_get_user_me_inactive_user() -> None:
    with pytest.raises(InactiveUserError):
        await execute_get_current_user_profile(session=FakeSession(execute_results=[build_user(is_active=False)]))


@pytest.mark.asyncio
async def test_get_user_me_response_does_not_include_password_hash() -> None:
    response = await execute_get_current_user_profile(session=FakeSession(execute_results=[build_user()]))

    response_data = response.model_dump()
    assert "password_hash" not in response_data
    assert "refresh_token" not in response_data


@pytest.mark.asyncio
async def test_get_user_me_response_is_cached_in_redis() -> None:
    redis_service = FakeRedisService()

    await execute_get_current_user_profile(
        session=FakeSession(execute_results=[build_user()]),
        redis_service=redis_service,
    )

    assert "users:me:1" in redis_service.values
    assert redis_service.ttls["users:me:1"] == settings.user_me.cache_ttl_seconds


@pytest.mark.asyncio
async def test_get_user_me_cache_can_be_invalidated() -> None:
    redis_service = FakeRedisService()
    redis_service.values["users:me:1"] = "{}"

    await UserCacheService().delete_user_me_cache(
        redis_service=redis_service,
        user_id=1,
    )

    assert "users:me:1" in redis_service.deleted
    assert "users:me:1" not in redis_service.values


@pytest.mark.asyncio
async def test_get_user_me_with_blacklisted_access_token(monkeypatch) -> None:
    monkeypatch.setattr(settings.change_password, "jwt_access_blacklist_enabled", True)
    access_token = AuthService().create_access_token(user_id=1, role=UserRole.CUSTOMER)
    payload = await resolve_access_token(
        authorization=f"Bearer {access_token}",
        redis_service=FakeRedisService(),
    )
    redis_service = FakeRedisService()
    redis_service.values[f"auth:blacklist:access:{payload['jti']}"] = "revoked"

    with pytest.raises(Exception) as exc_info:
        await resolve_access_token(
            authorization=f"Bearer {access_token}",
            redis_service=redis_service,
        )

    assert getattr(exc_info.value, "status_code") == 401


@pytest.mark.asyncio
async def test_update_user_me_name_success() -> None:
    user = build_user()
    session = FakeSession(execute_results=[user])

    response = await execute_update_current_user_profile(
        session=session,
        data=UserMeUpdateRequest(name="Иван Петров"),
    )

    assert response.name == "Иван Петров"
    assert user.name == "Иван Петров"
    assert session.flush_called is True
    assert session.refresh_called is True


@pytest.mark.asyncio
async def test_update_user_me_surname_and_city() -> None:
    user = build_user()
    response = await execute_update_current_user_profile(
        session=FakeSession(execute_results=[user]),
        data=UserMeUpdateRequest(surname="  Петров  ", city="  Ростов-на-Дону "),
    )

    assert response.surname == user.surname == "Петров"
    assert response.city == user.city == "Ростов-на-Дону"
    assert user.email == "ivan@example.com"

    response = await execute_update_current_user_profile(
        session=FakeSession(execute_results=[user]),
        data=UserMeUpdateRequest(city=None),
    )
    assert response.surname == "Петров"
    assert response.city is None


@pytest.mark.parametrize("field", ["surname", "city"])
@pytest.mark.parametrize("value", ["   ", "а" * 101])
def test_update_user_me_rejects_invalid_profile_text(field: str, value: str) -> None:
    with pytest.raises(ValidationError, match=field):
        UserMeUpdateRequest.model_validate({field: value})


@pytest.mark.asyncio
async def test_update_user_me_phone_success() -> None:
    user = build_user()
    session = FakeSession(execute_results=[user, None])

    response = await execute_update_current_user_profile(
        session=session,
        data=UserMeUpdateRequest(phone="+79991112233"),
    )

    assert response.phone == "+79991112233"
    assert user.phone == "+79991112233"
    assert session.executed_count == 2


@pytest.mark.parametrize("code", ["12345", "1234567", "12345a", None])
def test_profile_email_requires_six_digits(code) -> None:
    with pytest.raises(ValidationError):
        UserMeUpdateRequest(email="new@example.com", email_confirmation={"challenge_id": "x" * 43, "code": code})


@pytest.mark.asyncio
async def test_profile_email_duplicate_does_not_send_code() -> None:
    mail = AsyncMock()
    service = CustomerAccessService(FakeSession([build_user(user_id=2)]), AsyncMock(), AsyncMock())
    with pytest.raises(HTTPException) as error:
        await service.start_profile_email(
            build_user(), ProfileEmailStart(email="other@example.com"), mail, "127.0.0.1",
        )
    assert error.value.status_code == 409
    mail.send_register_otp_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_email_change_requires_proof_before_saving_profile() -> None:
    user = build_user()
    user.is_email_verified = True
    with pytest.raises(HTTPException) as error:
        await execute_update_current_user_profile(
            session=FakeSession([user, None]), data=UserMeUpdateRequest(name="Новое имя", email="other@example.com"),
        )
    assert error.value.status_code == 409
    assert user.email == "ivan@example.com" and user.is_email_verified
    assert user.name == "Иван Иванов"


@pytest.mark.asyncio
@pytest.mark.parametrize("previous", [None, "old@example.com", "ivan.petrov@example.com"])
async def test_profile_email_confirmation(previous) -> None:
    user = build_user()
    user.email = previous
    user.is_email_verified = previous == "old@example.com"
    redis = FakeRedisService()
    redis.incr = AsyncMock(return_value=1)
    redis.expire = AsyncMock()
    redis.set_if_not_exists = AsyncMock(return_value=True)
    redis.set_many = AsyncMock(side_effect=lambda values, **kwargs: redis.values.update(values))
    redis.verify_otp = AsyncMock(side_effect=[-1, 1])
    mail = AsyncMock()
    service = CustomerAccessService(FakeSession([None]), redis, AsyncMock())
    service.policy = AsyncMock()
    challenge = await service.start_profile_email(
        user, ProfileEmailStart(email="IVAN.PETROV@example.com"), mail, "127.0.0.1",
    )
    assert user.email == previous
    assert mail.send_register_otp_email.await_args.kwargs["email"] == "ivan.petrov@example.com"
    assert "access:challenge:" + challenge.challenge_id not in redis.values

    async def save(target="ivan.petrov@example.com", owner=user, code="000000"):
        return await execute_update_current_user_profile(
            session=FakeSession([owner, None]), redis_service=redis,
            data=UserMeUpdateRequest(
                name="Иван Петров", email=target,
                email_confirmation={"challenge_id": challenge.challenge_id, "code": code},
            ),
        )

    with pytest.raises(HTTPException):
        await save("other@example.com")
    with pytest.raises(HTTPException):
        await save(owner=build_user(user_id=2))
    redis.verify_otp.assert_not_awaited()
    with pytest.raises(HTTPException) as error:
        await save()
    assert error.value.status_code == 400 and user.email == previous
    code = mail.send_register_otp_email.await_args.kwargs["code"]
    response = await save(code=code)
    assert response.email == "ivan.petrov@example.com" and response.is_email_verified
    assert response.name == "Иван Петров"
    assert redis.verify_otp.await_args.kwargs["code"] == code
    with pytest.raises(HTTPException) as error:
        await save(code=code)
    assert error.value.status_code == 410


@pytest.mark.asyncio
async def test_update_user_me_multiple_fields_success() -> None:
    user = build_user()
    session = FakeSession(execute_results=[user, None])

    response = await execute_update_current_user_profile(
        session=session,
        data=UserMeUpdateRequest(
            name="Иван Петров",
            phone="+79991112233",
            email="ivan@example.com",
        ),
    )

    assert response.name == "Иван Петров"
    assert response.phone == "+79991112233"
    assert response.email == "ivan@example.com"
    assert session.executed_count == 2


@pytest.mark.asyncio
async def test_update_user_me_marketing_consent_toggle() -> None:
    user = build_user()
    session = FakeSession(execute_results=[user])

    response = await execute_update_current_user_profile(
        session=session,
        data=UserMeUpdateRequest(marketing_consent=True),
    )

    assert response.marketing_consent is True
    assert user.marketing_consent is True
    assert user.marketing_consent_at is not None

    # Отключение согласия
    session_disable = FakeSession(execute_results=[user])
    response_disable = await execute_update_current_user_profile(
        session=session_disable,
        data=UserMeUpdateRequest(marketing_consent=False),
    )
    assert response_disable.marketing_consent is False
    assert user.marketing_consent is False
    assert user.marketing_consent_at is None


@pytest.mark.asyncio
async def test_update_user_me_without_fields() -> None:
    with pytest.raises(EmptyUserProfileUpdateError):
        await execute_update_current_user_profile(
            session=FakeSession(execute_results=[build_user()]),
            data=UserMeUpdateRequest(),
        )


def test_update_user_me_with_invalid_phone() -> None:
    with pytest.raises(ValidationError):
        UserMeUpdateRequest(phone="not-phone")


def test_update_user_me_with_invalid_email() -> None:
    with pytest.raises(ValidationError):
        UserMeUpdateRequest(email="not-email")


@pytest.mark.asyncio
async def test_update_user_me_with_existing_phone() -> None:
    with pytest.raises(UserPhoneAlreadyExistsError):
        await execute_update_current_user_profile(
            session=FakeSession(execute_results=[build_user(), build_user(user_id=2)]),
            data=UserMeUpdateRequest(phone="+79991112233"),
        )


@pytest.mark.asyncio
async def test_update_user_me_with_existing_email() -> None:
    with pytest.raises(UserEmailAlreadyExistsError):
        await execute_update_current_user_profile(
            session=FakeSession(execute_results=[build_user(), build_user(user_id=2)]),
            data=UserMeUpdateRequest(email="ivan.petrov@example.com"),
        )


@pytest.mark.asyncio
async def test_update_user_me_without_access_token() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await resolve_access_token(authorization=None, redis_service=FakeRedisService())

    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_update_user_me_with_invalid_access_token() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await resolve_access_token(authorization="Bearer invalid-token", redis_service=FakeRedisService())

    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_update_user_me_inactive_user() -> None:
    with pytest.raises(InactiveUserError):
        await execute_update_current_user_profile(
            session=FakeSession(execute_results=[build_user(is_active=False)]),
            data=UserMeUpdateRequest(name="Иван Петров"),
        )


@pytest.mark.asyncio
async def test_update_user_me_cannot_change_role() -> None:
    user = build_user()
    session = FakeSession(execute_results=[user])

    response = await execute_update_current_user_profile(
        session=session,
        data=UserMeUpdateRequest.model_validate({"name": "Иван Петров", "role": "admin"}),
    )

    assert response.role == UserRole.CUSTOMER
    assert user.role == UserRole.CUSTOMER


@pytest.mark.asyncio
async def test_update_user_me_response_does_not_include_password_hash() -> None:
    response = await execute_update_current_user_profile(
        session=FakeSession(execute_results=[build_user()]),
        data=UserMeUpdateRequest(name="Иван Петров"),
    )

    response_data = response.model_dump()
    assert "password_hash" not in response_data
    assert "refresh_token" not in response_data


@pytest.mark.asyncio
async def test_update_user_me_invalidates_redis_cache() -> None:
    redis_service = FakeRedisService()
    redis_service.values["users:me:1"] = "{}"
    redis_service.values["auth:me:user:1"] = "{}"
    redis_service.values["profile:summary:1"] = "{}"

    await execute_update_current_user_profile(
        session=FakeSession(execute_results=[build_user()]),
        redis_service=redis_service,
        data=UserMeUpdateRequest(name="Иван Петров"),
    )

    assert "users:me:1" in redis_service.deleted
    assert "auth:me:user:1" in redis_service.deleted
    assert "profile:summary:1" in redis_service.deleted
    assert "users:me:1" not in redis_service.values
    assert "auth:me:user:1" not in redis_service.values
    assert "profile:summary:1" not in redis_service.values


@pytest.mark.asyncio
async def test_delete_user_me_success_soft_delete() -> None:
    auth_service = AuthService()
    user = build_user(password_hash=auth_service.hash_password("StrongPassword123"))
    session = FakeSession(execute_results=[user])

    await execute_delete_current_user_account(session=session, auth_service=auth_service)

    assert user.is_active is False
    assert user.is_deleted is True
    assert user.deleted_at is not None
    assert user.phone == "+deleted_1"
    assert user.email is None
    assert user.password_hash is None
    assert user.marketing_consent is False
    assert session.flush_called is True
    assert session.added[0] is user


@pytest.mark.asyncio
async def test_delete_user_me_without_access_token() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await resolve_access_token(authorization=None, redis_service=FakeRedisService())

    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_delete_user_me_with_invalid_access_token() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await resolve_access_token(authorization="Bearer invalid-token", redis_service=FakeRedisService())

    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_delete_user_me_with_refresh_token_instead_of_access_token() -> None:
    refresh_token = AuthService().create_refresh_token(user_id=1, role=UserRole.CUSTOMER)

    with pytest.raises(HTTPException) as exc_info:
        await resolve_access_token(authorization=f"Bearer {refresh_token}", redis_service=FakeRedisService())

    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_delete_user_me_without_confirm() -> None:
    auth_service = AuthService()
    user = build_user(password_hash=auth_service.hash_password("StrongPassword123"))

    with pytest.raises(UserDeleteConfirmationRequiredError):
        await execute_delete_current_user_account(
            session=FakeSession(execute_results=[user]),
            auth_service=auth_service,
            data=UserMeDeleteRequest(password="StrongPassword123", confirm=False),
        )


@pytest.mark.asyncio
async def test_delete_user_me_with_wrong_password() -> None:
    auth_service = AuthService()
    user = build_user(password_hash=auth_service.hash_password("StrongPassword123"))

    with pytest.raises(InvalidCurrentPasswordError):
        await execute_delete_current_user_account(
            session=FakeSession(execute_results=[user]),
            auth_service=auth_service,
            data=UserMeDeleteRequest(password="WrongPassword123", confirm=True),
        )


@pytest.mark.asyncio
async def test_delete_user_me_already_deleted_user() -> None:
    auth_service = AuthService()
    user = build_user(
        is_active=False,
        is_deleted=True,
        password_hash=auth_service.hash_password("StrongPassword123"),
    )

    with pytest.raises(InactiveUserError):
        await execute_delete_current_user_account(
            session=FakeSession(execute_results=[user]),
            auth_service=auth_service,
        )


@pytest.mark.asyncio
async def test_delete_user_me_with_active_orders(monkeypatch) -> None:
    async def has_active_orders(*args, **kwargs) -> bool:
        return True

    auth_service = AuthService()
    user = build_user(password_hash=auth_service.hash_password("StrongPassword123"))
    monkeypatch.setattr(UserService, "_has_active_orders", has_active_orders)

    with pytest.raises(ActiveOrdersExistError):
        await execute_delete_current_user_account(
            session=FakeSession(execute_results=[user]),
            auth_service=auth_service,
        )


@pytest.mark.asyncio
async def test_delete_user_me_does_not_physically_delete_user() -> None:
    auth_service = AuthService()
    user = build_user(password_hash=auth_service.hash_password("StrongPassword123"))
    session = FakeSession(execute_results=[user])

    await execute_delete_current_user_account(session=session, auth_service=auth_service)

    assert session.deleted == []


@pytest.mark.asyncio
async def test_delete_user_me_revokes_refresh_tokens() -> None:
    auth_service = AuthService()
    user = build_user(password_hash=auth_service.hash_password("StrongPassword123"))
    active_refresh_token = build_refresh_token()
    revoked_refresh_token = build_refresh_token(revoked_at=datetime.now(UTC))
    session = FakeSession(
        execute_results=[user],
        refresh_tokens=[active_refresh_token, revoked_refresh_token],
    )

    await execute_delete_current_user_account(session=session, auth_service=auth_service)

    assert session.revoked_refresh_tokens_count == 1
    assert active_refresh_token.revoked_at is not None


@pytest.mark.asyncio
async def test_delete_user_me_invalidates_redis_cache() -> None:
    auth_service = AuthService()
    redis_service = FakeRedisService()
    redis_service.values["users:me:1"] = "{}"
    redis_service.values["auth:me:user:1"] = "{}"
    redis_service.values["profile:summary:1"] = "{}"

    await execute_delete_current_user_account(
        session=FakeSession(execute_results=[build_user(password_hash=auth_service.hash_password("StrongPassword123"))]),
        redis_service=redis_service,
        auth_service=auth_service,
    )

    assert "users:me:1" in redis_service.deleted
    assert "auth:me:user:1" in redis_service.deleted
    assert "profile:summary:1" in redis_service.deleted
    assert "users:me:1" not in redis_service.values
    assert "auth:me:user:1" not in redis_service.values
    assert "profile:summary:1" not in redis_service.values


@pytest.mark.asyncio
async def test_delete_user_me_deletes_reset_password_tokens() -> None:
    auth_service = AuthService()
    redis_service = FakeRedisService()
    redis_service.values["password_reset:user:1"] = "old-token-hash"
    redis_service.values["password_reset:token:old-token-hash"] = "{}"

    await execute_delete_current_user_account(
        session=FakeSession(execute_results=[build_user(password_hash=auth_service.hash_password("StrongPassword123"))]),
        redis_service=redis_service,
        auth_service=auth_service,
    )

    assert "password_reset:user:1" in redis_service.deleted
    assert "password_reset:token:old-token-hash" in redis_service.deleted
    assert "password_reset:user:1" not in redis_service.values
    assert "password_reset:token:old-token-hash" not in redis_service.values


@pytest.mark.asyncio
async def test_delete_user_me_blacklists_current_access_token_when_enabled(monkeypatch) -> None:
    monkeypatch.setattr(settings.change_password, "jwt_access_blacklist_enabled", True)
    auth_service = AuthService()
    access_token = auth_service.create_access_token(user_id=1, role=UserRole.CUSTOMER)
    payload = jwt.decode(
        token=access_token,
        key=settings.auth.jwt_secret_key,
        algorithms=[settings.auth.jwt_algorithm],
    )
    redis_service = FakeRedisService()

    await execute_delete_current_user_account(
        session=FakeSession(execute_results=[build_user(password_hash=auth_service.hash_password("StrongPassword123"))]),
        redis_service=redis_service,
        auth_service=auth_service,
        access_token=access_token,
    )

    blacklist_key = f"auth:blacklist:access:{payload['jti']}"
    assert redis_service.values[blacklist_key] == "revoked"
    assert redis_service.ttls[blacklist_key] > 0


@pytest.mark.asyncio
@pytest.mark.parametrize('active_admins', [1, 2])
async def test_self_deletion_respects_last_active_admin_guard(monkeypatch, active_admins):
    auth_service = AuthService()
    user = build_user(password_hash=auth_service.hash_password('StrongPassword123'))
    user.role = UserRole.ADMIN
    session = FakeSession(execute_results=[user])
    checked = []

    async def count_active_admins(self, *, session):
        checked.append(session)
        return active_admins

    monkeypatch.setattr(UserRepository, 'count_active_admins', count_active_admins)
    if active_admins == 1:
        with pytest.raises(LastActiveAdminDeleteError):
            await execute_delete_current_user_account(session=session, auth_service=auth_service)
        assert user.is_active is True
        assert user.is_deleted is False
        assert session.flush_called is False
    else:
        await execute_delete_current_user_account(session=session, auth_service=auth_service)
        assert user.is_deleted is True
    assert checked == [session]
