import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from source.db.models.choises.enum import UserRole
from source.schemas.pydantic.auth import UserLoginRequest
from source.schemas.pydantic.customer_access import AccessComplete, AccessConfirm, AccessStart
from source.schemas.pydantic.settings import AdminSettingsUpdateRequest, ChannelAuthSettings
from source.services.auth import AuthService
from source.services.customer_access import CustomerAccessService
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
    assert result.settings_repository.updated[0]["customer_auth"] == {"website": WEB, "app": APP}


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
    service = CustomerAccessService(AsyncMock(), redis, auth)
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
