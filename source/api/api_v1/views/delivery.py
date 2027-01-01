from datetime import date, time

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from source.config.settings import settings
from source.repositories.settings import SettingsRepository
from source.schemas.pydantic.constraints import DatabaseId
from source.schemas.pydantic.settings import mobile_home_settings
from source.services.store_routes import store_route
from source.api.dependencies import resolve_current_user, select_store_context
from source.services.order_hours import order_window, requires_slot, slot_in_store_hours, store_schedule
from source.errors.delivery import (
    DeliveryAddressAccessDeniedError,
    DeliveryDateInPastError,
    DeliveryAddressNotFoundError,
    DeliveryDisabledError,
    DeliveryMinOrderAmountError,
    PickupDisabledError,
    PickupPointInactiveError,
    PickupPointNotFoundError,
)
from source.repositories.address import AddressRepository
from source.repositories.delivery_settings import DeliverySettingsRepository
from source.repositories.delivery_time_slot import DeliveryTimeSlotRepository
from source.repositories.delivery_zone import DeliveryZoneRepository
from source.repositories.order import OrderRepository
from source.repositories.pickup_point import PickupPointRepository
from source.schemas.pydantic.delivery import (
    DeliveryCalculateRequest,
    DeliveryCalculateResponse,
    DeliveryOptionsResponse,
    DeliveryTimeSlotsQueryParams,
    DeliveryTimeSlotsResponse,
    PickupPointDetailResponse,
    PickupPointListQueryParams,
    PickupPointListResponse,
    StoreRouteRequest,
    StoreRouteResponse,
)
from source.services.delivery import DeliveryService, DeliveryTimeSlotService, DeliveryZoneService
from source.services.delivery_cache import DeliveryCacheService
from source.services.redis import RedisService
from source.utils.validation import format_pydantic_validation_error

router = APIRouter(tags=["delivery"])


@router.get(
    "/delivery/options",
    response_model=DeliveryOptionsResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_200_OK,
)
@inject
async def get_delivery_options(
    session: FromDishka[AsyncSession] = None,
    redis_service: FromDishka[RedisService] = None,
    delivery_service: FromDishka[DeliveryService] = None,
    delivery_cache_service: FromDishka[DeliveryCacheService] = None,
    delivery_settings_repository: FromDishka[DeliverySettingsRepository] = None,
    pickup_point_repository: FromDishka[PickupPointRepository] = None,
    delivery_time_slot_repository: FromDishka[DeliveryTimeSlotRepository] = None,
) -> DeliveryOptionsResponse:
    try:
        return await delivery_service.get_options(
            session=session,
            redis_service=redis_service,
            delivery_cache_service=delivery_cache_service,
            delivery_settings_repository=delivery_settings_repository,
            pickup_point_repository=pickup_point_repository,
            delivery_time_slot_repository=delivery_time_slot_repository,
        )
    except Exception as error:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Внутренняя ошибка сервера") from error


@router.get(
    "/delivery/pickup-points",
    response_model=PickupPointListResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_200_OK,
)
@inject
async def get_pickup_points(
    city: str | None = Query(default=None, max_length=100),
    only_active: bool = True,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=2**31 - 1),
    session: FromDishka[AsyncSession] = None,
    redis_service: FromDishka[RedisService] = None,
    delivery_service: FromDishka[DeliveryService] = None,
    delivery_cache_service: FromDishka[DeliveryCacheService] = None,
    pickup_point_repository: FromDishka[PickupPointRepository] = None,
) -> PickupPointListResponse:
    try:
        query = PickupPointListQueryParams(
            city=city,
            only_active=only_active,
            limit=limit,
            offset=offset,
        )
        return await delivery_service.get_pickup_points(
            session=session,
            redis_service=redis_service,
            delivery_cache_service=delivery_cache_service,
            pickup_point_repository=pickup_point_repository,
            query=query,
        )
    except ValidationError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=format_pydantic_validation_error(error),
        ) from error
    except Exception as error:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Внутренняя ошибка сервера") from error


@router.get(
    "/delivery/pickup-points/{point_id}",
    response_model=PickupPointDetailResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Точка самовывоза не найдена"}},
)
@inject
async def get_pickup_point(
    point_id: DatabaseId,
    session: FromDishka[AsyncSession] = None,
    redis_service: FromDishka[RedisService] = None,
    delivery_service: FromDishka[DeliveryService] = None,
    delivery_cache_service: FromDishka[DeliveryCacheService] = None,
    pickup_point_repository: FromDishka[PickupPointRepository] = None,
) -> PickupPointDetailResponse:
    if point_id <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Неверный point_id")
    try:
        return await delivery_service.get_pickup_point_by_id(
            session=session,
            redis_service=redis_service,
            delivery_cache_service=delivery_cache_service,
            pickup_point_repository=pickup_point_repository,
            point_id=point_id,
        )
    except (PickupPointNotFoundError, PickupPointInactiveError) as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Точка самовывоза не найдена") from error
    except Exception as error:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Внутренняя ошибка сервера") from error


@router.post("/delivery/pickup-points/{point_id}/route", responses={
    404: {"description": "Магазин или маршрут недоступен"},
    429: {"description": "Слишком много запросов"},
    503: {"description": "Не удалось построить маршрут"},
})
@inject
async def get_store_route(
    point_id: DatabaseId,
    payload: StoreRouteRequest,
    request: Request,
    response: Response,
    session: FromDishka[AsyncSession],
    redis: FromDishka[Redis],
    stores: FromDishka[SettingsRepository],
    points: FromDishka[PickupPointRepository],
) -> StoreRouteResponse:
    response.headers["Cache-Control"] = "no-store"
    destination = await route_destination(point_id, request.client.host if request.client else "unknown",
                                          session, redis, stores, points)
    return await calculate_route(payload, destination)


async def route_destination(
    point_id: int, host: str, session: AsyncSession, redis: Redis,
    stores: SettingsRepository, points: PickupPointRepository,
) -> tuple[float, float]:
    if not settings.delivery_pickup_points.brouter_url:
        raise HTTPException(404, "Построение маршрутов отключено")
    key = f"store-routes:{host}"
    async with redis.pipeline() as pipe:
        pipe.incr(key)
        pipe.expire(key, 60, nx=True)
        count, _ = await pipe.execute()
    if count > 30:
        raise HTTPException(429, "Слишком много запросов. Повторите через минуту")
    home = mobile_home_settings(await stores.get(session=session))
    if not (home.store_map_enabled and home.nearby_stores_enabled and home.store_routes_enabled):
        raise HTTPException(404, "Построение маршрутов отключено")
    point = await points.get_active_by_id(session=session, pickup_point_id=point_id)
    if point is None or point.latitude is None or point.longitude is None:
        raise HTTPException(404, "Магазин недоступен для построения маршрута")
    return float(point.latitude), float(point.longitude)


async def calculate_route(payload: StoreRouteRequest, destination: tuple[float, float]) -> StoreRouteResponse:
    route = await store_route(payload, latitude=destination[0], longitude=destination[1])
    if route is None:
        raise HTTPException(503, "Не удалось построить маршрут. Попробуйте другой способ передвижения")
    return route


async def _checkout_schedule(session, points, store_id):
    if store_id is None:
        return None
    point = await points.get_active_by_id(session=session, pickup_point_id=store_id)
    if point is None:
        raise PickupPointNotFoundError
    defaults = None if point.schedule else await SettingsRepository().get(session=session)
    return store_schedule(point, defaults)


@router.get(
    "/delivery/time-slots",
    dependencies=[Depends(select_store_context)],
    response_model=DeliveryTimeSlotsResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Точка самовывоза не найдена"},
        409: {"description": "Операция недоступна в текущем состоянии"},
    },
)
@inject
async def get_delivery_time_slots(
    date_: date = Query(alias="date"),
    delivery_type: str = Query(...),
    pickup_point_id: DatabaseId | None = Query(default=None, gt=0, le=2**63 - 1),
    address_id: DatabaseId | None = Query(default=None, gt=0, le=2**63 - 1),
    city: str | None = Query(default=None, max_length=100),
    session: FromDishka[AsyncSession] = None,
    redis_service: FromDishka[RedisService] = None,
    delivery_time_slot_service: FromDishka[DeliveryTimeSlotService] = None,
    delivery_cache_service: FromDishka[DeliveryCacheService] = None,
    delivery_settings_repository: FromDishka[DeliverySettingsRepository] = None,
    delivery_time_slot_repository: FromDishka[DeliveryTimeSlotRepository] = None,
    pickup_point_repository: FromDishka[PickupPointRepository] = None,
    order_repository: FromDishka[OrderRepository] = None,
) -> DeliveryTimeSlotsResponse:
    try:
        query = DeliveryTimeSlotsQueryParams(
            date=date_,
            delivery_type=delivery_type,
            pickup_point_id=pickup_point_id,
            address_id=address_id,
            city=city,
        )
        slots = await delivery_time_slot_service.get_available_slots(
            session=session,
            redis_service=redis_service,
            delivery_cache_service=delivery_cache_service,
            delivery_settings_repository=delivery_settings_repository,
            delivery_time_slot_repository=delivery_time_slot_repository,
            pickup_point_repository=pickup_point_repository,
            order_repository=order_repository,
            query=query,
        )
        store_id = pickup_point_id if delivery_type == "pickup" and pickup_point_id else session.info.get("store_id")
        week = await _checkout_schedule(session, pickup_point_repository, store_id)
        # The same cached delivery slots can be shared by stores with different opening hours.
        return slots.model_copy(update={"items": [
            slot for slot in slots.items
            if slot_in_store_hours(week, date_, time.fromisoformat(slot.start_time), time.fromisoformat(slot.end_time))
        ]})
    except ValidationError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=format_pydantic_validation_error(error),
        ) from error
    except DeliveryDateInPastError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="date не должна быть в прошлом") from error
    except PickupPointNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Точка самовывоза не найдена") from error
    except DeliveryDisabledError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Доставка отключена") from error
    except PickupDisabledError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Самовывоз отключён") from error
    except Exception as error:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Внутренняя ошибка сервера") from error


@router.post(
    "/delivery/calculate",
    dependencies=[Depends(select_store_context)],
    response_model=DeliveryCalculateResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Неверные входные данные или сумма меньше минимальной. "
                           "При MIN_ORDER_AMOUNT_NOT_MET поля min_amount и current_amount содержат порог и сумму товаров.",
        },
        status.HTTP_401_UNAUTHORIZED: {"description": "address_id требует авторизации."},
        status.HTTP_403_FORBIDDEN: {"description": "Адрес принадлежит другому пользователю."},
        status.HTTP_404_NOT_FOUND: {"description": "Адрес не найден."},
        status.HTTP_409_CONFLICT: {"description": "Доставка отключена."},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "Внутренняя ошибка сервера."},
    },
)
@inject
async def calculate_delivery(
    body: DeliveryCalculateRequest = Body(...),
    authorization: str | None = Header(default=None),
    session: FromDishka[AsyncSession] = None,
    redis_service: FromDishka[RedisService] = None,
    delivery_service: FromDishka[DeliveryService] = None,
    delivery_zone_service: FromDishka[DeliveryZoneService] = None,
    delivery_cache_service: FromDishka[DeliveryCacheService] = None,
    delivery_settings_repository: FromDishka[DeliverySettingsRepository] = None,
    delivery_zone_repository: FromDishka[DeliveryZoneRepository] = None,
    address_repository: FromDishka[AddressRepository] = None,
    pickup_point_repository: FromDishka[PickupPointRepository] = None,
    slot_repository: FromDishka[DeliveryTimeSlotRepository] = None,
) -> DeliveryCalculateResponse | JSONResponse:
    try:
        data = DeliveryCalculateRequest.model_validate(body)
        current_user = None
        if data.address_id is not None:
            current_user = await resolve_current_user(
                authorization=authorization,
                session=session,
                redis_service=redis_service,
            )
        quote = await delivery_service.calculate(
            session=session,
            redis_service=redis_service,
            delivery_cache_service=delivery_cache_service,
            delivery_settings_repository=delivery_settings_repository,
            delivery_zone_service=delivery_zone_service,
            delivery_zone_repository=delivery_zone_repository,
            address_repository=address_repository,
            pickup_point_repository=pickup_point_repository,
            user_id=current_user.id if current_user is not None else None,
            data=data,
        )
        store_id = data.pickup_point_id if data.delivery_type == "pickup" else session.info.get("store_id")
        if store_id is None or not quote.available:
            return quote
        week = await _checkout_schedule(session, pickup_point_repository, store_id)
        window = order_window(week)
        window.requires_slot = await requires_slot(
            session, delivery_settings_repository, slot_repository, data.delivery_type, store_id,
        )
        return quote.model_copy(update={"order_window": window})
    except ValidationError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=format_pydantic_validation_error(error),
        ) from error
    except DeliveryMinOrderAmountError as error:
        if error.min_amount is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Сумма заказа меньше минимальной для выбранного способа получения",
            ) from error
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "code": "MIN_ORDER_AMOUNT_NOT_MET",
                "detail": f"Минимальная сумма заказа для выбранного способа получения: {error.min_amount}",
                "min_amount": str(error.min_amount),
                "current_amount": str(error.current_amount) if error.current_amount is not None else None,
            },
        )
    except DeliveryAddressAccessDeniedError as error:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Адрес принадлежит другому пользователю") from error
    except DeliveryAddressNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Адрес не найден") from error
    except PickupPointNotFoundError as error:
        raise HTTPException(status_code=404, detail="Пункт самовывоза не найден") from error
    except PickupPointInactiveError as error:
        raise HTTPException(status_code=409, detail="Пункт самовывоза недоступен") from error
    except DeliveryDisabledError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Выбранный способ получения отключён") from error
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Внутренняя ошибка сервера") from error
