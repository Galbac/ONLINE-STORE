from datetime import datetime, UTC
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from fastapi import HTTPException

from source.api.api_v1.views.auth import (
    forgot_password,
    get_me,
    login_user,
    logout_user,
    refresh_tokens,
    register_user,
    reset_password,
    send_register_otp,
)
from source.db.models.choises.enum import UserRole
from source.db.models.user import User
from source.errors.auth import (
    InvalidCredentialsError,
    InvalidPasswordResetTokenError,
    InvalidRefreshTokenError,
    PhoneNumberRejectedError,
    PhoneVerificationUnavailableError,
    RegisterOtpInvalidError,
    RegisterOtpExpiredError,
    RegisterOtpMaxAttemptsError,
    UserEmailAlreadyExistsError,
)
from source.schemas.pydantic.auth import (
    AuthResponse,
    ForgotPasswordRequest,
    LogoutRequest,
    RefreshTokenRequest,
    RegisterAuthResponse,
    ResetPasswordRequest,
    SendRegisterOtpRequest,
    SendRegisterOtpResponse,
    UserLoginRequest,
    UserRegisterRequest,
    UserShortResponse,
)
from source.schemas.pydantic.user import UserMeResponse


def unwrap(fn):
    return getattr(fn, "__dishka_orig_func__", fn)


@pytest.fixture
def active_user():
    return User(id=1, name="Иван", role=UserRole.CUSTOMER, is_active=True)


@pytest.fixture
def fake_auth_user():
    return UserShortResponse(
        id=1,
        name="Иван",
        phone="+79991234567",
        email="ivan@example.com",
        role=UserRole.CUSTOMER,
        is_active=True,
    )


@pytest.fixture
def fake_request():
    req = MagicMock()
    req.client = SimpleNamespace(host="127.0.0.1")
    req.headers = {"user-agent": "pytest"}
    return req


# ---------------------------------------------------------
# GET /auth/me
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_get_me_success():
    now = datetime.now(UTC)
    interactor = AsyncMock()
    interactor.execute.return_value = UserMeResponse(
        id=1,
        name="Иван",
        phone="+79991234567",
        email="ivan@example.com",
        role=UserRole.CUSTOMER,
        is_active=True,
        agreed_to_privacy=True,
        marketing_consent=False,
        created_at=now,
        updated_at=now,
    )

    response = await unwrap(get_me)(
        token_payload={"user_id": 1},
        session=AsyncMock(),
        auth_service=AsyncMock(),
        redis_service=AsyncMock(),
        auth_me_interactor=interactor,
    )

    assert response.id == 1
    assert response.name == "Иван"


# ---------------------------------------------------------
# POST /auth/register
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_register_user_success():
    interactor = AsyncMock()
    interactor.execute.return_value = RegisterAuthResponse(
        id=1,
        name="Иван",
        phone="+79991234567",
        email="ivan@example.com",
        role=UserRole.CUSTOMER,
        is_active=True,
        access_token="access_token_123",
        refresh_token="refresh_token_123",
        token_type="bearer",
        expires_in=3600,
    )
    commiter = AsyncMock()
    redis_service = AsyncMock()
    operations = MagicMock()
    operations.attach_mock(commiter.commit, "commit")
    operations.attach_mock(redis_service.delete_by_pattern, "delete_by_pattern")
    operations.attach_mock(redis_service.delete, "delete")

    body = UserRegisterRequest(
        name="Иван",
        phone="+79991234567",
        email="ivan@example.com",
        otp_code="1234",
        password="SecurePassword123!",
        agreed_to_privacy=True,
        marketing_consent=True,
    )

    response = await unwrap(register_user)(
        body=body,
        session=AsyncMock(),
        commiter=commiter,
        auth_service=AsyncMock(),
        redis_service=redis_service,
        auth_register_interactor=interactor,
    )

    assert response.id == 1
    assert response.access_token == "access_token_123"
    assert commiter.commit.called
    assert operations.mock_calls == [
        call.commit(),
        call.delete_by_pattern("admin:users:list:*"),
        call.delete("admin:dashboard:summary"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure, status", [
    (RegisterOtpInvalidError("Неверный код"), 400),
    (RegisterOtpExpiredError("Код недействителен"), 410),
    (RegisterOtpMaxAttemptsError("Пять неверных попыток"), 410),
])
async def test_register_signals_when_a_new_challenge_is_required(failure, status):
    interactor = AsyncMock()
    interactor.execute.side_effect = failure
    commiter = AsyncMock()
    with pytest.raises(HTTPException) as exc:
        await unwrap(register_user)(
            body=UserRegisterRequest(
                name="Иван", phone="+79991234567", email="ivan@example.com",
                otp_code="1234", password="SecurePassword123!",
            ),
            session=AsyncMock(), commiter=commiter, auth_service=AsyncMock(),
            redis_service=AsyncMock(), auth_register_interactor=interactor,
        )
    assert exc.value.status_code == status
    assert exc.value.detail == str(failure)
    commiter.rollback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [UserEmailAlreadyExistsError(), RuntimeError("commit failed")])
async def test_register_failure_does_not_invalidate_admin_caches(failure):
    interactor = AsyncMock()
    commiter = AsyncMock()
    redis_service = AsyncMock()
    if isinstance(failure, UserEmailAlreadyExistsError):
        interactor.execute.side_effect = failure
        expected_error = HTTPException
    else:
        commiter.commit.side_effect = failure
        expected_error = RuntimeError

    with pytest.raises(expected_error):
        await unwrap(register_user)(
            body=UserRegisterRequest(
                name="Иван", phone="+79991234567", email="ivan@example.com",
                otp_code="1234", password="SecurePassword123!", agreed_to_privacy=True,
            ),
            session=AsyncMock(), commiter=commiter, auth_service=AsyncMock(),
            redis_service=redis_service, auth_register_interactor=interactor,
        )

    redis_service.delete_by_pattern.assert_not_awaited()
    redis_service.delete.assert_not_awaited()
    if isinstance(failure, UserEmailAlreadyExistsError):
        commiter.commit.assert_not_awaited()
        commiter.rollback.assert_awaited_once()


# ---------------------------------------------------------
# POST /auth/register/send-otp
# ---------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["call", "sms"])
@pytest.mark.parametrize("invalid", [True, False])
async def test_register_otp_distinguishes_invalid_phone_from_outage(fake_request, method, invalid):
    interactor = AsyncMock()
    interactor.execute.side_effect = PhoneNumberRejectedError("Проверьте номер") if invalid else PhoneVerificationUnavailableError()
    with pytest.raises(HTTPException) as exc:
        await unwrap(send_register_otp)(
            request=fake_request, session=AsyncMock(), auth_service=AsyncMock(),
            redis_service=AsyncMock(), email_service=AsyncMock(),
            body=SendRegisterOtpRequest(email="ivan@example.com", phone="+79990000003", verification_method=method),
            auth_send_register_otp_interactor=interactor,
        )
    if invalid:
        assert exc.value.status_code == 400
        assert exc.value.detail[0]["loc"] == ["body", "phone"]
        assert exc.value.detail[0]["msg"] == "Проверьте номер"
    else:
        assert exc.value.status_code == 503
        assert ("звонка" if method == "call" else "СМС") in exc.value.detail


@pytest.mark.asyncio
async def test_send_register_otp_success(fake_request):
    interactor = AsyncMock()
    interactor.execute.return_value = SendRegisterOtpResponse(
        message="Код подтверждения отправлен на указанную почту",
        email="ivan@example.com",
        expires_in=600,
        cooldown_seconds=60,
    )
    body = SendRegisterOtpRequest(email="ivan@example.com")

    response = await unwrap(send_register_otp)(
        request=fake_request,
        body=body,
        session=AsyncMock(),
        auth_service=AsyncMock(),
        redis_service=AsyncMock(),
        email_service=AsyncMock(),
        auth_send_register_otp_interactor=interactor,
    )

    assert response.email == "ivan@example.com"
    assert response.expires_in == 600


# ---------------------------------------------------------
# POST /auth/login
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_login_user_success(fake_auth_user):
    interactor = AsyncMock()
    interactor.execute.return_value = AuthResponse(
        access_token="access_token_123",
        refresh_token="refresh_token_123",
        token_type="bearer",
        expires_in=3600,
        user=fake_auth_user,
    )
    commiter = AsyncMock()

    body = UserLoginRequest(login="+79991234567", password="SecurePassword123!")
    response = await unwrap(login_user)(
        body=body,
        session=AsyncMock(),
        commiter=commiter,
        auth_service=AsyncMock(),
        auth_login_interactor=interactor,
    )

    assert response.access_token == "access_token_123"
    assert response.user.id == 1
    assert commiter.commit.called


@pytest.mark.asyncio
async def test_login_user_invalid_credentials():
    interactor = AsyncMock()
    interactor.execute.side_effect = InvalidCredentialsError
    commiter = AsyncMock()

    body = UserLoginRequest(login="+79991234567", password="WrongPassword")
    with pytest.raises(HTTPException) as exc:
        await unwrap(login_user)(
            body=body,
            session=AsyncMock(),
            commiter=commiter,
            auth_service=AsyncMock(),
            auth_login_interactor=interactor,
        )
    assert exc.value.status_code == 401
    assert commiter.rollback.called


# ---------------------------------------------------------
# POST /auth/refresh
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_refresh_tokens_success(fake_request, fake_auth_user):
    interactor = AsyncMock()
    interactor.execute.return_value = AuthResponse(
        access_token="new_access_123",
        refresh_token="new_refresh_123",
        token_type="bearer",
        expires_in=3600,
        user=fake_auth_user,
    )
    commiter = AsyncMock()

    body = RefreshTokenRequest(refresh_token="valid_refresh")
    response = await unwrap(refresh_tokens)(
        body=body,
        request=fake_request,
        session=AsyncMock(),
        commiter=commiter,
        auth_service=AsyncMock(),
        redis_service=AsyncMock(),
        auth_refresh_interactor=interactor,
    )

    assert response.access_token == "new_access_123"
    assert commiter.commit.called


@pytest.mark.asyncio
async def test_refresh_tokens_invalid(fake_request):
    interactor = AsyncMock()
    interactor.execute.side_effect = InvalidRefreshTokenError
    commiter = AsyncMock()

    body = RefreshTokenRequest(refresh_token="bad_token")
    with pytest.raises(HTTPException) as exc:
        await unwrap(refresh_tokens)(
            body=body,
            request=fake_request,
            session=AsyncMock(),
            commiter=commiter,
            auth_service=AsyncMock(),
            redis_service=AsyncMock(),
            auth_refresh_interactor=interactor,
        )
    assert exc.value.status_code == 401


# ---------------------------------------------------------
# POST /auth/logout
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_logout_user_success(active_user):
    interactor = AsyncMock()
    commiter = AsyncMock()
    blacklist = AsyncMock()
    redis = AsyncMock()
    payload = {"jti": "logout-test"}

    body = LogoutRequest(refresh_token="some_token")
    response = await unwrap(logout_user)(
        body=body,
        current_user=active_user,
        session=AsyncMock(),
        commiter=commiter,
        auth_service=AsyncMock(),
        auth_logout_interactor=interactor,
        token_payload=payload,
        jwt_blacklist_service=blacklist,
        redis_service=redis,
    )

    assert response.message == "Вы успешно вышли из аккаунта"
    blacklist.blacklist_access_token.assert_awaited_once_with(redis_service=redis, token_payload=payload)
    assert commiter.commit.called


# ---------------------------------------------------------
# POST /auth/forgot-password & reset-password
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_forgot_password_success(fake_request):
    interactor = AsyncMock()
    interactor.execute.return_value = SimpleNamespace(message="Инструкции отправлены")

    body = ForgotPasswordRequest(login="+79991234567")
    response = await unwrap(forgot_password)(
        body=body,
        request=fake_request,
        session=AsyncMock(),
        auth_service=AsyncMock(),
        redis_service=AsyncMock(),
        email_service=AsyncMock(),
        telegram_service=AsyncMock(),
        auth_forgot_password_interactor=interactor,
    )

    assert "инструкции" in response.message.lower()


@pytest.mark.asyncio
async def test_reset_password_invalid_token():
    interactor = AsyncMock()
    interactor.execute.side_effect = InvalidPasswordResetTokenError
    commiter = AsyncMock()

    body = ResetPasswordRequest(
        token="invalid_token",
        new_password="NewPassword123!",
        new_password_confirm="NewPassword123!",
    )
    with pytest.raises(HTTPException) as exc:
        await unwrap(reset_password)(
            body=body,
            session=AsyncMock(),
            commiter=commiter,
            auth_service=AsyncMock(),
            redis_service=AsyncMock(),
            auth_reset_password_interactor=interactor,
        )
    assert exc.value.status_code == 401
    assert commiter.rollback.called
