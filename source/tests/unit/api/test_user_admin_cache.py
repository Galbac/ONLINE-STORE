from fnmatch import fnmatchcase
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from source.errors.auth import PhoneNumberRejectedError
from source.api.api_v1.views.users import delete_user_me, send_phone_otp, update_marketing_consent, update_user_me, verify_phone_otp
from source.db.models.choises.enum import UserRole
from source.errors.auth import PhoneOtpInvalidError
from source.services.profile_cache import ProfileCacheService
from source.schemas.pydantic.user import MarketingConsentUpdateRequest, PhoneVerifyOtpRequest, UserMeDeleteRequest, UserMeUpdateRequest


class MemoryRedis:
    def __init__(self, committed):
        self.committed = committed
        self.values = {
            "admin:users:list:net-v2:query": "old list",
            "admin:users:detail:net-v3:3": "old profile",
            "admin:users:detail:net-v3:4": "other profile",
            "admin:dashboard:summary": "old count",
            "profile:summary:4": "other private data",
            "auth:me:user:4": "other auth identity",
            "users:me:4": "other user identity",
            "admin:auth:me:4": "other admin identity",
        }

    async def delete_by_pattern(self, pattern):
        assert self.committed[0], "Do not invalidate before the database commit"
        self.values = {key: value for key, value in self.values.items() if not fnmatchcase(key, pattern)}

    async def delete(self, key):
        assert self.committed[0]
        self.values.pop(key, None)

    async def set(self, key, value, *, ttl_seconds=None):
        assert self.committed[0], "Do not invalidate before the database commit"
        self.values[key] = value


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["profile", "marketing", "delete", "phone"])
@pytest.mark.parametrize("commit_fails", [False, True])
@pytest.mark.parametrize("role", [UserRole.CUSTOMER, UserRole.MANAGER])
async def test_user_changes_refresh_admin_after_commit_and_preserve_other_accounts(operation, commit_fails, role):
    committed = [False]
    redis = MemoryRedis(committed)
    if role == UserRole.MANAGER:
        redis.values.update({"admin:staff:list:query": "old staff list", "admin:staff:detail:3": "old staff detail"})
    elif operation == "delete":
        redis.values.update(dict.fromkeys((
            "profile:summary:3", "profile:addresses:3:1", "profile:orders:3:1", "cart:3",
            "cart:3:store:1", "favorites:3:v2:test", "orders:detail:3:1", "orders:my:3:key",
            "admin:orders:list:key", "admin:orders:detail:1", "admin:users:3:orders:query",
            "orders:status:3:1", "notifications:3:key",
        ), "old data"))
    before = redis.values.copy()

    async def commit():
        if commit_fails:
            raise RuntimeError("database unavailable")
        redis.values.update({
            "auth:me:user:3": "old identity repopulated during commit",
            "users:me:3": "old profile repopulated during commit",
            "admin:auth:me:3": "old admin identity repopulated during commit",
        })
        committed[0] = True

    kwargs = dict(
        current_user=SimpleNamespace(id=3, role=role), session=AsyncMock(),
        commiter=SimpleNamespace(commit=commit), redis_service=redis, user_service=AsyncMock(),
        user_cache_service=AsyncMock(), auth_cache_service=AsyncMock(), profile_cache_service=AsyncMock(),
    )
    if operation == "profile":
        fn = update_user_me
        kwargs.update(body=UserMeUpdateRequest(name="Новое имя"), user_repository=AsyncMock())
    elif operation == "marketing":
        fn = update_marketing_consent
        kwargs.update(body=MarketingConsentUpdateRequest(marketing_consent=True),
                      request=SimpleNamespace(client=SimpleNamespace(host="127.0.0.1")))
    elif operation == "delete":
        fn = delete_user_me
        kwargs["profile_cache_service"] = ProfileCacheService()
        kwargs.update(body=UserMeDeleteRequest(password="password", confirm=True),
                      authorization="Bearer test", auth_service=AsyncMock(), user_repository=AsyncMock())
    else:
        fn = verify_phone_otp
        kwargs["session"].execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: None)
        kwargs.update(body=PhoneVerifyOtpRequest(otp_code="1234"))

    if commit_fails:
        with pytest.raises(RuntimeError, match="database unavailable"):
            await fn.__dishka_orig_func__(**kwargs)
        assert redis.values == before
    else:
        await fn.__dishka_orig_func__(**kwargs)
        expected = {
            "admin:users:detail:net-v3:4": "other profile",
            "profile:summary:4": "other private data",
            "auth:me:user:4": "other auth identity",
            "users:me:4": "other user identity",
            "admin:auth:me:4": "other admin identity",
        }
        if operation == "phone":
            expected.update({
                "admin:users:list:net-v2:query": "old list",
                "admin:users:detail:net-v3:3": "old profile",
            })
        if operation != "delete":
            expected["admin:dashboard:summary"] = "old count"
        else:
            version = redis.values.pop('admin:dashboard:version:summary')
            assert len(version) == 32
            int(version, 16)
            if role == UserRole.CUSTOMER:
                assert len(redis.values.pop("notifications:version:3")) == 32
        assert redis.values == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("method,disabled_code", [("call", "1234"), ("sms", "call")])
async def test_profile_enforces_current_admin_method(method, disabled_code):
    store = SimpleNamespace(phone_verification_method=method)
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: store)
    service = AsyncMock()
    kwargs = dict(session=session, current_user=SimpleNamespace(id=1), user_service=service, redis_service=AsyncMock())
    await send_phone_otp.__dishka_orig_func__(request=SimpleNamespace(client=None), **kwargs)
    assert service.send_phone_verification_otp.await_args.kwargs["method"] == method
    with pytest.raises(HTTPException) as exc:
        await verify_phone_otp.__dishka_orig_func__(body=PhoneVerifyOtpRequest(otp_code=disabled_code), **kwargs)
    assert exc.value.status_code == 409
    service.verify_phone_otp.assert_not_awaited()


@pytest.mark.asyncio
async def test_phone_waiting_is_not_a_successful_verification():
    session, service, commiter = AsyncMock(), AsyncMock(), AsyncMock()
    session.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(phone_verification_method="call"))
    service.verify_phone_otp.side_effect = PhoneOtpInvalidError
    response = await verify_phone_otp.__dishka_orig_func__(
        body=PhoneVerifyOtpRequest(otp_code="call", allow_pending=True),
        current_user=SimpleNamespace(id=1), session=session, user_service=service, commiter=commiter,
    )
    assert response.status_code == 202
    assert response.body == b'{"pending":true}'
    commiter.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_profile_rejected_phone_returns_bad_request():
    session, service = AsyncMock(), AsyncMock()
    session.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: None)
    service.send_phone_verification_otp.side_effect = PhoneNumberRejectedError("Проверьте номер")
    with pytest.raises(HTTPException) as exc:
        await send_phone_otp.__dishka_orig_func__(
            request=SimpleNamespace(client=None), session=session, current_user=SimpleNamespace(id=1),
            user_service=service, redis_service=AsyncMock(),
        )
    assert exc.value.status_code == 400
    assert exc.value.detail == "Проверьте номер"
