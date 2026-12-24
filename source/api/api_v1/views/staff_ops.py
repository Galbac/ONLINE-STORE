import csv
import io
from datetime import datetime, UTC
from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from source.schemas.pydantic.constraints import DatabaseId, PaginationLimit, PaginationPage
from source.api.dependencies import get_current_user, require_permission
from source.common.commiter import Commiter
from source.config.settings import settings
from source.db.models.order import Order
from source.db.models.address import Address
from source.db.models.order_status_history import OrderStatusHistory
from source.db.models.product import Product
from source.db.models.user import User
from source.repositories.address_review import delivery_completed, record_order
from source.repositories.loyalty import LoyaltyRepository
from source.repositories.settings import SettingsRepository
from source.repositories.order import OrderRepository
from source.repositories.order_status_history import OrderStatusHistoryRepository
from source.repositories.notification import NotificationRepository
from source.repositories.push_subscription import PushSubscriptionRepository
from source.schemas.pydantic.order import (
    AdminOrderListItemResponse,
    AdminOrderListResponse,
    AdminOrderStatusResponse,
    CourierOrderAddressResponse,
    CourierOrderListItemResponse,
    CourierOrderListResponse,
)
from source.services.loyalty import LoyaltyService
from source.services.notifications import TelegramNotificationService, customer_notification_enabled
from source.services.web_push import WebPushService
from source.services.order_cache import OrderCacheService
from source.services.admin_order_cache import AdminOrderCacheService
from source.services.profile_cache import ProfileCacheService
from source.services.redis import RedisService
from source.services.stock import StockService

router = APIRouter(prefix="/admin", tags=["admin-operations"])


def _csv_text(value: str | None) -> str:
    if value and (
        value.startswith(("\t", "\r", "\n"))
        or value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
    ):
        return "'" + value
    return value or ""


def _validate_operation(order, user, *, target: str, allowed: set[str]) -> bool:
    assigned_store = getattr(user, "assigned_pickup_point_id", None)
    if assigned_store is not None and order.fulfilling_store_id != assigned_store:
        raise HTTPException(status_code=403, detail="Заказ другого магазина")
    current = "delivering" if order.status == "in_delivery" else order.status
    if target in {"delivering", "delivered"} and order.delivery_type != "delivery":
        raise HTTPException(status_code=409, detail="Заказ предназначен для самовывоза")
    if current == target:
        return False
    if current not in allowed:
        raise HTTPException(status_code=409, detail="Недопустимый переход статуса заказа")
    if target == "delivered" and order.payment_method != "on_delivery" and order.payment_status != "paid":
        raise HTTPException(status_code=409, detail="Онлайн-оплата ещё не подтверждена")
    return True


def _status_response(order) -> AdminOrderStatusResponse:
    return AdminOrderStatusResponse(id=order.id, order_number=order.order_number,
                                    status=order.status, updated_at=order.updated_date)


async def _invalidate_operation_caches(order, redis_service, order_cache_service,
                                       admin_order_cache_service, profile_cache_service) -> None:
    if redis_service is None:
        return
    await order_cache_service.invalidate_order(redis_service=redis_service, user_id=order.user_id, order_id=order.id)
    await admin_order_cache_service.invalidate_order(redis_service=redis_service, order_id=order.id)
    await profile_cache_service.invalidate_orders(redis_service=redis_service, user_id=order.user_id)
    await profile_cache_service.delete_summary(redis_service=redis_service, user_id=order.user_id)


@router.get("/orders/assembly", response_model=AdminOrderListResponse, status_code=status.HTTP_200_OK)
@inject
async def get_orders_for_assembly(
    current_user: User = Depends(require_permission("admin:orders:pick")),
    session: FromDishka[AsyncSession] = None,
    order_repository: FromDishka[OrderRepository] = None,
    page: PaginationPage = 1,
    limit: PaginationLimit = 20,
) -> AdminOrderListResponse:
    conditions = [Order.status.in_(["paid", "confirmed", "assembling"])]
    if getattr(current_user, "assigned_pickup_point_id", None) is not None:
        conditions.append(Order.fulfilling_store_id == current_user.assigned_pickup_point_id)

    total = await session.scalar(select(func.count(Order.id)).where(*conditions)) or 0
    stmt = (
        select(Order)
        .where(*conditions)
        .order_by(Order.created_date.asc(), Order.id.asc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    result = await session.execute(stmt)
    orders = list(result.scalars().all())
    items = [order_repository._build_admin_order_response(o) for o in orders]
    return AdminOrderListResponse(items=items, total=total, page=page, limit=limit, pages=(total + limit - 1) // limit)


@router.post(
    "/orders/{order_id}/start-assembly",
    response_model=AdminOrderStatusResponse,
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Заказ не найден"},
        409: {"description": "Недопустимый переход статуса заказа"},
    },
)
@inject
async def start_order_assembly(
    order_id: DatabaseId,
    current_user: User = Depends(require_permission("admin:orders:pick")),
    session: FromDishka[AsyncSession] = None,
    order_repository: FromDishka[OrderRepository] = None,
    order_status_history_repository: FromDishka[OrderStatusHistoryRepository] = None,
    notification_repository: FromDishka[NotificationRepository] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
    web_push_service: FromDishka[WebPushService] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    order_cache_service: FromDishka[OrderCacheService] = None,
    admin_order_cache_service: FromDishka[AdminOrderCacheService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
) -> AdminOrderStatusResponse:
    order = await order_repository.get_by_id(session=session, order_id=order_id, for_update=True)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")

    if not _validate_operation(order, current_user, target="assembling", allowed={"new", "confirmed", "awaiting_confirmation", "paid"}):
        return _status_response(order)

    old_status = order.status
    order.status = "assembling"
    order.sync_status = "pending_status_update"
    session.add(order)

    await order_status_history_repository.create(
        session=session,
        order_id=order.id,
        old_status=old_status,
        status="assembling",
        comment="Сборщик начал комплектовать заказ",
        changed_by=current_user.id,
    )
    notify_customer = await customer_notification_enabled(session=session, event="order_status")
    if notify_customer and notification_repository is not None:
        await notification_repository.create(session=session, user_id=order.user_id, order_id=getattr(order, "id", None), type="order_status", title=f"Заказ {order.order_number}: сборка началась", message="Собираем ваш заказ.")
    await commiter.commit()
    await _invalidate_operation_caches(order, redis_service, order_cache_service, admin_order_cache_service, profile_cache_service)
    if notify_customer and web_push_service is not None and push_subscription_repository is not None:
        await web_push_service.send_to_user(session=session, push_subscription_repository=push_subscription_repository, user_id=order.user_id, title=f"Заказ {order.order_number}: сборка началась", body="Собираем ваш заказ.", url=f"/profile/orders/{order.id}")
    return AdminOrderStatusResponse(
        id=order.id,
        order_number=order.order_number,
        status=order.status,
        updated_at=order.updated_date,
    )


@router.post(
    "/orders/{order_id}/complete-assembly",
    response_model=AdminOrderStatusResponse,
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Заказ не найден"},
        409: {"description": "Недопустимый переход статуса заказа"},
    },
)
@inject
async def complete_order_assembly(
    order_id: DatabaseId,
    current_user: User = Depends(require_permission("admin:orders:pick")),
    session: FromDishka[AsyncSession] = None,
    order_repository: FromDishka[OrderRepository] = None,
    order_status_history_repository: FromDishka[OrderStatusHistoryRepository] = None,
    notification_repository: FromDishka[NotificationRepository] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
    web_push_service: FromDishka[WebPushService] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    order_cache_service: FromDishka[OrderCacheService] = None,
    admin_order_cache_service: FromDishka[AdminOrderCacheService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
) -> AdminOrderStatusResponse:
    order = await order_repository.get_by_id(session=session, order_id=order_id, for_update=True)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")

    if not _validate_operation(order, current_user, target="assembled", allowed={"assembling"}):
        return _status_response(order)

    old_status = order.status
    order.status = "assembled"
    order.sync_status = "pending_status_update"
    session.add(order)

    await order_status_history_repository.create(
        session=session,
        order_id=order.id,
        old_status=old_status,
        status="assembled",
        comment="Заказ полностью собран и упакован",
        changed_by=current_user.id,
    )
    title = "Заказ готов к самовывозу" if order.delivery_type == "pickup" else "Заказ собран"
    message = f"Заказ {order.order_number} собран." if order.delivery_type != "pickup" else f"Заказ {order.order_number} собран и ждёт вас в пункте выдачи."
    notify_customer = await customer_notification_enabled(session=session, event="order_status")
    if notify_customer and notification_repository is not None:
        await notification_repository.create(session=session, user_id=order.user_id, order_id=getattr(order, "id", None), type="order_status", title=title, message=message)
    await commiter.commit()
    await _invalidate_operation_caches(order, redis_service, order_cache_service, admin_order_cache_service, profile_cache_service)
    if notify_customer and web_push_service is not None and push_subscription_repository is not None:
        await web_push_service.send_to_user(session=session, push_subscription_repository=push_subscription_repository, user_id=order.user_id, title=title, body=message, url=f"/profile/orders/{order.id}")
    return AdminOrderStatusResponse(
        id=order.id,
        order_number=order.order_number,
        status=order.status,
        updated_at=order.updated_date,
    )


@router.get("/orders/courier/queue", response_model=CourierOrderListResponse, status_code=status.HTTP_200_OK)
@inject
async def get_courier_orders_queue(
    current_user: User = Depends(require_permission("admin:orders:deliver")),
    session: FromDishka[AsyncSession] = None,
    order_repository: FromDishka[OrderRepository] = None,
    page: PaginationPage = 1,
    limit: PaginationLimit = 20,
) -> CourierOrderListResponse:
    conditions = [
        Order.delivery_type == "delivery",
        Order.status.in_(["assembled", "delivering", "in_delivery"]),
    ]
    if getattr(current_user, "assigned_pickup_point_id", None) is not None:
        conditions.append(Order.fulfilling_store_id == current_user.assigned_pickup_point_id)

    total = await session.scalar(select(func.count(Order.id)).where(*conditions)) or 0
    stmt = (
        select(Order)
        .where(*conditions)
        .order_by(Order.created_date.asc(), Order.id.asc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    result = await session.execute(stmt)
    orders = list(result.scalars().all())
    address_ids = {order.address_id for order in orders if order.address_id is not None}
    addresses = {}
    if address_ids:
        address_rows = await session.execute(select(Address).where(Address.id.in_(address_ids)))
        addresses = {address.id: address for address in address_rows.scalars().all()}
    items = []
    for order in orders:
        address = addresses.get(order.address_id)
        delivery_address = None
        if address is not None and address.user_id == order.user_id:
            delivery_address = CourierOrderAddressResponse(**{
                field: getattr(address, field, False) if field == "has_photo" else getattr(address, field)
                for field in CourierOrderAddressResponse.model_fields
            })
        items.append(CourierOrderListItemResponse(
            **order_repository._build_admin_order_response(order).model_dump(),
            address=delivery_address, comment=order.comment,
            leave_at_door=bool(order.leave_at_door), dont_ring_doorbell=bool(order.dont_ring_doorbell),
        ))
    return CourierOrderListResponse(items=items, total=total, page=page, limit=limit, pages=(total + limit - 1) // limit)


@router.post(
    "/orders/{order_id}/take-delivery",
    response_model=AdminOrderStatusResponse,
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Заказ не найден"},
        409: {"description": "Недопустимый переход статуса заказа"},
    },
)
@inject
async def take_order_delivery(
    order_id: DatabaseId,
    current_user: User = Depends(require_permission("admin:orders:deliver")),
    session: FromDishka[AsyncSession] = None,
    order_repository: FromDishka[OrderRepository] = None,
    order_status_history_repository: FromDishka[OrderStatusHistoryRepository] = None,
    telegram_service: FromDishka[TelegramNotificationService] = None,
    notification_repository: FromDishka[NotificationRepository] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
    web_push_service: FromDishka[WebPushService] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    order_cache_service: FromDishka[OrderCacheService] = None,
    admin_order_cache_service: FromDishka[AdminOrderCacheService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
) -> AdminOrderStatusResponse:
    order = await order_repository.get_by_id(session=session, order_id=order_id, for_update=True)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")

    if not _validate_operation(order, current_user, target="delivering", allowed={"assembled"}):
        return _status_response(order)

    old_status = order.status
    order.status = "delivering"
    order.sync_status = "pending_status_update"
    session.add(order)

    await order_status_history_repository.create(
        session=session,
        order_id=order.id,
        old_status=old_status,
        status="delivering",
        comment=f"Курьер {current_user.name} забрал заказ в доставку",
        changed_by=current_user.id,
    )
    notify_customer = await customer_notification_enabled(session=session, event="delivery")
    if notify_customer and notification_repository is not None:
        await notification_repository.create(session=session, user_id=order.user_id, order_id=getattr(order, "id", None), type="delivery", title=f"Курьер в пути с заказом {order.order_number}", message=f"Курьер {current_user.name} выехал к вам.")
    await commiter.commit()
    await _invalidate_operation_caches(order, redis_service, order_cache_service, admin_order_cache_service, profile_cache_service)
    if notify_customer and web_push_service is not None and push_subscription_repository is not None:
        await web_push_service.send_to_user(session=session, push_subscription_repository=push_subscription_repository, user_id=order.user_id, title=f"Курьер в пути с заказом {order.order_number}", body=f"Курьер {current_user.name} выехал к вам.", url=f"/profile/orders/{order.id}")

    if notify_customer and telegram_service is not None:
        user = await session.get(User, order.user_id)
        if user and user.telegram_chat_id:
            try:
                await telegram_service.send_message(
                    session=session,
                    chat_id=user.telegram_chat_id,
                    message=f"🚗 Курьер {current_user.name} выехал к вам с заказом #{order.order_number}!",
                )
            except Exception:
                pass

    return AdminOrderStatusResponse(
        id=order.id,
        order_number=order.order_number,
        status=order.status,
        updated_at=order.updated_date,
    )


@router.post(
    "/orders/{order_id}/mark-delivered",
    response_model=AdminOrderStatusResponse,
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Заказ не найден"},
        409: {"description": "Недопустимый переход статуса заказа"},
    },
)
@inject
async def mark_order_delivered(
    order_id: DatabaseId,
    current_user: User = Depends(require_permission("admin:orders:deliver")),
    session: FromDishka[AsyncSession] = None,
    order_repository: FromDishka[OrderRepository] = None,
    order_status_history_repository: FromDishka[OrderStatusHistoryRepository] = None,
    loyalty_repository: FromDishka[LoyaltyRepository] = None,
    loyalty_service: FromDishka[LoyaltyService] = None,
    telegram_service: FromDishka[TelegramNotificationService] = None,
    notification_repository: FromDishka[NotificationRepository] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
    web_push_service: FromDishka[WebPushService] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    order_cache_service: FromDishka[OrderCacheService] = None,
    admin_order_cache_service: FromDishka[AdminOrderCacheService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
    stock_service: FromDishka[StockService] = None,
    settings_repository: FromDishka[SettingsRepository] = None,
) -> AdminOrderStatusResponse:
    order = await order_repository.get_by_id(session=session, order_id=order_id, for_update=True)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")

    if not _validate_operation(order, current_user, target="delivered", allowed={"delivering"}):
        return _status_response(order)

    old_status = order.status
    order.status = "delivered"
    await delivery_completed(session, order)
    order.sync_status = "pending_status_update"
    if order.payment_method == "on_delivery":
        order.payment_status = "paid"
    session.add(order)

    await order_status_history_repository.create(
        session=session,
        order_id=order.id,
        old_status=old_status,
        status="delivered",
        comment=f"Заказ успешно доставлен покупателю курьером {current_user.name}",
        changed_by=current_user.id,
    )

    if stock_service is not None:
        await stock_service.complete_order_reservation(session=session, order=order)

    cashback_amount = await loyalty_service.accrue_order_cashback(
        session=session, loyalty_repository=loyalty_repository, commiter=commiter, order=order,
        settings_repository=settings_repository,
    )
    notify_customer = await customer_notification_enabled(session=session, event="delivery")
    if notify_customer and notification_repository is not None:
        await notification_repository.create(session=session, user_id=order.user_id, order_id=getattr(order, "id", None), type="delivery", title=f"Заказ {order.order_number} доставлен", message=f"Заказ доставлен. Начислено бонусов: {cashback_amount}.")

    await commiter.commit()
    await _invalidate_operation_caches(order, redis_service, order_cache_service, admin_order_cache_service, profile_cache_service)
    if notify_customer and web_push_service is not None and push_subscription_repository is not None:
        await web_push_service.send_to_user(session=session, push_subscription_repository=push_subscription_repository, user_id=order.user_id, title=f"Заказ {order.order_number} доставлен", body=f"Заказ доставлен. Начислено бонусов: {cashback_amount}.", url=f"/profile/orders/{order.id}")

    if notify_customer and telegram_service is not None:
        user = await session.get(User, order.user_id)
        if user and user.telegram_chat_id:
            try:
                await telegram_service.send_message(
                    session=session,
                    chat_id=user.telegram_chat_id,
                    message=f"✅ Заказ #{order.order_number} доставлен! Вам начислено {cashback_amount} бонусов.",
                )
            except Exception:
                pass

    return AdminOrderStatusResponse(
        id=order.id,
        order_number=order.order_number,
        status=order.status,
        updated_at=order.updated_date,
    )


@router.get("/orders/export", response_class=Response, responses={
    200: {"description": "CSV в UTF-8 с BOM, даты по Москве; не более 1000 заказов",
          "content": {"text/csv": {"schema": {"type": "string", "format": "binary"}}}},
})
@inject
async def export_orders_csv(
    current_user: User = Depends(require_permission("admin:orders:read")),
    session: FromDishka[AsyncSession] = None,
) -> Response:
    stmt = select(Order).order_by(desc(Order.created_date)).limit(1000)
    result = await session.execute(stmt)
    orders = list(result.scalars().all())

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";", quoting=csv.QUOTE_ALL)
    writer.writerow([
        "ID", "Номер заказа", "Дата (МСК)", "Статус", "Оплата", "Тип доставки",
        "Сумма", "Клиент", "Телефон", "Email"
    ])
    for o in orders:
        created_date = o.created_date
        if created_date is not None:
            created_date = created_date.astimezone(settings.tz) if created_date.tzinfo else created_date.replace(tzinfo=settings.tz)
        writer.writerow([
            o.id,
            _csv_text(o.order_number),
            created_date.strftime("%Y-%m-%d %H:%M:%S") if created_date else "",
            _csv_text(o.status),
            _csv_text(o.payment_status),
            _csv_text(o.delivery_type),
            str(o.final_price),
            _csv_text(o.customer_name),
            _csv_text(o.customer_phone),
            _csv_text(o.customer_email),
        ])

    csv_data = output.getvalue().encode("utf-8-sig")
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=orders_export.csv"},
    )


@router.get("/products/export", response_class=Response, responses={
    200: {"description": "CSV в UTF-8 с BOM; не более 5000 товаров",
          "content": {"text/csv": {"schema": {"type": "string", "format": "binary"}}}},
})
@inject
async def export_products_csv(
    current_user: User = Depends(require_permission("admin:products:read")),
    session: FromDishka[AsyncSession] = None,
) -> Response:
    stmt = select(Product).where(Product.is_deleted.is_(False)).order_by(Product.name.asc()).limit(5000)
    result = await session.execute(stmt)
    products = list(result.scalars().all())

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";", quoting=csv.QUOTE_ALL)
    writer.writerow([
        "ID", "Название", "Slug", "Цена", "Старая цена", "Остаток", "Ед. изм.",
        "Активен", "1С Код"
    ])
    for p in products:
        writer.writerow([
            p.id,
            _csv_text(p.name),
            _csv_text(p.slug),
            str(p.price),
            str(p.old_price) if p.old_price else "",
            str(p.stock_quantity),
            _csv_text(p.unit),
            "Да" if p.is_active else "Нет",
            _csv_text(p.external_1c_id),
        ])

    csv_data = output.getvalue().encode("utf-8-sig")
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=products_export.csv"},
    )


@router.post("/orders/{order_id}/report-address", status_code=204)
@inject
async def report_address(
    order_id: DatabaseId,
    session: FromDishka[AsyncSession],
    commiter: FromDishka[Commiter],
    order_repository: FromDishka[OrderRepository],
    current_user: User = Depends(require_permission("admin:orders:deliver")),
) -> Response:
    order = await order_repository.get_by_id(session=session, order_id=order_id, for_update=True)
    if not order:
        raise HTTPException(404, "Заказ не найден")
    _validate_operation(order, current_user, target="delivering", allowed={"assembled"})
    if not await record_order(session, order, report=True):
        raise HTTPException(409, "Адрес изменился или требует ручной проверки")
    await commiter.commit()
    return Response(status_code=204)


@router.get("/orders/{order_id}/entrance-photo")
@inject
async def entrance_photo(
    order_id: DatabaseId,
    session: FromDishka[AsyncSession],
    response: Response,
    current_user: User = Depends(require_permission("admin:orders:deliver")),
) -> dict[str, str]:
    import base64
    stmt = select(Address.entrance_photo).join(Order, Order.address_id == Address.id).where(
        Order.id == order_id, Order.user_id == Address.user_id, Order.delivery_type == "delivery",
        Order.status.in_(["assembled", "delivering", "in_delivery"]), Address.is_deleted.is_(False),
        Address.updated_date <= Order.created_date)
    if current_user.assigned_pickup_point_id is not None:
        stmt = stmt.where(Order.fulfilling_store_id == current_user.assigned_pickup_point_id)
    photo = await session.scalar(stmt)
    if not photo:
        raise HTTPException(404, "Фото недоступно")
    response.headers["Cache-Control"] = "private, no-store"
    return {"jpeg": base64.b64encode(photo).decode("ascii")}
