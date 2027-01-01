import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from source.db.models.choises.enum import UserRole
from source.schemas.pydantic.auth import UserLoginRequest
from source.schemas.pydantic.customer_access import AccessComplete, AccessConfirm, AccessStart
from source.schemas.pydantic.settings import AdminSettingsUpdateRequest, ChannelAuthSettings
from source.services.auth import AuthService
from source.services.customer_access import CustomerAccessService
from source.services.sms import SmsService
from source.tests.unit.services.test_admin_settings_service import update_settings

PHONE = "+79990000001"
APP = dict(registration=["call"], login=["sms", "call"], recovery=["sms"], required_fields=["name", "surname"])
WEB = dict(registration=["email"], login=["phone_password", "email"], recovery=["email"], required_fields=["name"])
CONFIRM = AccessConfirm(challenge_id="c" * 43, code="123456")


@pytest.mark.asyncio
async def test_independent_channels_and_legacy_website_settings():
    data = AdminSettingsUpdateRequest(customer_auth={"website": WEB, "app": APP})
    result = await update_settings(data=data)
    assert result.response.customer_auth.app.login == ["sms", "call"]
    assert result.response.customer_auth.website.login == ["phone_password", "email"]
    assert result.settings_repository.updated[0]["registration_verification_methods"] == ["email"]
    assert result.settings_repository.updated[0]["customer_auth"] == {
        "website": WEB, "app": {**APP, "registration": ["call", "sms"]},
    }


@pytest.mark.parametrize("methods", [[], ["sms", "sms"], ["phone_password"]])
def test_unusable_login_configuration_rejected(methods):
    with pytest.raises(ValidationError):
        ChannelAuthSettings.model_validate({**APP, "login": methods})


def test_legacy_client_defaults_to_website_and_phone_is_canonical():
    assert UserLoginRequest(login=PHONE, password="123").channel == "website"
    assert AccessStart(channel="app", method="sms", login="8 (999) 000-00-01", purpose="access").login == PHONE


def setup_access(*, verified=False, purpose="access", role=UserRole.CUSTOMER):
    user = SimpleNamespace(
        id=11, role=role, phone=PHONE, is_phone_verified=verified, is_active=True,
        is_deleted=False, is_blocked=False, password_hash="existing",
    )
    auth = AsyncMock(spec=AuthService)
    auth._get_user_by_login.return_value = user
    redis = AsyncMock()
    redis.get.return_value = json.dumps({
        "method": "sms", "channel": "app", "login": PHONE, "purpose": purpose, "profile_id": None,
    })
    redis.consume_if_equal.return_value = True
    redis.verify_otp.return_value = 1
    service = CustomerAccessService(AsyncMock(spec=AsyncSession), redis, auth)
    service.policy = AsyncMock(return_value=ChannelAuthSettings.model_validate(APP))
    return service, user


@pytest.mark.asyncio
async def test_resend_delay_matches_the_cooldown_for_email():
    service, _ = setup_access()
    service.policy.return_value = ChannelAuthSettings.model_validate(WEB)
    service.redis.incr.return_value = 1
    service.redis.set_if_not_exists.return_value = True
    data = AccessStart(channel="website", method="email", purpose="access", login="buyer@example.com")
    response = await service.start(data, AsyncMock(), "127.0.0.1")
    assert 0 < response.resend_after_seconds < response.expires_in
    service.redis.set_if_not_exists.assert_awaited_once_with(
        "access:cooldown:buyer@example.com", "1", ttl_seconds=response.resend_after_seconds,
    )
    service.redis.set_if_not_exists.return_value = False
    with pytest.raises(HTTPException) as exc:
        await service.start(data, AsyncMock(), "127.0.0.1")
    assert exc.value.status_code == 429


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["sms", "call"])
async def test_app_phone_sign_in_from_challenge_to_session(monkeypatch, method):
    service, user = setup_access(verified=True)
    service.redis.incr.return_value = 1
    service.redis.set_if_not_exists.return_value = True
    sms = AsyncMock()
    call = AsyncMock(return_value=("check", "+79990000002", "+78000000001"))
    status = AsyncMock(side_effect=["400", "401"])
    monkeypatch.setattr(SmsService, "send_code", sms)
    monkeypatch.setattr(SmsService, "start_call", call)
    monkeypatch.setattr(SmsService, "call_status", status)

    data = AccessStart(channel="app", method=method, purpose="access", login=PHONE)
    challenge = await service.start(data, AsyncMock(), "127.0.0.1")
    key = "access:challenge:" + challenge.challenge_id
    values = service.redis.set_many.await_args.args[0]
    service.redis.get.return_value = values[key]
    if method == "sms":
        assert challenge.call_phone is None
        call.assert_not_awaited()
        code = values[key + ":code"]
        sms.assert_awaited_once_with(phone=PHONE, code=code)
        proof = AccessConfirm(challenge_id=challenge.challenge_id, code=code)
    else:
        sms.assert_not_awaited()
        call.assert_awaited_once_with(PHONE)
        assert challenge.call_phone == "+79990000002"
        assert challenge.backup_call_phone == "+78000000001"
        proof = AccessConfirm(challenge_id=challenge.challenge_id)
        assert (await service.confirm(proof)).step == "pending"
        service.auth.issue_session.assert_not_awaited()
        service.redis.consume_if_equal.assert_not_awaited()
    await service.confirm(proof)
    service.redis.consume_if_equal.assert_awaited_once_with(key, values[key])
    service.auth.issue_session.assert_awaited_once_with(session=service.session, user=user)


@pytest.mark.asyncio
async def test_verified_customer_uses_same_profile_without_registration():
    service, user = setup_access(verified=True)
    await service.confirm(CONFIRM)
    service.auth.issue_session.assert_awaited_once_with(session=service.session, user=user)
    service.redis.set.assert_not_called()


@pytest.mark.asyncio
async def test_legacy_phone_requires_existing_password_and_does_not_replace_it():
    service, user = setup_access()
    result = await service.confirm(CONFIRM)
    assert result.step == "bind"
    service.auth.issue_session.assert_not_called()
    service.redis.get.return_value = service.redis.set.await_args.args[1]
    service.auth.verify_password.return_value = False
    with pytest.raises(HTTPException) as exc:
        await service.complete(AccessComplete(ticket=result.ticket, password="NewPass123"), "127.0.0.1")
    assert exc.value.status_code == 403
    assert user.password_hash == "existing" and not user.is_phone_verified
    service.auth.issue_session.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["unverified", "staff", "blocked", "replay", "invalid_code", "disabled"])
async def test_no_session_or_ticket_on_rejected_challenge(reason):
    service, user = setup_access(verified=reason != "unverified", purpose="recovery" if reason == "unverified" else "access")
    if reason == "staff":
        user.role = UserRole.ADMIN
    if reason == "blocked":
        user.is_blocked = True
    if reason == "replay":
        service.redis.consume_if_equal.return_value = False
    if reason == "invalid_code":
        service.redis.verify_otp.return_value = -1
    if reason == "disabled":
        service.policy.return_value = ChannelAuthSettings.model_validate(WEB)
    with pytest.raises(HTTPException):
        await service.confirm(CONFIRM)
    service.auth.issue_session.assert_not_called()
    service.redis.set.assert_not_called()


@pytest.mark.asyncio
async def test_contact_and_purpose_bound_to_ticket_and_consent_required():
    service, _ = setup_access()
    service.auth._get_user_by_login.return_value = None
    service.redis.get.return_value = json.dumps({
        "method": "call", "channel": "app", "login": PHONE, "step": "register", "user_id": None,
    })
    fields = dict(ticket="t" * 43, phone="+79990000002", name="Иван", surname="Иванов")
    with pytest.raises(HTTPException):
        await service.complete(AccessComplete(**fields), "127.0.0.1")
    service.redis.consume_if_equal.assert_not_called()
    new_user = await service._new_user(
        AccessComplete(**fields, agreed_to_privacy=True),
        json.loads(service.redis.get.return_value), service.policy.return_value, "127.0.0.1",
    )
    assert new_user.phone == PHONE and new_user.is_phone_verified
    assert new_user.password_hash is None and not new_user.marketing_consent


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["sms", "call"])
@pytest.mark.parametrize("channel", ["app", "website"])
async def test_phone_login_registers_new_customer_with_same_proof(monkeypatch, method, channel):
    service, _ = setup_access()
    service.auth._get_user_by_login.return_value = None
    service.policy.return_value = ChannelAuthSettings.model_validate({
        **APP, "registration": ["email"], "login": [method, "email"],
    })
    assert service.policy.return_value.registration == ["email", method]
    service.redis.get.return_value = json.dumps({
        **json.loads(service.redis.get.return_value), "method": method, "channel": channel, "check_id": "check",
    })
    service.redis.set_if_not_exists.return_value = True
    status = AsyncMock(return_value="401")
    monkeypatch.setattr(SmsService, "call_status", status)
    proof = AccessConfirm(challenge_id=CONFIRM.challenge_id) if method == "call" else CONFIRM
    result = await service.confirm(proof)
    service.policy.assert_awaited_once_with(channel)
    assert result.step == "register" and result.ticket
    service.auth.issue_session.assert_not_awaited()
    key, raw = service.redis.set.await_args.args
    assert key == "access:ticket:" + result.ticket
    service.redis.get.return_value = raw
    data = AccessComplete(ticket=result.ticket, name="Иван", surname="Иванов", agreed_to_privacy=True)
    await service.complete(data, "127.0.0.1")
    created = service.auth.issue_session.await_args.kwargs["user"]
    service.session.add.assert_called_once_with(created)
    assert created.phone == PHONE and created.is_phone_verified
    assert created.role == UserRole.CUSTOMER
    assert status.await_count == int(method == "call")
    assert service.redis.verify_otp.await_count == int(method == "sms")


@pytest.mark.asyncio
async def test_phone_method_disabled_during_confirmation_cannot_register():
    service, _ = setup_access()
    service.auth._get_user_by_login.return_value = None
    service.policy.return_value = ChannelAuthSettings.model_validate(WEB)
    with pytest.raises(HTTPException) as exc:
        await service.confirm(CONFIRM)
    assert exc.value.status_code == 403
    service.redis.set.assert_not_awaited()
    service.auth.issue_session.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("methods", [["sms"], ["call"], ["sms", "call"]])
async def test_phone_only_channel_can_turn_off_recovery(methods):
    phone_only = {**APP, "login": methods, "registration": [], "recovery": []}
    result = await update_settings(data=AdminSettingsUpdateRequest(customer_auth={"website": WEB, "app": phone_only}))
    assert result.response.customer_auth.app.registration == methods
    assert result.response.customer_auth.app.recovery == []
    assert result.response.customer_auth.website.recovery == ["email"]
    with pytest.raises(ValidationError, match="восстановления"):
        ChannelAuthSettings.model_validate({**phone_only, "login": [*methods, "phone_password"]})
