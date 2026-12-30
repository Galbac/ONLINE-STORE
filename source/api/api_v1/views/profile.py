import base64
from datetime import date
from uuid import uuid4
from pydantic import ValidationError
from source.utils.validation import format_pydantic_validation_error

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from source.schemas.pydantic.constraints import DatabaseId
from source.api.dependencies import get_current_user, select_store_context
from source.common.commiter import Commiter
from source.db.models.user import User
from source.errors.auth import (
    AddressAccessDeniedError,
    AddressActiveOrderExistsError,
    AddressNotFoundError,
    CurrentUserNotFoundError,
    EmptyUserProfileUpdateError,
    InactiveUserError,
    OrderAccessDeniedError,
    OrderItemsNotFoundError,
    OrderNotFoundError,
    RepeatOrderUnavailableError,
    UserAddressesLimitExceededError,
)
from source.repositories.address import AddressRepository
from source.repositories.cart import CartRepository
from source.repositories.cart_item import CartItemRepository
from source.repositories.order import OrderRepository
from source.repositories.order_item import OrderItemRepository
from source.repositories.product import ProductRepository
from source.repositories.user import UserRepository
from source.schemas.pydantic.auth import MessageResponse
from source.schemas.pydantic.profile import (
    AddressCreateRequest,
    AddressListQueryParams,
    AddressListResponse,
    AddressResponse,
    AddressUpdateRequest,
    ProfileOrderListQueryParams,
    ProfileOrderListResponse,
    ProfileSummaryResponse,
    RepeatOrderRequest,
    RepeatOrderResponse,
)
from source.services.cart import CartService
from source.services.cart_cache import CartCacheService
from source.services.profile import ProfileService
from source.services.profile_cache import ProfileCacheService
from source.services.order_cache import OrderCacheService
from source.services.redis import RedisService

router = APIRouter(tags=["profile"], dependencies=[Depends(select_store_context)])


async def _invalidate_address_views_after_commit(
    *, redis_service: RedisService, profile_cache_service: ProfileCacheService, user_id: int,
) -> None:
    # Fence off reads that started before commit and could finish after invalidation.
    await redis_service.set(profile_cache_service.address_version_key(user_id), uuid4().hex, ttl_seconds=86400)
    await profile_cache_service.invalidate_addresses(redis_service=redis_service, user_id=user_id)
    await profile_cache_service.delete_summary(redis_service=redis_service, user_id=user_id)
    await redis_service.delete_by_pattern(f"admin:users:detail:*:{user_id}")


@router.post(
    "/profile/orders/{order_id}/repeat",
    response_model=RepeatOrderResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Неверные данные."},
        status.HTTP_401_UNAUTHORIZED: {"description": "Пользователь не авторизован."},
        status.HTTP_403_FORBIDDEN: {"description": "Пользователь заблокирован или заказ чужой."},
        status.HTTP_404_NOT_FOUND: {"description": "Заказ или товары заказа не найдены."},
        status.HTTP_409_CONFLICT: {"description": "Все товары недоступны для повтора."},
    },
)
@inject
async def repeat_profile_order(
    order_id: DatabaseId,
    body: RepeatOrderRequest = Body(default_factory=RepeatOrderRequest),
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    profile_service: FromDishka[ProfileService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
    cart_cache_service: FromDishka[CartCacheService] = None,
    cart_service: FromDishka[CartService] = None,
    user_repository: FromDishka[UserRepository] = None,
    order_repository: FromDishka[OrderRepository] = None,
    order_item_repository: FromDishka[OrderItemRepository] = None,
    product_repository: FromDishka[ProductRepository] = None,
    cart_repository: FromDishka[CartRepository] = None,
    cart_item_repository: FromDishka[CartItemRepository] = None,
) -> RepeatOrderResponse:
    try:
        response = await profile_service.repeat_order(
            session=session,
            redis_service=redis_service,
            profile_cache_service=profile_cache_service,
            cart_cache_service=cart_cache_service,
            cart_service=cart_service,
            user_repository=user_repository,
            order_repository=order_repository,
            order_item_repository=order_item_repository,
            product_repository=product_repository,
            cart_repository=cart_repository,
            cart_item_repository=cart_item_repository,
            user_id=current_user.id,
            order_id=order_id,
            data=body,
        )
        await commiter.commit()
        return response
    except CurrentUserNotFoundError as error:
        await commiter.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Пользователь не найден") from error
    except OrderNotFoundError as error:
        await commiter.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден") from error
    except OrderItemsNotFoundError as error:
        await commiter.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="В заказе нет товаров") from error
    except OrderAccessDeniedError as error:
        await commiter.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден") from error
    except InactiveUserError as error:
        await commiter.rollback()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Пользователь заблокирован или удалён") from error
    except RepeatOrderUnavailableError as error:
        await commiter.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Все товары из заказа недоступны для повторения") from error


@router.get(
    "/profile/orders",
    response_model=ProfileOrderListResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Неверные query params.",
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Пользователь не авторизован или access_token недействителен.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Пользователь заблокирован или удалён.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Внутренняя ошибка сервера.",
        },
        404: {"description": "Пользователь не найден"},
    },
)
@inject
async def get_profile_orders(
    current_user: User = Depends(get_current_user),
    q: str | None = Query(default=None, max_length=100),
    status_group: str | None = Query(default=None, pattern="^(pending_payment|new|processing|completed|cancelled)$"),
    status_filter: str | None = Query(default=None, alias="status", max_length=50),
    payment_status: str | None = Query(default=None, max_length=50),
    delivery_type: str | None = Query(default=None, pattern="^(delivery|pickup)$"),
    date_from: date | None = None,
    date_to: date | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=2**31 - 1),
    session: FromDishka[AsyncSession] = None,
    redis_service: FromDishka[RedisService] = None,
    profile_service: FromDishka[ProfileService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
    user_repository: FromDishka[UserRepository] = None,
    order_repository: FromDishka[OrderRepository] = None,
) -> ProfileOrderListResponse:
    try:
        return await profile_service.get_user_orders(
            session=session,
            redis_service=redis_service,
            profile_cache_service=profile_cache_service,
            user_repository=user_repository,
            order_repository=order_repository,
            user_id=current_user.id,
            query=ProfileOrderListQueryParams(
                q=q,
                status_group=status_group,
                status=status_filter,
                payment_status=payment_status,
                delivery_type=delivery_type,
                date_from=date_from,
                date_to=date_to,
                limit=limit,
                offset=offset,
            ),
        )
    except ValidationError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=format_pydantic_validation_error(error)) from error
    except CurrentUserNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Пользователь не найден",
        ) from error
    except InactiveUserError as error:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Пользователь заблокирован или удалён",
        ) from error


@router.get(
    "/profile",
    response_model=ProfileSummaryResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Пользователь не авторизован или access_token недействителен.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Пользователь заблокирован или удалён.",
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
async def get_profile_summary(
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    redis_service: FromDishka[RedisService] = None,
    profile_service: FromDishka[ProfileService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
    user_repository: FromDishka[UserRepository] = None,
    address_repository: FromDishka[AddressRepository] = None,
    order_repository: FromDishka[OrderRepository] = None,
) -> ProfileSummaryResponse:
    try:
        return await profile_service.get_profile_summary(
            session=session,
            redis_service=redis_service,
            profile_cache_service=profile_cache_service,
            user_repository=user_repository,
            address_repository=address_repository,
            order_repository=order_repository,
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
            detail="Пользователь заблокирован или удалён",
        ) from error


@router.post(
    "/profile/addresses",
    response_model=AddressResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Неверные входные данные.",
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Пользователь не авторизован или access_token недействителен.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Пользователь заблокирован или удалён.",
        },
        status.HTTP_409_CONFLICT: {
            "description": "Превышен лимит адресов.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Внутренняя ошибка сервера.",
        },
        404: {"description": "Пользователь не найден"},
    },
)
@inject
async def create_profile_address(
    body: AddressCreateRequest,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    profile_service: FromDishka[ProfileService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
    user_repository: FromDishka[UserRepository] = None,
    address_repository: FromDishka[AddressRepository] = None,
) -> AddressResponse:
    try:
        response = await profile_service.create_address(
            session=session,
            redis_service=redis_service,
            profile_cache_service=profile_cache_service,
            user_repository=user_repository,
            address_repository=address_repository,
            user_id=current_user.id,
            data=body,
        )
        await commiter.commit()
        await _invalidate_address_views_after_commit(
            redis_service=redis_service, profile_cache_service=profile_cache_service, user_id=current_user.id,
        )
        return response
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
            detail="Пользователь заблокирован или удалён",
        ) from error


@router.get(
    "/profile/addresses/{address_id}/entrance-photo",
    responses={404: {"description": "Фото недоступно"}},
)
@inject
async def get_profile_entrance_photo(
    address_id: DatabaseId,
    response: Response,
    session: FromDishka[AsyncSession],
    address_repository: FromDishka[AddressRepository],
    current_user: User = Depends(get_current_user),
) -> dict[str, str]:
    photo = await address_repository.get_entrance_photo(
        session=session, user_id=current_user.id, address_id=address_id,
    )
    if not photo:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Фото недоступно")
    response.headers["Cache-Control"] = "private, no-store"
    return {"jpeg": base64.b64encode(photo).decode("ascii")}


@router.delete(
    "/profile/addresses/{address_id}",
    response_model=MessageResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Пользователь не авторизован или access_token недействителен.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Пользователь заблокирован, удалён или адрес принадлежит другому пользователю.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Адрес не найден.",
        },
        status.HTTP_409_CONFLICT: {
            "description": "Адрес используется в активном заказе.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Внутренняя ошибка сервера.",
        },
    },
)
@inject
async def delete_profile_address(
    address_id: DatabaseId,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    profile_service: FromDishka[ProfileService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
    user_repository: FromDishka[UserRepository] = None,
    address_repository: FromDishka[AddressRepository] = None,
    order_repository: FromDishka[OrderRepository] = None,
) -> MessageResponse:
    try:
        await profile_service.delete_address(
            session=session,
            redis_service=redis_service,
            profile_cache_service=profile_cache_service,
            user_repository=user_repository,
            address_repository=address_repository,
            order_repository=order_repository,
            user_id=current_user.id,
            address_id=address_id,
        )
        await commiter.commit()
        await _invalidate_address_views_after_commit(
            redis_service=redis_service, profile_cache_service=profile_cache_service, user_id=current_user.id,
        )
        return MessageResponse(message="Адрес успешно удалён")
    except CurrentUserNotFoundError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Пользователь не найден",
        ) from error
    except AddressNotFoundError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Адрес не найден",
        ) from error
    except AddressAccessDeniedError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Адрес не найден",
        ) from error
    except InactiveUserError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Пользователь заблокирован или удалён",
        ) from error
    except AddressActiveOrderExistsError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Адрес используется в активном заказе",
        ) from error
    except UserAddressesLimitExceededError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Превышен лимит адресов",
        ) from error


@router.patch(
    "/profile/addresses/{address_id}",
    response_model=AddressResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Неверные входные данные или не передано ни одного поля.",
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Пользователь не авторизован или access_token недействителен.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Пользователь заблокирован, удалён или адрес принадлежит другому пользователю.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Адрес не найден.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Внутренняя ошибка сервера.",
        },
    },
)
@inject
async def update_profile_address(
    address_id: DatabaseId,
    body: AddressUpdateRequest,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    profile_service: FromDishka[ProfileService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
    user_repository: FromDishka[UserRepository] = None,
    address_repository: FromDishka[AddressRepository] = None,
) -> AddressResponse:
    try:
        response = await profile_service.update_address(
            session=session,
            redis_service=redis_service,
            profile_cache_service=profile_cache_service,
            user_repository=user_repository,
            address_repository=address_repository,
            user_id=current_user.id,
            address_id=address_id,
            data=body,
        )
        await commiter.commit()
        await _invalidate_address_views_after_commit(
            redis_service=redis_service, profile_cache_service=profile_cache_service, user_id=current_user.id,
        )
        if body.model_fields_set - {"is_default"}:
            order_cache_service = OrderCacheService()
            await order_cache_service.invalidate_detail(redis_service=redis_service, user_id=current_user.id)
            await order_cache_service.invalidate_admin_detail(redis_service=redis_service)
        return response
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
    except AddressNotFoundError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Адрес не найден",
        ) from error
    except AddressAccessDeniedError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Адрес не найден",
        ) from error
    except InactiveUserError as error:
        await commiter.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Пользователь заблокирован или удалён",
        ) from error


@router.get(
    "/profile/addresses",
    response_model=AddressListResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Пользователь не авторизован или access_token недействителен.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Пользователь заблокирован или удалён.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Внутренняя ошибка сервера.",
        },
        404: {"description": "Пользователь не найден"},
    },
)
@inject
async def get_profile_addresses(
    current_user: User = Depends(get_current_user),
    include_deleted: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=2**31 - 1),
    session: FromDishka[AsyncSession] = None,
    redis_service: FromDishka[RedisService] = None,
    profile_service: FromDishka[ProfileService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
    user_repository: FromDishka[UserRepository] = None,
    address_repository: FromDishka[AddressRepository] = None,
) -> AddressListResponse:
    try:
        return await profile_service.get_user_addresses(
            session=session,
            redis_service=redis_service,
            profile_cache_service=profile_cache_service,
            user_repository=user_repository,
            address_repository=address_repository,
            user_id=current_user.id,
            query=AddressListQueryParams(
                include_deleted=include_deleted,
                limit=limit,
                offset=offset,
            ),
        )
    except CurrentUserNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Пользователь не найден",
        ) from error
    except InactiveUserError as error:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Пользователь заблокирован или удалён",
        ) from error
