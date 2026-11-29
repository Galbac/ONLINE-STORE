from fnmatch import fnmatchcase
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.api.api_v1.views.users import delete_user_me, update_marketing_consent, update_user_me, verify_phone_otp
from source.db.models.choises.enum import UserRole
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
        kwargs.update(body=UserMeDeleteRequest(password="password", confirm=True),
                      authorization="Bearer test", auth_service=AsyncMock(), user_repository=AsyncMock())
    else:
        fn = verify_phone_otp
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
        assert redis.values == expected
