from source.errors.notification import NotificationSendError
from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from source.api.dependencies import get_current_user, verify_access_token
from source.common.commiter import Commiter
from source.db.models.user import User
from source.errors.auth import (
    ChangePasswordRateLimitExceededError,
    CurrentUserNotFoundError,
    InactiveUserError,
    InvalidCurrentPasswordError,
    InvalidCredentialsError,
    InvalidPasswordResetTokenError,
    InvalidRefreshTokenError,
    InvalidRefreshTokenTypeError,
    NewPasswordSameAsOldError,
    PasswordResetRateLimitExceededError,
    PasswordResetUserNotFoundError,
    RefreshTokenAlreadyRevokedError,
    RefreshTokenExpiredError,
    RefreshTokenNotFoundError,
    RefreshTokenRateLimitExceededError,
    RefreshTokenUserNotFoundError,
    PhoneNumberRejectedError,
    PhoneVerificationUnavailableError,
    RegisterEmailRequiredError,
    RegisterOtpExpiredError,
    RegisterOtpInvalidError,
    RegisterOtpMaxAttemptsError,
    RegisterOtpRateLimitError,
    UserEmailAlreadyExistsError,
    UserPhoneAlreadyExistsError,
)
from source.interactors.auth_change_password import AuthChangePasswordInteractor
from source.interactors.auth_forgot_password import AuthForgotPasswordInteractor
from source.interactors.auth_login import AuthLoginInteractor
from source.interactors.auth_logout import AuthLogoutInteractor
from source.interactors.auth_me import AuthMeInteractor
from source.interactors.auth_refresh import AuthRefreshInteractor
from source.interactors.auth_register import AuthRegisterInteractor
from source.interactors.auth_reset_password import AuthResetPasswordInteractor
from source.interactors.auth_send_register_otp import AuthSendRegisterOtpInteractor
from source.schemas.pydantic.auth import (
    AuthResponse,
    ChangePasswordRequest,
    CurrentUserResponse,
    ForgotPasswordRequest,
    LogoutRequest,
    MessageResponse,
    RegisterAuthResponse,
    RegisterCallStatusRequest,
    RegisterCallStatusResponse,
    RefreshTokenRequest,
    ResetPasswordRequest,
    SendRegisterOtpRequest,
    SendRegisterOtpResponse,
    TokenPairResponse,
    UserLoginRequest,
    UserRegisterRequest,
)
from source.services.admin_auth import JwtBlacklistService
from source.services.auth import AuthService
from source.services.notifications import EmailService, TelegramNotificationService
from source.services.admin_dashboard_cache import AdminDashboardCacheService
from source.services.redis import RedisService

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get(
    "/me",
    response_model=CurrentUserResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Пользователь не авторизован или access_token недействителен.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Пользователь заблокирован или неактивен.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Пользователь не найден.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Внутренняя ошибка сервера.",
        },
    },
)
@inject
async def get_me(
    token_payload: dict = Depends(verify_access_token),
    session: FromDishka[AsyncSession] = None,
    auth_service: FromDishka[AuthService] = None,
    redis_service: FromDishka[RedisService] = None,
    auth_me_interactor: FromDishka[AuthMeInteractor] = None,
) -> CurrentUserResponse:
    try:
        return await auth_me_interactor.execute(
            session=session,
            auth_service=auth_service,
            redis_service=redis_service,
            user_id=int(token_payload["user_id"]),
        )
    except CurrentUserNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Пользователь не найден",
        ) from error
    except InactiveUserError as error:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Пользователь заблокирован или неактивен",
        ) from error


@router.post(
    "/register/send-otp",
    response_model=SendRegisterOtpResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Неверные входные данные.",
        },
        status.HTTP_409_CONFLICT: {
            "description": "Пользователь с таким email или телефоном уже существует.",
        },
        status.HTTP_429_TOO_MANY_REQUESTS: {
            "description": "Превышен лимит запросов кода.",
        },
        503: {"description": "Не удалось отправить код подтверждения. Попробуйте позже"},
    },
)
@inject
async def send_register_otp(
    request: Request,
    body: SendRegisterOtpRequest,
    session: FromDishka[AsyncSession],
    auth_service: FromDishka[AuthService],
    redis_service: FromDishka[RedisService],
    email_service: FromDishka[EmailService],
    auth_send_register_otp_interactor: FromDishka[AuthSendRegisterOtpInteractor],
) -> SendRegisterOtpResponse:
    client_ip = request.client.host if request.client else "127.0.0.1"
    try:
        return await auth_send_register_otp_interactor.execute(
            session=session,
            auth_service=auth_service,
            redis_service=redis_service,
            email_service=email_service,
            data=body,
            ip_address=client_ip,
        )
    except RegisterOtpInvalidError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except PhoneNumberRejectedError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=[{"loc": ["body", "phone"], "type": "value_error", "msg": str(error)}],
        ) from error
    except PhoneVerificationUnavailableError as error:
        detail = "Не удалось получить номер для звонка." if body.verification_method == "call" else "Не удалось отправить СМС."
        raise HTTPException(status_code=503, detail=f"{detail} Попробуйте позже.") from error
    except NotificationSendError as error:
        raise HTTPException(status_code=503, detail="Не удалось отправить код подтверждения. Попробуйте позже") from error
    except UserEmailAlreadyExistsError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Пользователь с таким email уже существует",
        ) from error
    except UserPhoneAlreadyExistsError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Пользователь с таким телефоном уже существует",
        ) from error
    except (PasswordResetRateLimitExceededError, RegisterOtpRateLimitError) as error:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Слишком много запросов подтверждения. Повторите попытку позже.",
        ) from error


@router.post("/register/call-status", response_model=RegisterCallStatusResponse)
@inject
async def register_call_status(
    body: RegisterCallStatusRequest,
    auth_service: FromDishka[AuthService],
    redis_service: FromDishka[RedisService],
) -> RegisterCallStatusResponse:
    try:
        confirmed = await auth_service.registration_call_confirmed(redis_service, body)
        return RegisterCallStatusResponse(confirmed=confirmed)
    except RegisterOtpExpiredError as error:
        raise HTTPException(status_code=410, detail=str(error)) from error
    except RegisterOtpRateLimitError as error:
        raise HTTPException(status_code=429, detail=str(error)) from error
    except PhoneVerificationUnavailableError as error:
        raise HTTPException(status_code=503, detail="Не удалось проверить звонок. Попробуйте ещё раз.") from error


@router.post(
    "/register",
    response_model=RegisterAuthResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        410: {"description": "Код или запрос звонка больше не действует. Запросите новый."},
        429: {"description": "Слишком частая проверка звонка."},
        503: {"description": "Сервис проверки звонка временно недоступен."},
        status.HTTP_400_BAD_REQUEST: {
            "description": "Неверные входные данные.",
        },
        status.HTTP_409_CONFLICT: {
            "description": "Пользователь с таким телефоном или email уже существует.",
        },
    },
)
@inject
async def register_user(
    body: UserRegisterRequest,
    session: FromDishka[AsyncSession],
    commiter: FromDishka[Commiter],
    auth_service: FromDishka[AuthService],
    redis_service: FromDishka[RedisService],
    auth_register_interactor: FromDishka[AuthRegisterInteractor],
) -> RegisterAuthResponse:
    try:
        response = await auth_register_interactor.execute(
            session=session,
            auth_service=auth_service,
            redis_service=redis_service,
            data=body,
        )
        await commiter.commit()
        await redis_service.delete_by_pattern("admin:users:list:*")
        await AdminDashboardCacheService().invalidate_summary(redis_service=redis_service)
        return response
    except PhoneVerificationUnavailableError as error:
        await commiter.rollback()
        raise HTTPException(status_code=503, detail="Не удалось проверить звонок. Попробуйте ещё раз.") from error
    except RegisterOtpRateLimitError as error:
        await commiter.rollback()
        raise HTTPException(status_code=429, detail=str(error)) from error
    except (RegisterOtpExpiredError, RegisterOtpMaxAttemptsError) as error:
        await commiter.rollback()
        raise HTTPException(status_code=status.HTTP_410_GONE, detail=str(error)) from error
    except (RegisterEmailRequiredError, RegisterOtpInvalidError) as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        ) from error
    except UserPhoneAlreadyExistsError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Пользователь с таким телефоном уже существует",
        ) from error
    except UserEmailAlreadyExistsError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Пользователь с таким email уже существует",
        ) from error


@router.post(
    "/login",
    response_model=AuthResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Неверные входные данные.",
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Неверный логин или пароль.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Пользователь заблокирован или неактивен.",
        },
    },
)
@inject
async def login_user(
    body: UserLoginRequest,
    session: FromDishka[AsyncSession],
    commiter: FromDishka[Commiter],
    auth_service: FromDishka[AuthService],
    auth_login_interactor: FromDishka[AuthLoginInteractor],
) -> AuthResponse:
    try:
        response = await auth_login_interactor.execute(
            session=session,
            auth_service=auth_service,
            data=body,
        )
        await commiter.commit()
        return response
    except InvalidCredentialsError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Неверный логин или пароль",
        ) from error
    except InactiveUserError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Пользователь заблокирован или неактивен",
        ) from error


@router.post(
    "/refresh",
    response_model=TokenPairResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Refresh token недействителен, истёк, отозван или имеет неверный тип.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Пользователь заблокирован или неактивен.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Пользователь не найден.",
        },
        status.HTTP_429_TOO_MANY_REQUESTS: {
            "description": "Слишком много запросов на обновление токена.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Внутренняя ошибка сервера.",
        },
    },
)
@inject
async def refresh_tokens(
    body: RefreshTokenRequest,
    request: Request,
    session: FromDishka[AsyncSession],
    commiter: FromDishka[Commiter],
    auth_service: FromDishka[AuthService],
    redis_service: FromDishka[RedisService],
    auth_refresh_interactor: FromDishka[AuthRefreshInteractor],
) -> TokenPairResponse:
    try:
        response = await auth_refresh_interactor.execute(
            session=session,
            auth_service=auth_service,
            redis_service=redis_service,
            data=body,
            ip_address=request.client.host if request.client else "unknown",
            user_agent=request.headers.get("user-agent"),
        )
        await commiter.commit()
        return response
    except InvalidRefreshTokenTypeError as error:
        await commiter.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Передан токен неверного типа",
        ) from error
    except RefreshTokenExpiredError as error:
        await commiter.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token истёк",
        ) from error
    except RefreshTokenAlreadyRevokedError as error:
        await commiter.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token уже был использован или отозван",
        ) from error
    except (InvalidRefreshTokenError, RefreshTokenNotFoundError) as error:
        await commiter.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Недействительный refresh token",
        ) from error
    except RefreshTokenUserNotFoundError as error:
        await commiter.commit()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Пользователь не найден",
        ) from error
    except InactiveUserError as error:
        await commiter.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Пользователь заблокирован или неактивен",
        ) from error
    except RefreshTokenRateLimitExceededError as error:
        await commiter.commit()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Слишком много запросов на обновление токена",
        ) from error


@router.post(
    "/logout",
    response_model=MessageResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Пользователь не авторизован или access_token недействителен.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Refresh token не найден.",
        },
        status.HTTP_400_BAD_REQUEST: {
            "description": "Refresh token уже отозван.",
        },
    },
)
@inject
async def logout_user(
    body: LogoutRequest,
    token_payload: dict = Depends(verify_access_token),
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    auth_service: FromDishka[AuthService] = None,
    auth_logout_interactor: FromDishka[AuthLogoutInteractor] = None,
    jwt_blacklist_service: FromDishka[JwtBlacklistService] = None,
    redis_service: FromDishka[RedisService] = None,
) -> MessageResponse:
    try:
        await auth_logout_interactor.execute(
            session=session,
            auth_service=auth_service,
            user=current_user,
            refresh_token=body.refresh_token,
        )
        await jwt_blacklist_service.blacklist_access_token(
            redis_service=redis_service,
            token_payload=token_payload,
        )
        await commiter.commit()
        return MessageResponse(message="Вы успешно вышли из аккаунта")
    except RefreshTokenNotFoundError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Refresh token не найден",
        ) from error
    except RefreshTokenAlreadyRevokedError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Refresh token уже отозван",
        ) from error


@router.post(
    "/forgot-password",
    response_model=MessageResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Неверный формат login.",
        },
        status.HTTP_429_TOO_MANY_REQUESTS: {
            "description": "Слишком много запросов на восстановление пароля.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Внутренняя ошибка сервера.",
        },
    },
)
@inject
async def forgot_password(
    body: ForgotPasswordRequest,
    request: Request,
    session: FromDishka[AsyncSession],
    auth_service: FromDishka[AuthService],
    redis_service: FromDishka[RedisService],
    email_service: FromDishka[EmailService],
    telegram_service: FromDishka[TelegramNotificationService],
    auth_forgot_password_interactor: FromDishka[AuthForgotPasswordInteractor],
) -> MessageResponse:
    try:
        return await auth_forgot_password_interactor.execute(
            session=session,
            auth_service=auth_service,
            redis_service=redis_service,
            email_service=email_service,
            telegram_service=telegram_service,
            data=body,
            ip_address=request.client.host if request.client else "unknown",
            user_agent=request.headers.get("user-agent"),
        )
    except PasswordResetRateLimitExceededError as error:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Слишком много запросов на восстановление пароля",
        ) from error


@router.post(
    "/reset-password",
    response_model=MessageResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Пароли не совпадают, пароль слишком слабый или совпадает со старым.",
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Недействительный или истёкший токен восстановления.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Пользователь заблокирован или неактивен.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Пользователь не найден.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Внутренняя ошибка сервера.",
        },
    },
)
@inject
async def reset_password(
    body: ResetPasswordRequest,
    session: FromDishka[AsyncSession],
    commiter: FromDishka[Commiter],
    auth_service: FromDishka[AuthService],
    redis_service: FromDishka[RedisService],
    auth_reset_password_interactor: FromDishka[AuthResetPasswordInteractor],
) -> MessageResponse:
    try:
        response = await auth_reset_password_interactor.execute(
            session=session,
            auth_service=auth_service,
            redis_service=redis_service,
            data=body,
        )
        await commiter.commit()
        return response
    except InvalidPasswordResetTokenError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Недействительный или истёкший токен восстановления",
        ) from error
    except PasswordResetUserNotFoundError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Пользователь не найден",
        ) from error
    except InactiveUserError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Пользователь заблокирован или неактивен",
        ) from error
    except NewPasswordSameAsOldError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Новый пароль совпадает со старым",
        ) from error


@router.post(
    "/change-password",
    response_model=MessageResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Пароли не совпадают, пароль слишком слабый или совпадает со старым.",
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Пользователь не авторизован или access_token недействителен.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Текущий пароль неверный или пользователь неактивен.",
        },
        status.HTTP_429_TOO_MANY_REQUESTS: {
            "description": "Слишком много попыток смены пароля.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Внутренняя ошибка сервера.",
        },
    },
)
@inject
async def change_password(
    body: ChangePasswordRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    authorization: str | None = Header(default=None),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    auth_service: FromDishka[AuthService] = None,
    redis_service: FromDishka[RedisService] = None,
    auth_change_password_interactor: FromDishka[AuthChangePasswordInteractor] = None,
) -> MessageResponse:
    try:
        _, _, access_token = (authorization or "").partition(" ")
        response = await auth_change_password_interactor.execute(
            session=session,
            auth_service=auth_service,
            redis_service=redis_service,
            user=current_user,
            data=body,
            ip_address=request.client.host if request.client else "unknown",
            access_token=access_token or None,
        )
        await commiter.commit()
        return response
    except InvalidCurrentPasswordError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Текущий пароль указан неверно",
        ) from error
    except InactiveUserError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Пользователь заблокирован или неактивен",
        ) from error
    except ChangePasswordRateLimitExceededError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Слишком много попыток смены пароля",
        ) from error
    except NewPasswordSameAsOldError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Новый пароль не должен совпадать со старым",
        ) from error
