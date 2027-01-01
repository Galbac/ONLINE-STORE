from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from source.api.dependencies import get_current_user
from source.common.commiter import Commiter
from source.db.models.choises.enum import UserRole
from source.db.models.user import User
from source.errors.auth import (
    ActiveOrdersExistError,
    CurrentUserNotFoundError,
    EmptyUserProfileUpdateError,
    InvalidCurrentPasswordError,
    InactiveUserError,
    LastActiveAdminDeleteError,
    PhoneOtpExpiredError,
    PhoneOtpInvalidError,
    PhoneOtpRateLimitError,
    PhoneNumberRejectedError,
    PhoneVerificationUnavailableError,
    UserDeleteConfirmationRequiredError,
    UserEmailAlreadyExistsError,
    UserPhoneAlreadyExistsError,
)
from source.repositories.settings import SettingsRepository
from source.schemas.pydantic.auth import MessageResponse
from source.schemas.pydantic.user import (
    MarketingConsentUpdateRequest,
    PhoneChallengeResponse,
    PhoneVerifyOtpRequest,
    UserMeDeleteRequest,
    UserMeResponse,
    UserMeUpdateRequest,
)
from source.repositories.user import UserRepository
from source.services.admin_auth import STAFF_ROLES
from source.services.admin_auth_cache import AdminAuthCacheService
from source.services.admin_staff_cache import AdminStaffCacheService
from source.services.auth import AuthService
from source.services.auth_cache import AuthCacheService
from source.services.cart_cache import CartCacheService
from source.services.favorite_cache import FavoriteCacheService
from source.services.order_cache import OrderCacheService
from source.services.profile_cache import ProfileCacheService
from source.services.admin_dashboard_cache import AdminDashboardCacheService
from source.services.redis import RedisService
from source.services.user import UserService
from source.services.user_cache import UserCacheService

router = APIRouter(prefix="/users", tags=["users"])


async def _invalidate_identity_views_after_commit(*, redis_service: RedisService, user: User) -> None:
    await AdminAuthCacheService().invalidate_me(redis_service=redis_service, user_id=user.id)
    if getattr(user, "role", None) in STAFF_ROLES:
        await AdminStaffCacheService().invalidate_all(redis_service=redis_service)


@router.get(
    "/me",
    response_model=UserMeResponse,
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
async def get_user_me(
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    redis_service: FromDishka[RedisService] = None,
    user_service: FromDishka[UserService] = None,
    user_cache_service: FromDishka[UserCacheService] = None,
) -> UserMeResponse:
    try:
        return await user_service.get_current_user_profile(
            session=session,
            redis_service=redis_service,
            user_cache_service=user_cache_service,
            user_id=current_user.id,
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


@router.patch(
    "/me",
    response_model=UserMeResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Неверные данные профиля.",
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Пользователь не авторизован или access_token недействителен.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Пользователь заблокирован или неактивен.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Пользователь не найден.",
        },
        status.HTTP_409_CONFLICT: {
            "description": "Контакт уже используется или требуется подтверждение почты.",
        },
        status.HTTP_410_GONE: {
            "description": "Срок действия кода истёк или исчерпаны попытки.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Внутренняя ошибка сервера.",
        },
    },
)
@inject
async def update_user_me(
    body: UserMeUpdateRequest,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    user_service: FromDishka[UserService] = None,
    user_cache_service: FromDishka[UserCacheService] = None,
    auth_cache_service: FromDishka[AuthCacheService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
    user_repository: FromDishka[UserRepository] = None,
) -> UserMeResponse:
    try:
        response = await user_service.update_current_user_profile(
            session=session,
            redis_service=redis_service,
            user_cache_service=user_cache_service,
            auth_cache_service=auth_cache_service,
            profile_cache_service=profile_cache_service,
            user_repository=user_repository,
            user_id=current_user.id,
            data=body,
        )
        await commiter.commit()
        await _invalidate_identity_views_after_commit(redis_service=redis_service, user=current_user)
        await redis_service.delete_by_pattern("admin:users:list:*")
        await redis_service.delete_by_pattern(f"admin:users:detail:*:{current_user.id}")
        return response
    except IntegrityError as error:
        await commiter.rollback()
        if getattr(error.orig, "sqlstate", None) != "23505":
            raise
        raise HTTPException(409, "Телефон или почта уже используются") from error
    except EmptyUserProfileUpdateError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Не передано ни одного поля для изменения",
        ) from error
    except CurrentUserNotFoundError as error:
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


@router.delete(
    "/me",
    response_model=MessageResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Не подтверждено удаление аккаунта.",
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Пользователь не авторизован или access_token недействителен.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Неверный пароль или пользователь уже заблокирован.",
        },
        status.HTTP_409_CONFLICT: {
            "description": "У пользователя есть активные заказы.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Внутренняя ошибка сервера.",
        },
        404: {"description": "Пользователь не найден"},
    },
)
@inject
async def delete_user_me(
    body: UserMeDeleteRequest,
    current_user: User = Depends(get_current_user),
    authorization: str | None = Header(default=None),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    user_service: FromDishka[UserService] = None,
    user_cache_service: FromDishka[UserCacheService] = None,
    auth_cache_service: FromDishka[AuthCacheService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
    auth_service: FromDishka[AuthService] = None,
    user_repository: FromDishka[UserRepository] = None,
) -> MessageResponse:
    try:
        _, _, access_token = (authorization or "").partition(" ")
        await user_service.delete_current_user_account(
            session=session,
            redis_service=redis_service,
            user_cache_service=user_cache_service,
            auth_cache_service=auth_cache_service,
            profile_cache_service=profile_cache_service,
            auth_service=auth_service,
            user_repository=user_repository,
            user_id=current_user.id,
            data=body,
            access_token=access_token or None,
        )
        await commiter.commit()
        await _invalidate_identity_views_after_commit(redis_service=redis_service, user=current_user)
        await redis_service.delete_by_pattern("admin:users:list:*")
        await redis_service.delete_by_pattern(f"admin:users:detail:*:{current_user.id}")
        await AdminDashboardCacheService().invalidate_summary(redis_service=redis_service)
        if current_user.role == UserRole.CUSTOMER:
            user_id = current_user.id
            await profile_cache_service.delete_summary(redis_service=redis_service, user_id=user_id)
            await profile_cache_service.invalidate_addresses(redis_service=redis_service, user_id=user_id)
            await profile_cache_service.invalidate_orders(redis_service=redis_service, user_id=user_id)
            await CartCacheService().invalidate_cart(redis_service=redis_service, user_id=user_id)
            await FavoriteCacheService().invalidate(redis_service=redis_service, user_id=user_id)
            orders = OrderCacheService()
            await orders.invalidate_my_orders(redis_service=redis_service, user_id=user_id)
            await orders.invalidate_detail(redis_service=redis_service, user_id=user_id)
            await orders.invalidate_status(redis_service=redis_service, user_id=user_id)
            await redis_service.delete_by_pattern("admin:orders:*")
        return MessageResponse(message="Аккаунт успешно удалён")
    except UserDeleteConfirmationRequiredError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Для удаления аккаунта необходимо подтверждение",
        ) from error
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
    except CurrentUserNotFoundError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Пользователь не найден",
        ) from error
    except LastActiveAdminDeleteError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Нельзя удалить последнего активного администратора",
        ) from error
    except ActiveOrdersExistError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Нельзя удалить аккаунт, пока есть активные заказы",
        ) from error


@router.post(
    "/phone/send-otp",
    response_model=PhoneChallengeResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Пользователь не авторизован."},
        status.HTTP_429_TOO_MANY_REQUESTS: {"description": "Слишком много запросов кода."},
        status.HTTP_400_BAD_REQUEST: {"description": "Номер телефона не подходит для подтверждения."},
        503: {"description": "Подтверждение телефона временно недоступно"},
    },
)
@inject
async def send_phone_otp(
    request: Request,
    session: FromDishka[AsyncSession],
    current_user: User = Depends(get_current_user),
    redis_service: FromDishka[RedisService] = None,
    user_service: FromDishka[UserService] = None,
) -> PhoneChallengeResponse:
    client_ip = request.client.host if request.client else "127.0.0.1"
    store = await SettingsRepository().get(session=session)
    method = store.phone_verification_method if store else "sms"
    try:
        return await user_service.send_phone_verification_otp(
            method=method,
            redis_service=redis_service,
            user=current_user,
            ip_address=client_ip,
        )
    except PhoneNumberRejectedError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)) from error
    except PhoneVerificationUnavailableError as error:
        detail = "Не удалось получить номер для звонка." if method == "call" else "Не удалось отправить СМС."
        raise HTTPException(status_code=503, detail=f"{detail} Попробуйте позже.") from error
    except PhoneOtpRateLimitError as error:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Слишком много запросов. Пожалуйста, подождите 60 секунд",
        ) from error


@router.post(
    "/phone/verify-otp",
    response_model=UserMeResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Неверный код или звонок ещё не получен."},
        status.HTTP_202_ACCEPTED: {"description": "Ожидаем звонок."},
        status.HTTP_409_CONFLICT: {"description": "Способ подтверждения изменился."},
        status.HTTP_410_GONE: {"description": "Время ожидания звонка истекло."},
        status.HTTP_401_UNAUTHORIZED: {"description": "Пользователь не авторизован."},
        503: {"description": "Подтверждение телефона временно недоступно"},
    },
)
@inject
async def verify_phone_otp(
    body: PhoneVerifyOtpRequest,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    user_service: FromDishka[UserService] = None,
    user_cache_service: FromDishka[UserCacheService] = None,
    auth_cache_service: FromDishka[AuthCacheService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
) -> UserMeResponse | JSONResponse:
    store = await SettingsRepository().get(session=session)
    method = store.phone_verification_method if store else "sms"
    if method != ("call" if body.otp_code == "call" else "sms"):
        raise HTTPException(status_code=409, detail="Способ подтверждения изменился. Запросите подтверждение заново.")
    try:
        response = await user_service.verify_phone_otp(
            session=session,
            redis_service=redis_service,
            user_cache_service=user_cache_service,
            auth_cache_service=auth_cache_service,
            profile_cache_service=profile_cache_service,
            user=current_user,
            otp_code=body.otp_code,
        )
        await commiter.commit()
        await _invalidate_identity_views_after_commit(redis_service=redis_service, user=current_user)
        return response
    except PhoneVerificationUnavailableError as error:
        await commiter.rollback()
        raise HTTPException(status_code=503, detail="Подтверждение телефона временно недоступно") from error
    except PhoneOtpRateLimitError as error:
        await commiter.rollback()
        raise HTTPException(status_code=429, detail="Повторите проверку через пару секунд") from error
    except PhoneOtpExpiredError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=410 if body.otp_code == "call" else 400,
            detail="Время подтверждения истекло. Повторите запрос" if body.otp_code == "call" else "Срок действия кода истёк. Запросите новый код",
        ) from error
    except PhoneOtpInvalidError as error:
        await commiter.rollback()
        if body.otp_code == "call":
            if body.allow_pending:
                return JSONResponse(status_code=202, content={"pending": True})
            raise HTTPException(status_code=400, detail="Звонок пока не получен. Повторите проверку.") from error
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Неверный код подтверждения",
        ) from error


@router.patch(
    "/marketing-consent",
    response_model=UserMeResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Пользователь не авторизован."},
    },
)
@inject
async def update_marketing_consent(
    request: Request,
    body: MarketingConsentUpdateRequest,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    user_service: FromDishka[UserService] = None,
    user_cache_service: FromDishka[UserCacheService] = None,
    auth_cache_service: FromDishka[AuthCacheService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
) -> UserMeResponse:
    client_ip = request.client.host if request.client else "127.0.0.1"
    response = await user_service.update_marketing_consent(
        session=session,
        redis_service=redis_service,
        user_cache_service=user_cache_service,
        auth_cache_service=auth_cache_service,
        profile_cache_service=profile_cache_service,
        user=current_user,
        marketing_consent=body.marketing_consent,
        ip_address=client_ip,
    )
    await commiter.commit()
    await _invalidate_identity_views_after_commit(redis_service=redis_service, user=current_user)
    await redis_service.delete_by_pattern("admin:users:list:*")
    await redis_service.delete_by_pattern(f"admin:users:detail:*:{current_user.id}")
    return response
