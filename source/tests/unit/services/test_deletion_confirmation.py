import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from source.config.settings import settings
from source.errors.auth import InvalidCurrentPasswordError
from source.schemas.pydantic.customer_access import AccessConfirm, DeleteConfirmationStart
from source.schemas.pydantic.user import UserMeDeleteRequest
from source.services.customer_access import CustomerAccessService
from source.services.sms import SmsService
from source.repositories.settings import SettingsRepository
from source.tests.unit.services.test_customer_access import PHONE, setup_access
from source.tests.unit.services.test_user_service import (
    FakeRedisService, FakeSession, build_user, execute_delete_current_user_account,
)

CHALLENGE = "c" * 43
TICKET = "t" * 43


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["call", "sms"])
async def test_administrator_selects_the_phone_confirmation_method(monkeypatch, method):
    service, user = setup_access(verified=True)
    monkeypatch.setattr(SettingsRepository, "get", AsyncMock(return_value=SimpleNamespace(phone_verification_method=method)))
    assert await service.deletion_method(user, "app") == method


@pytest.mark.asyncio
async def test_admin_method_change_rejects_old_unconfirmed_challenge():
    service, user = setup_access(verified=True)
    service.redis.get.return_value = json.dumps(deletion_meta(user))
    service.deletion_method = AsyncMock(return_value="sms")
    with pytest.raises(HTTPException) as error:
        await service.confirm_deletion(user, AccessConfirm(challenge_id=CHALLENGE))
    assert error.value.status_code == 403
    service.redis.consume_if_equal.assert_not_awaited()


def deletion_meta(user, **changes):
    return {"purpose": "delete", "profile_id": user.id, "method": "call", "login": PHONE, "channel": "app", "check_id": "provider-check", **changes}


@pytest.mark.asyncio
async def test_deletion_call_uses_profile_contact_and_dedicated_purpose(monkeypatch):
    service, user = setup_access(verified=True)
    service.deletion_method = AsyncMock(return_value="call")
    service.redis.incr.return_value = 1
    service.redis.set_if_not_exists.return_value = True
    call = AsyncMock(return_value=("provider-check", "+79990000002", "+78000000001"))
    monkeypatch.setattr(SmsService, "start_call", call)
    result = await service.start_deletion(user, "app", AsyncMock(), "127.0.0.1")
    assert result.verification_method == "call"
    service.redis.set_if_not_exists.assert_awaited_once_with(
        f"account_delete:cooldown:{user.id}", "1", ttl_seconds=result.resend_after_seconds,
    )
    assert result.backup_call_phone == "+78000000001"
    call.assert_awaited_once_with(PHONE)
    meta = json.loads(service.redis.set_many.await_args.args[0]["access:challenge:" + result.challenge_id])
    assert meta["purpose"] == "delete"
    assert meta["profile_id"] == user.id
    service.auth.issue_session.assert_not_called()
    with pytest.raises(ValidationError):
        DeleteConfirmationStart(method="sms", login="+79990000099")


@pytest.mark.asyncio
async def test_pending_call_never_issues_deletion_ticket(monkeypatch):
    service, user = setup_access(verified=True)
    service.deletion_method = AsyncMock(return_value="call")
    service.redis.get.return_value = json.dumps(deletion_meta(user))
    service.redis.set_if_not_exists.return_value = True
    monkeypatch.setattr(SmsService, "call_status", AsyncMock(return_value="400"))
    assert (await service.confirm_deletion(user, AccessConfirm(challenge_id=CHALLENGE))).step == "pending"
    service.redis.set.assert_not_awaited()
    service.redis.consume_if_equal.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirmed_call_issues_short_lived_deletion_ticket(monkeypatch):
    service, user = setup_access(verified=True)
    service.deletion_method = AsyncMock(return_value="call")
    service.redis.get.return_value = json.dumps(deletion_meta(user))
    service.redis.set_if_not_exists.return_value = True
    monkeypatch.setattr(SmsService, "call_status", AsyncMock(return_value="401"))
    result = await service.confirm_deletion(user, AccessConfirm(challenge_id=CHALLENGE))
    assert result.step == "verified"
    args = service.redis.set.await_args
    assert args.args[0] == "account_delete:proof:" + result.ticket
    assert json.loads(args.args[1]) == {"user_id": user.id, "method": "call", "login": PHONE}
    assert args.kwargs["ttl_seconds"] == 180
    service.auth.issue_session.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"profile_id": 999}, {"purpose": "access"}, {"login": "+79990000099"}])
async def test_challenge_cannot_be_reused_for_another_owner_purpose_or_contact(change):
    service, user = setup_access(verified=True)
    service.redis.get.return_value = json.dumps(deletion_meta(user, **change))
    with pytest.raises(HTTPException):
        await service.confirm_deletion(user, AccessConfirm(challenge_id=CHALLENGE))
    service.redis.verify_otp.assert_not_awaited()
    service.redis.consume_if_equal.assert_not_awaited()
    service.redis.set.assert_not_awaited()


@pytest.mark.asyncio
async def test_deletion_challenge_cannot_log_user_in():
    service, user = setup_access(verified=True)
    service.redis.get.return_value = json.dumps(deletion_meta(user, method="sms"))
    with pytest.raises(HTTPException):
        await service.confirm(AccessConfirm(challenge_id=CHALLENGE, code="123456"))
    service.auth.issue_session.assert_not_called()


class TicketRedis(FakeRedisService):
    async def consume_if_equal(self, key, expected):
        if self.values.get(key) != expected:
            return False
        await self.delete(key)
        return True


@pytest.mark.asyncio
async def test_valid_ticket_deletes_passwordless_customer_and_cannot_be_replayed(monkeypatch):
    monkeypatch.setattr(settings.user_delete, "require_password", True)
    user = build_user(password_hash=None)
    user.is_phone_verified = True
    redis = TicketRedis()
    await redis.set("account_delete:proof:" + TICKET, json.dumps({"user_id": user.id, "method": "call", "login": user.phone}))
    await execute_delete_current_user_account(
        session=FakeSession(execute_results=[user]), redis_service=redis,
        data=UserMeDeleteRequest(confirm=True, confirmation_ticket=TICKET),
    )
    assert user.is_deleted is True
    assert "account_delete:proof:" + TICKET not in redis.values
    with pytest.raises(HTTPException) as error:
        await CustomerAccessService.consume_deletion(redis, user, TICKET)
    assert error.value.status_code == 410


@pytest.mark.asyncio
@pytest.mark.parametrize("ticket_owner,contact", [(999, PHONE), (1, "+79990000099")])
async def test_wrong_ticket_cannot_delete_customer(ticket_owner, contact):
    user = build_user(password_hash=None)
    user.is_phone_verified = True
    redis = TicketRedis()
    await redis.set("account_delete:proof:" + TICKET, json.dumps({"user_id": ticket_owner, "method": "call", "login": contact}))
    with pytest.raises(HTTPException):
        await execute_delete_current_user_account(
            session=FakeSession(execute_results=[user]), redis_service=redis,
            data=UserMeDeleteRequest(confirm=True, confirmation_ticket=TICKET),
        )
    assert user.is_deleted is False


@pytest.mark.asyncio
async def test_no_password_and_no_ticket_does_not_bypass_confirmation(monkeypatch):
    monkeypatch.setattr(settings.user_delete, "require_password", True)
    user = build_user(password_hash=None)
    with pytest.raises(InvalidCurrentPasswordError):
        await execute_delete_current_user_account(
            session=FakeSession(execute_results=[user]), data=UserMeDeleteRequest(confirm=True),
        )
    assert user.is_deleted is False
