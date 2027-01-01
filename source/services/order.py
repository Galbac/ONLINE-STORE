import logging
from collections import Counter
from decimal import Decimal
from datetime import datetime

logger = logging.getLogger(__name__)

from source.utils.schedule import preorder_label
from source.errors.auth import OrderDeliveryPriceChangedError, OrderPriceChangedError
from source.utils.money import validate_calculated_amount
from source.services import tbank
from source.services.order_hours import order_window, requires_slot, slot_in_store_hours, store_schedule, validate_preorder
from source.services.store_catalog import StoreCatalogService
from source.repositories.discount import DiscountRepository
from source.repositories.loyalty import LoyaltyRepository
from source.repositories.refund import RefundRepository
from source.services.delivery_cache import DeliveryCacheService
from source.services.notification_cache import NotificationCacheService
from source.services.notifications import customer_notification_enabled, record_order_cancellation, send_cancellation_after_commit
from source.errors.notification import NotificationTelegramDisabledError
from source.config.settings import settings
from source.errors.auth import (
    CartEmptyError,
    CartPromoCodeExpiredError,
    CartPromoCodeInactiveError,
    CartPromoCodeLimitExceededError,
    CartPromoCodeMinAmountError,
    CartPromoCodeNotApplicableError,
    InactiveUserError,
    OrderAddressAccessDeniedError,
    OrderAddressNotFoundError,
    OrderCartItemsChangedError,
    OrderCartNotFoundError,
    OrderAccessDeniedError,
    OrderAlreadyCancelledError,
    OrderCancellationNotAllowedError,
    OrderNotFoundError,
    OrderPaidCancellationRequiresManagerError,
    OrderActivePaymentCancellationError,
    OrderPickupPointInactiveError,
    OrderPickupPointNotFoundError,
    OrderPromoCodeInvalidError,
    OrderUnavailableItemsError,
    OrderItemsNotFoundError,
    RepeatOrderUnavailableError,
    OrderPaymentMethodNotOnlineError,
    OrderMaintenanceError,
    OrderPaymentMethodUnavailableError,
    OrderLoyaltyProgramDisabledError,
    OrderLoyaltyBalanceChangedError,
    OrderAlreadyPaidError,
    OrderPaymentStatusNotAllowedError,
    PhoneVerificationRequiredError,
)
from source.db.models.choises.enum import UserRole
from source.errors.delivery import (
    DeliveryMinOrderAmountError,
    DeliveryTimeSlotUnavailableError,
    DeliveryUnavailableError,
)
from source.schemas.pydantic.delivery import DeliveryCalculateRequest
from source.schemas.pydantic.order import (
    OrderAddressResponse,
    OrderCancelRequest,
    OrderCancelResponse,
    OrderCreateResponse,
    OrderDetailResponse,
    OrderItemResponse,
    OrderMyListQueryParams,
    OrderMyListResponse,
    OrderPaymentResponse,
    OrderPickupPointResponse,
    OrderShortStatusResponse,
    OrderStatusResponse,
    RepeatOrderRequest,
    RepeatOrderResponse,
    RepeatOrderWarningResponse,
)
from source.db.models.choises.enum import UserRole
from source.utils.query_hash import build_query_hash
from source.utils.order import (
    RESERVED_PAYMENT_STATUSES,
    build_order_next_action,
    can_cancel_order_payment,
    can_confirm_order_payment,
    calculate_order_totals,
    generate_order_number,
    get_order_status_label,
    get_payment_status_label,
    is_order_cancel_allowed,
    verified_customer_email,
)
from source.utils.cart import repeat_quantity_change, validate_product_quantity


class OrderService:
    def validate_order_for_payment(self, *, order, user) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if order.user_id != user.id:
            raise OrderAccessDeniedError
        if order.payment_method not in {"online", "sbp"}:
            raise OrderPaymentMethodNotOnlineError
        if order.payment_status in {"paid", "refunded", "partial_refunded"}:
            raise OrderAlreadyPaidError
        if order.status not in {"pending_payment", "new"}:
            raise OrderPaymentStatusNotAllowedError

    async def repeat_order(
        self,
        *,
        session,
        redis_service,
        user,
        order_id: int,
        data: RepeatOrderRequest,
        order_repository,
        order_item_repository,
        product_repository,
        cart_repository,
        cart_item_repository,
        promo_code_repository,
        cart_service,
        cart_cache_service,
        cart_calculator_service,
    ) -> RepeatOrderResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        order = await order_repository.get_by_id(session=session, order_id=order_id)
        if order is None:
            raise OrderNotFoundError
        if order.user_id != user.id:
            raise OrderAccessDeniedError

        order_items = await order_item_repository.get_by_order_id(session=session, order_id=order.id)
        if not order_items:
            raise OrderItemsNotFoundError

        cart = await cart_service.get_or_create_cart(
            session=session,
            cart_repository=cart_repository,
            user_id=user.id,
        )
        if data.replace_cart:
            await cart_service.clear_cart(
                session=session,
                cart_item_repository=cart_item_repository,
                cart=cart,
            )
            await cart_repository.clear_promo_code(session=session, cart=cart)

        current_cart_items = await cart_item_repository.get_by_cart_id(session=session, cart_id=cart.id)
        current_cart_quantities = {item.product_id: item.quantity for item in current_cart_items}
        products = await product_repository.get_by_ids(
            session=session,
            product_ids=[item.product_id for item in order_items],
        )
        products = await StoreCatalogService().scope_products(
            session=session, products=products,
            store_id=session.info.get("store_id") or getattr(cart, "store_id", None),
        )
        products_by_id = {product.id: product for product in products}
        warnings: list[RepeatOrderWarningResponse] = []
        additions: dict[int, Decimal] = {}

        for order_item in order_items:
            product = products_by_id.get(order_item.product_id)
            if product is None:
                warnings.append(
                    RepeatOrderWarningResponse(
                        product_id=order_item.product_id,
                        product_name=order_item.product_name,
                        reason="Товар больше не найден",
                    ),
                )
                continue
            if not product.is_active or product.is_deleted or not product.is_available:
                warnings.append(
                    RepeatOrderWarningResponse(
                        product_id=product.id,
                        product_name=product.name,
                        reason="Товар сейчас недоступен",
                    ),
                )
                continue

            current_quantity = current_cart_quantities.get(product.id, Decimal("0"))
            target_quantity = validate_product_quantity(
                quantity=current_quantity + order_item.quantity,
                available_quantity=product.stock_quantity,
                quantity_step=product.quantity_step,
                min_quantity=product.min_quantity,
            )
            quantity_to_add = max(Decimal("0"), target_quantity - current_quantity)
            if product.product_type == "piece":
                quantity_to_add = quantity_to_add.to_integral_value()
            if quantity_to_add < order_item.quantity:
                if not settings.orders.repeat_add_available_partial_quantity:
                    quantity_to_add = Decimal("0")
                reason, unit = repeat_quantity_change(
                    product=product, requested_total=current_quantity + order_item.quantity, added=quantity_to_add,
                )
                warnings.append(
                    RepeatOrderWarningResponse(
                        product_id=product.id,
                        product_name=product.name,
                        reason=reason,
                        unit=unit,
                        requested_quantity=order_item.quantity,
                        added_quantity=quantity_to_add,
                    ),
                )
                if quantity_to_add <= 0:
                    continue

            additions[product.id] = additions.get(product.id, Decimal("0")) + quantity_to_add
            current_cart_quantities[product.id] = current_quantity + quantity_to_add

        if not additions:
            raise RepeatOrderUnavailableError

        await cart_item_repository.add_many(
            session=session, cart_id=cart.id, current_items=current_cart_items,
            additions=[(products_by_id[key], quantity) for key, quantity in additions.items()],
        )
        cart_response = await cart_service.recalculate_current_cart(
            session=session,
            cart_item_repository=cart_item_repository,
            product_repository=product_repository,
            promo_code_repository=promo_code_repository,
            cart_calculator_service=cart_calculator_service,
            cart=cart,
        )
        await cart_cache_service.invalidate_cart(redis_service=redis_service, user_id=user.id)
        return RepeatOrderResponse(
            message="Товары из заказа добавлены в корзину",
            cart=cart_response,
            warnings=warnings,
        )

    async def get_order_status(
        self,
        *,
        session,
        redis_service,
        user,
        order_id: int,
        order_repository,
        order_cache_service,
    ) -> OrderStatusResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        cached_status = await order_cache_service.get_status(
            redis_service=redis_service,
            user_id=user.id,
            order_id=order_id,
        )
        if cached_status is not None:
            return cached_status

        order = await order_repository.get_status_by_id(session=session, order_id=order_id)
        if order is None:
            raise OrderNotFoundError
        if order.user_id != user.id:
            raise OrderAccessDeniedError

        response = OrderStatusResponse(
            id=order.id,
            order_number=order.order_number,
            status=order.status,
            status_label=get_order_status_label(order.status),
            payment_status=order.payment_status,
            payment_status_label=get_payment_status_label(order.payment_status),
            delivery_type=order.delivery_type,
            next_action=build_order_next_action(status=order.status, payment_status=order.payment_status),
            updated_at=order.updated_date,
        )
        await order_cache_service.set_status(
            redis_service=redis_service,
            user_id=user.id,
            order_id=order.id,
            response=response,
            ttl_seconds=settings.order_status.cache_ttl_seconds,
        )
        return response

    async def cancel_order(
        self,
        *,
        session,
        commiter,
        redis_service,
        user,
        order_id: int,
        data: OrderCancelRequest,
        order_repository,
        order_status_history_repository,
        order_item_repository,
        product_repository,
        promo_code_usage_repository,
        payment_repository,
        stock_service,
        promo_code_service,
        payment_service,
        order_cache_service,
        profile_cache_service,
        product_cache_service,
        cart_cache_service,
        one_c_integration_service,
        notification_service,
        email_service,
        telegram_service,
        notification_repository=None,
        web_push_service=None,
        push_subscription_repository=None,
        loyalty_service=None,
        loyalty_repository=None,
    ) -> OrderCancelResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        order = await order_repository.get_by_id(session=session, order_id=order_id, for_update=True)
        if order is None:
            raise OrderNotFoundError
        if order.user_id != user.id:
            raise OrderAccessDeniedError
        if order.status == "cancelled":
            raise OrderAlreadyCancelledError
        if not is_order_cancel_allowed(status=order.status, allowed_statuses=settings.orders.cancel_allowed_statuses):
            raise OrderCancellationNotAllowedError

        payment = await payment_repository.get_by_order_id(session=session, order_id=order.id)
        if (
            payment is not None and getattr(payment, "status", None) in {"pending", "waiting_for_capture", "authorized"}
        ) or order.payment_status in {"waiting_for_capture", "authorized"}:
            raise OrderActivePaymentCancellationError
        requires_refund = order.payment_status in {"paid", "partial_refunded"}
        if requires_refund and (
            not settings.payments.auto_refund_enabled
            or order.payment_method not in {"online", "sbp"}
            or payment is None
            or payment.provider == "robokassa"
        ):
            raise OrderPaidCancellationRequiresManagerError

        order_items = await order_item_repository.get_by_order_id(session=session, order_id=order.id)
        products = await product_repository.get_by_ids(
            session=session,
            product_ids=[item.product_id for item in order_items],
            for_update=True,
        )
        products_by_id = {product.id: product for product in products}

        old_status = order.status
        try:
            await order_repository.update_status(session=session, order=order, status="cancelled")
            order.cancel_reason = data.reason
            order.cancelled_at = datetime.now(settings.tz)
            order.cancelled_by = "customer"
            order.cancelled_by_user_id = user.id
            released_products = await stock_service.release_reserved_items(
                store_id=getattr(order, "fulfilling_store_id", None),
                product_repository=product_repository,
                session=session,
                products_by_id=products_by_id,
                order_items=order_items,
            )
            await promo_code_service.cancel_usage(
                promo_code_usage_repository=promo_code_usage_repository,
                session=session,
                order_id=order.id,
            )
            if loyalty_service is not None and loyalty_repository is not None:
                await loyalty_service.restore_cancelled_order_points(
                    session=session, loyalty_repository=loyalty_repository, order=order,
                )
            if requires_refund:
                await payment_service.create_refund_request(order=order, session=session, payment=payment)
            await one_c_integration_service.mark_order_cancel_pending_sync(order=order)
            await order_status_history_repository.create(
                session=session,
                order_id=order.id,
                old_status=old_status,
                status="cancelled",
                comment=data.reason,
                changed_by=user.id,
            )
            notice = await record_order_cancellation(
                session=session, order=order, notification_repository=notification_repository,
            )
            await commiter.commit()
        except Exception:
            await commiter.rollback()
            raise

        await order_cache_service.invalidate_order(
            redis_service=redis_service,
            user_id=user.id,
            order_id=order.id,
        )
        if getattr(order, "delivery_time_slot_id", None) is not None:
            await DeliveryCacheService().invalidate_time_slots(redis_service=redis_service)
        await profile_cache_service.invalidate_orders(redis_service=redis_service, user_id=user.id)
        await profile_cache_service.delete_summary(redis_service=redis_service, user_id=user.id)
        await product_cache_service.invalidate_by_stock_changes(redis_service=redis_service, products=released_products)
        await cart_cache_service.invalidate_summary(redis_service=redis_service, user_id=user.id)
        await send_cancellation_after_commit(
            notification_service=notification_service,
            email_service=email_service,
            telegram_service=telegram_service,
            order=order,
            session=session,
            notice=notice,
            web_push_service=web_push_service,
            push_subscription_repository=push_subscription_repository,
        )
        return OrderCancelResponse(
            message="Заказ отменён",
            order=OrderShortStatusResponse(
                id=order.id,
                order_number=order.order_number,
                status=order.status,
                payment_status=order.payment_status,
                cancel_reason=order.cancel_reason,
                cancelled_at=order.cancelled_at,
            ),
        )

    async def get_order_detail(
        self,
        *,
        session,
        redis_service,
        user,
        order_id: int,
        order_repository,
        order_item_repository,
        address_repository,
        pickup_point_repository,
        payment_repository,
        order_cache_service,
        delivery_time_slot_repository,
        product_repository=None,
    ) -> OrderDetailResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        cached_order = await order_cache_service.get_detail(
            redis_service=redis_service,
            user_id=user.id,
            order_id=order_id,
        )
        if (
            cached_order is not None
            and cached_order.payment_status not in RESERVED_PAYMENT_STATUSES
            and not (cached_order.payment and cached_order.payment.provider == "tbank" and cached_order.payment.status == "pending")
            and {"delivery_date", "delivery_time_slot_label", "points_spent"}.issubset(cached_order.model_fields_set)
            and (cached_order.pickup_point is None or {"city", "address"}.issubset(cached_order.pickup_point.model_fields_set))
            and (cached_order.address is None or {"building", "entrance", "floor", "intercom"}.issubset(cached_order.address.model_fields_set))
        ):
            return cached_order

        order = await order_repository.get_by_id(session=session, order_id=order_id)
        if order is None:
            raise OrderNotFoundError
        if order.user_id != user.id:
            raise OrderAccessDeniedError

        order_items = await order_item_repository.get_by_order_id(session=session, order_id=order.id)
        products_map = {}
        if product_repository is not None and order_items:
            product_ids = [item.product_id for item in order_items]
            products = await product_repository.get_by_ids(session=session, product_ids=product_ids)
            products_map = {p.id: p for p in products}

        address = None
        pickup_point = None
        if order.delivery_type == "delivery" and order.address_id is not None:
            stored_address = await address_repository.get_by_id(session=session, address_id=order.address_id)
            if stored_address is not None:
                address = OrderAddressResponse(
                    id=stored_address.id,
                    city=stored_address.city,
                    street=stored_address.street,
                    house=stored_address.house,
                    apartment=stored_address.apartment,
                    building=getattr(stored_address, "building", None),
                    entrance=getattr(stored_address, "entrance", None),
                    floor=getattr(stored_address, "floor", None),
                    intercom=getattr(stored_address, "intercom", None),
                    comment=stored_address.comment,
                )
        elif order.delivery_type == "pickup" and order.pickup_point_id is not None:
            stored_pickup_point = await pickup_point_repository.get_by_id(
                session=session,
                pickup_point_id=order.pickup_point_id,
            )
            if stored_pickup_point is not None:
                pickup_point = OrderPickupPointResponse(
                    id=stored_pickup_point.id,
                    name=stored_pickup_point.name,
                    city=stored_pickup_point.city,
                    address=stored_pickup_point.address,
                )

        payment_record = await payment_repository.get_by_order_id(session=session, order_id=order.id)
        payment = None
        if payment_record is not None:
            provider = getattr(payment_record, "provider", None)
            payment = OrderPaymentResponse(
                provider=provider,
                refunds=await RefundRepository().history(session=session, payment_id=payment_record.id)
                if getattr(payment_record, "refund_status", None) else [],
                id=payment_record.id,
                amount=payment_record.amount,
                status=payment_record.status,
                payment_url=tbank.pending_url(payment_record),
                can_cancel=can_cancel_order_payment(order=order, payment=payment_record),
                can_confirm=can_confirm_order_payment(
                    order=order, payment=payment_record, capture_mode=settings.payments.capture_mode,
                ),
            )

        slot_id = getattr(order, "delivery_time_slot_id", None)
        slot = await delivery_time_slot_repository.get_by_id(session=session, slot_id=slot_id) if slot_id is not None else None
        slot_label = (slot.label or f"{slot.start_time:%H:%M}–{slot.end_time:%H:%M}") if slot is not None else preorder_label(order)
        response = OrderDetailResponse(
            id=order.id,
            order_number=order.order_number,
            status=order.status,
            payment_method=order.payment_method,
            payment_status=order.payment_status,
            delivery_type=order.delivery_type,
            delivery_date=getattr(order, "delivery_date", None),
            delivery_time_slot_id=slot_id,
            delivery_time_slot_label=slot_label,
            customer_name=order.customer_name,
            customer_phone=order.customer_phone,
            customer_email=order.customer_email,
            address=address,
            pickup_point=pickup_point,
            payment=payment,
            items=[
                OrderItemResponse(
                    id=item.id,
                    product_id=item.product_id,
                    product_name=item.product_name,
                    product_slug=item.product_slug,
                    preview_image_url=getattr(products_map.get(item.product_id), "preview_image_url", None),
                    quantity=item.quantity,
                    unit=item.unit,
                    product_type=item.product_type,
                    price=item.price,
                    old_price=item.old_price,
                    discount_amount=item.discount_amount,
                    total_price=item.total_price,
                    final_price=item.final_price,
                )
                for item in order_items
            ],
            subtotal=order.subtotal,
            discount_amount=order.discount_amount,
            promo_discount_amount=order.promo_discount_amount,
            points_spent=await LoyaltyRepository.get_order_points_spent(session=session, order=order),
            delivery_price=order.delivery_price,
            final_price=order.final_price,
            comment=order.comment,
            created_at=order.created_date,
            updated_at=order.updated_date,
        )
        await order_cache_service.set_detail(
            redis_service=redis_service,
            user_id=user.id,
            order_id=order.id,
            response=response,
            ttl_seconds=settings.order_detail.cache_ttl_seconds,
        )
        return response

    async def get_my_orders(
        self,
        *,
        session,
        redis_service,
        user,
        query: OrderMyListQueryParams,
        order_repository,
        order_cache_service,
    ) -> OrderMyListResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        query_hash = build_query_hash(query.model_dump())
        cached_orders = await order_cache_service.get_my_orders(
            redis_service=redis_service,
            user_id=user.id,
            query_hash=query_hash,
        )
        if cached_orders is not None and all("preview_images" in item.model_fields_set for item in cached_orders.items):
            return cached_orders

        items = await order_repository.get_by_user_id(
            session=session,
            user_id=user.id,
            query=query,
        )
        total = await order_repository.count_by_user_id(
            session=session,
            user_id=user.id,
            query=query,
        )
        pages = (total + query.limit - 1) // query.limit if total else 0
        response = OrderMyListResponse(
            items=items,
            total=total,
            page=query.page,
            limit=query.limit,
            pages=pages,
        )
        await order_cache_service.set_my_orders(
            redis_service=redis_service,
            user_id=user.id,
            query_hash=query_hash,
            response=response,
            ttl_seconds=settings.orders_my.cache_ttl_seconds,
        )
        return response

    async def create_order(
        self,
        *,
        session,
        commiter,
        redis_service,
        user,
        data,
        cart_repository,
        cart_item_repository,
        product_repository,
        address_repository,
        pickup_point_repository,
        promo_code_repository,
        promo_code_usage_repository,
        order_repository,
        order_item_repository,
        payment_repository,
        cart_calculator_service,
        stock_service,
        promo_code_service,
        delivery_service,
        delivery_settings_repository,
        settings_repository,
        delivery_zone_repository,
        delivery_zone_service,
        payment_service,
        cart_cache_service,
        order_cache_service,
        profile_cache_service,
        product_cache_service,
        one_c_integration_service,
        notification_service,
        email_service,
        telegram_service,
        notification_repository=None,
        web_push_service=None,
        push_subscription_repository=None,
        delivery_cache_service=None,
        delivery_time_slot_service=None,
        delivery_time_slot_repository=None,
        loyalty_service=None,
        loyalty_repository=None,
        user_ip: str | None = None,
        user_agent: str | None = None,
        accepted_terms_version: str | None = None,
        accepted_at: datetime | None = None,
        idempotency_key: str | None = None,
        request_hash: str | None = None,
    ) -> OrderCreateResponse:
        await session.refresh(user, with_for_update=True)
        if not user.is_active or user.is_deleted or getattr(user, "is_blocked", False):
            raise InactiveUserError

        store_settings, _ = await settings_repository.get_or_create_default(session=session)
        if store_settings.maintenance_mode:
            raise OrderMaintenanceError
        if data.use_points > 0 and not getattr(store_settings, "loyalty_program_enabled", True):
            raise OrderLoyaltyProgramDisabledError
        if (
            data.payment_method in {"online", "sbp"} and not store_settings.online_payment_enabled
        ) or (
            data.payment_method == "on_delivery" and not store_settings.pay_on_delivery_enabled
        ):
            raise OrderPaymentMethodUnavailableError

        if (
            data.payment_method == "on_delivery"
            and not getattr(user, "is_phone_verified", False)
            and getattr(user, "role", UserRole.CUSTOMER) == UserRole.CUSTOMER
        ):
            raise PhoneVerificationRequiredError

        cart = await cart_repository.get_by_user_id(session=session, user_id=user.id, for_update=True)
        if cart is None:
            raise OrderCartNotFoundError

        cart_items = await cart_item_repository.get_by_cart_id(session=session, cart_id=cart.id)
        if not cart_items:
            raise CartEmptyError
        if data.expected_items is not None:
            expected = Counter((item.product_id, item.quantity) for item in data.expected_items)
            actual = Counter((item.product_id, item.quantity) for item in cart_items)
            if actual != expected:
                raise OrderCartItemsChangedError

        products = await product_repository.get_by_ids(
            session=session,
            product_ids=[item.product_id for item in cart_items],
            for_update=True,
        )
        products_by_id = {product.id: product for product in products}

        address = time_slot = None
        address_id = None
        pickup_point_id = None
        fulfilling_store_id = session.info.get("store_id") or getattr(cart, "store_id", None)
        if data.delivery_type == "delivery":
            address = await address_repository.get_by_id(session=session, address_id=data.address_id)
            if address is None or address.is_deleted:
                raise OrderAddressNotFoundError
            if address.user_id != user.id:
                raise OrderAddressAccessDeniedError
            address_id = address.id
            if getattr(data, "pickup_point_id", None) is not None:
                fulfilling_store_id = data.pickup_point_id
        else:
            pickup_point = await pickup_point_repository.get_by_id(
                session=session,
                pickup_point_id=data.pickup_point_id,
            )
            if pickup_point is None:
                raise OrderPickupPointNotFoundError
            if not pickup_point.is_active:
                raise OrderPickupPointInactiveError
            pickup_point_id = pickup_point.id
            fulfilling_store_id = pickup_point.id

        if fulfilling_store_id is None:
            fulfilling_store_id = getattr(user, "assigned_pickup_point_id", None)
        if fulfilling_store_id is None:
            raise OrderPickupPointNotFoundError
        if (
            data.payment_method in {"online", "sbp"}
            and (getattr(store_settings, "payment_provider", None) or settings.payments.provider) == "tbank"
            and not tbank.available_for_store(fulfilling_store_id)
        ):
            raise OrderPaymentMethodUnavailableError
        fulfillment_point = await pickup_point_repository.get_by_id(
            session=session, pickup_point_id=fulfilling_store_id,
        )
        if fulfillment_point is None or getattr(fulfillment_point, "is_deleted", False):
            raise OrderPickupPointNotFoundError
        if not fulfillment_point.is_active:
            raise OrderPickupPointInactiveError
        if cart.store_id != fulfilling_store_id:
            raise OrderPriceChangedError
        week = store_schedule(fulfillment_point, store_settings)
        window = order_window(week)
        if not window.is_open and window.opens_at:
            window.requires_slot = await requires_slot(
                session, delivery_settings_repository, delivery_time_slot_repository, data.delivery_type, fulfilling_store_id,
            )
        validate_preorder(window, data)
        preorder_at = window.opens_at if data.delivery_time_slot_id is None else None

        original_products_by_id = products_by_id
        scoped_products = await StoreCatalogService().scope_products(
            session=session, products=products, store_id=fulfilling_store_id, for_update=True,
        )
        products_by_id = {product.id: product for product in scoped_products}
        unavailable_items = stock_service.validate_order_items(cart_items=cart_items, products_by_id=products_by_id)
        if unavailable_items:
            raise OrderUnavailableItemsError(unavailable_items)

        if settings.one_c.checkout_validation_enabled:
            await one_c_integration_service.validate_checkout(
                cart_items=cart_items, products_by_id=products_by_id,
                warehouse_external_1c_id=fulfillment_point.external_1c_id,
            )

        if data.delivery_time_slot_id is not None:
            if data.delivery_date is None or delivery_time_slot_service is None or delivery_time_slot_repository is None:
                raise DeliveryTimeSlotUnavailableError
            current_settings = await delivery_settings_repository.get_settings(session=session)
            if current_settings is not None and not current_settings.has_time_slots:
                raise DeliveryTimeSlotUnavailableError
            time_slot = await delivery_time_slot_repository.get_by_id(
                session=session,
                slot_id=data.delivery_time_slot_id,
                for_update=True,
            )
            if (
                time_slot is None
                or not delivery_time_slot_service.is_slot_available_on_date(
                    slot=time_slot, date_=data.delivery_date,
                    lead_minutes=getattr(current_settings, "slot_lead_minutes", 45),
                )
                or time_slot.delivery_type != data.delivery_type
                or not slot_in_store_hours(week, data.delivery_date, time_slot.start_time, time_slot.end_time)
                or (data.delivery_type == "delivery" and time_slot.pickup_point_id is not None)
                or (
                    data.delivery_type == "pickup"
                    and time_slot.pickup_point_id not in {None, pickup_point_id}
                )
            ):
                raise DeliveryTimeSlotUnavailableError
            has_capacity = await delivery_time_slot_service.check_slot_capacity(
                session=session,
                order_repository=order_repository,
                delivery_date=data.delivery_date,
                delivery_type=data.delivery_type,
                delivery_time_slot_id=data.delivery_time_slot_id,
                orders_limit=time_slot.orders_limit,
                pickup_point_id=pickup_point_id,
            )
            if not has_capacity:
                raise DeliveryTimeSlotUnavailableError

        promo_code = None
        promo_discount_amount = Decimal("0")
        cart_discounts = await DiscountRepository().get_cart_discounts(session=session)
        preliminary_cart = cart_calculator_service.calculate(
            cart_discounts=cart_discounts,
            cart_id=cart.id,
            cart_items=cart_items,
            products_by_id=products_by_id,
        )
        if cart.promo_code_id is not None:
            if not getattr(store_settings, "promo_codes_enabled", True):
                raise OrderPromoCodeInvalidError
            promo_code = await promo_code_repository.get_by_id(session=session, promo_code_id=cart.promo_code_id, for_update=True)
            if promo_code is None:
                raise OrderPromoCodeInvalidError
            total_usage_count = await promo_code_usage_repository.count_by_code(
                session=session,
                promo_code_id=promo_code.id,
            )
            user_usage_count = await promo_code_usage_repository.count_by_user_and_code(
                session=session,
                user_id=user.id,
                promo_code_id=promo_code.id,
            )
            try:
                promo_code_service.validate_for_order(
                    promo_code=promo_code,
                    cart=cart,
                    cart_items=cart_items,
                    products_by_id=products_by_id,
                    subtotal=preliminary_cart.final_price,
                    discount_amount=preliminary_cart.discount_amount,
                    total_usage_count=total_usage_count,
                    user_usage_count=user_usage_count,
                )
            except (
                CartPromoCodeInactiveError,
                CartPromoCodeExpiredError,
                CartPromoCodeLimitExceededError,
                CartPromoCodeMinAmountError,
                CartPromoCodeNotApplicableError,
            ) as error:
                raise OrderPromoCodeInvalidError from error
            promo_discount_amount = promo_code_service.calculate_discount(
                promo_code=promo_code,
                amount=preliminary_cart.subtotal - preliminary_cart.discount_amount,
            )

        cart_snapshot = cart_calculator_service.calculate(
            cart_discounts=cart_discounts,
            cart_id=cart.id,
            cart_items=cart_items,
            products_by_id=products_by_id,
            promo_code=promo_code,
            promo_discount_amount=promo_discount_amount,
        )
        for item in cart_snapshot.items:
            for amount in (item.total_price, item.final_price, item.discount_amount):
                validate_calculated_amount(amount)
        if data.expected_cart_total is not None and cart_snapshot.final_price != data.expected_cart_total:
            raise OrderPriceChangedError

        delivery_calculation = await delivery_service.calculate(
            session=session,
            redis_service=redis_service,
            delivery_cache_service=delivery_cache_service,
            delivery_settings_repository=delivery_settings_repository,
            delivery_zone_repository=delivery_zone_repository,
            delivery_zone_service=delivery_zone_service,
            address_repository=address_repository,
            pickup_point_repository=pickup_point_repository,
            user_id=user.id,
            data=DeliveryCalculateRequest(
                delivery_type=data.delivery_type,
                address_id=address_id,
                pickup_point_id=pickup_point_id,
                order_amount=cart_snapshot.final_price,
            ),
        )
        if not delivery_calculation.available or delivery_calculation.delivery_price is None:
            raise DeliveryUnavailableError
        minimum = delivery_calculation.min_order_amount or Decimal("0")
        if cart_snapshot.final_price < minimum:
            raise DeliveryMinOrderAmountError(min_amount=minimum, current_amount=cart_snapshot.final_price)
        delivery_price = delivery_calculation.delivery_price
        if data.expected_delivery_price is not None and data.expected_delivery_price != delivery_price:
            raise OrderDeliveryPriceChangedError
        final_price = calculate_order_totals(
            subtotal=cart_snapshot.subtotal,
            discount_amount=cart_snapshot.discount_amount,
            promo_discount_amount=cart_snapshot.promo_discount_amount,
            delivery_price=delivery_price,
        )

        items_subtotal_after_promos = cart_snapshot.subtotal - cart_snapshot.discount_amount - cart_snapshot.promo_discount_amount
        if items_subtotal_after_promos < Decimal("0"):
            items_subtotal_after_promos = Decimal("0")


        # Older app versions omit this field. Preserve an explicit opt-out from checkout.
        customer_email = data.customer_email
        if "customer_email" not in data.model_fields_set:
            customer_email = verified_customer_email(user, data.customer_phone)

        try:
            order = await order_repository.create(
                session=session,
                user_id=user.id,
                address_id=address_id,
                pickup_point_id=pickup_point_id,
                delivery_zone_id=delivery_calculation.zone.id if delivery_calculation.zone else None,
                fulfilling_store_id=fulfilling_store_id,
                order_number="TEMP",
                status=settings.orders.online_payment_status if data.payment_method in {"online", "sbp"} else settings.orders.default_status,
                payment_method=data.payment_method,
                payment_status="unpaid",
                delivery_type=data.delivery_type,
                preorder_at=preorder_at,
                delivery_date=preorder_at.date() if preorder_at else data.delivery_date,
                delivery_time_slot_id=data.delivery_time_slot_id,
                delivery_price=delivery_price,
                subtotal=cart_snapshot.subtotal,
                discount_amount=cart_snapshot.discount_amount,
                promo_discount_amount=cart_snapshot.promo_discount_amount,
                final_price=final_price,
                customer_name=data.customer_name,
                customer_phone=data.customer_phone,
                customer_email=customer_email,
                comment=data.comment,
                leave_at_door=getattr(data, "leave_at_door", False),
                dont_ring_doorbell=getattr(data, "dont_ring_doorbell", False),
                substitution_policy=getattr(data, "substitution_policy", "call"),
                sync_status="pending",
                items_count=len(cart_items),
                user_ip=user_ip,
                user_agent=user_agent,
                accepted_terms_version=accepted_terms_version or "1.0",
                accepted_at=accepted_at or datetime.now(settings.tz),
            )
            order.idempotency_key = idempotency_key
            order.request_hash = request_hash
            order.order_number = generate_order_number(prefix=settings.orders.number_prefix, order_id=order.id)
            deducted = 0
            if data.use_points > 0:
                if loyalty_service is None or loyalty_repository is None:
                    raise OrderLoyaltyProgramDisabledError
                max_points = max(0, int(items_subtotal_after_promos) - 1)
                points_to_spend = max(0, min(data.use_points, max_points))
                if points_to_spend > 0:
                    deducted = await loyalty_service.write_off_points(
                        session=session,
                        loyalty_repository=loyalty_repository,
                        commiter=commiter,
                        user_id=user.id,
                        order_id=order.id,
                        order_number=order.order_number,
                        points_to_spend=points_to_spend,
                    )
                    if deducted != points_to_spend:
                        raise OrderLoyaltyBalanceChangedError(available_points=deducted)
                    final_price = max(Decimal("1.00"), items_subtotal_after_promos - Decimal(deducted)) + delivery_price
            order.final_price = final_price

            order_items = await order_item_repository.bulk_create(
                session=session,
                items=[
                    {
                        "order_id": order.id,
                        "product_id": item.product_id,
                        "product_name": products_by_id[item.product_id].name,
                        "product_slug": products_by_id[item.product_id].slug,
                        "price": products_by_id[item.product_id].price,
                        "old_price": products_by_id[item.product_id].old_price,
                        "quantity": item.quantity,
                        "unit": products_by_id[item.product_id].unit,
                        "product_type": products_by_id[item.product_id].product_type,
                        "discount_amount": next(
                            snapshot_item.discount_amount
                            for snapshot_item in cart_snapshot.items
                            if snapshot_item.product_id == item.product_id
                        ),
                        "total_price": next(
                            snapshot_item.total_price
                            for snapshot_item in cart_snapshot.items
                            if snapshot_item.product_id == item.product_id
                        ),
                        "final_price": next(
                            snapshot_item.final_price
                            for snapshot_item in cart_snapshot.items
                            if snapshot_item.product_id == item.product_id
                        ),
                    }
                    for item in cart_items
                ],
            )
            await stock_service.reserve_items(products_by_id=original_products_by_id, cart_items=cart_items, session=session, store_id=fulfilling_store_id)
            if promo_code is not None:
                await promo_code_service.reserve_usage(
                    promo_code_usage_repository=promo_code_usage_repository,
                    session=session,
                    promo_code_id=promo_code.id,
                    user_id=user.id,
                    order_id=order.id,
                )
            for purchased_item in cart_items:
                await cart_item_repository.delete(session=session, cart_item=purchased_item)
            await cart_repository.clear_promo_code(session=session, cart=cart)
            await one_c_integration_service.mark_order_pending_sync(order=order)
            payment_url = None
            if data.payment_method in {"online", "sbp"}:
                payment_url = await payment_service.create_payment(
                    payment_repository=payment_repository,
                    settings_repository=settings_repository,
                    session=session,
                    order=order,
                )
            await commiter.commit()
        except Exception:
            await commiter.rollback()
            raise

        await cart_cache_service.invalidate_cart(redis_service=redis_service, user_id=user.id)
        await order_cache_service.invalidate_my_orders(redis_service=redis_service, user_id=user.id)
        await order_cache_service.invalidate_admin_list(redis_service=redis_service)
        if promo_code is not None:
            await redis_service.delete_by_pattern("admin:promo_codes:*")
        await profile_cache_service.invalidate_orders(redis_service=redis_service, user_id=user.id)
        await profile_cache_service.delete_summary(redis_service=redis_service, user_id=user.id)
        await product_cache_service.invalidate_by_stock_changes(redis_service=redis_service, products=products)
        if delivery_cache_service is not None:
            await delivery_cache_service.invalidate_time_slots(redis_service=redis_service)
        try:
            await notification_service.notify_order_created(
                admin_details={
                    "items": order_items, "store": fulfillment_point, "address": address, "slot": time_slot,
                    "points": deducted, "promo": getattr(promo_code, "code", None),
                },
                email_service=email_service,
                telegram_service=telegram_service,
                order=order,
                session=session,
                notification_repository=notification_repository,
                web_push_service=web_push_service,
                push_subscription_repository=push_subscription_repository,
            )
            if notification_repository is not None:
                await commiter.commit()
                await NotificationCacheService().invalidate_user(redis_service=redis_service, user_id=user.id)
        except Exception as exc:
            logger.warning("Failed to dispatch order notification: %s", exc)

        if getattr(user, "telegram_chat_id", None) and telegram_service is not None:
            try:
                if await customer_notification_enabled(session=session, event="order_created"):
                    await telegram_service.send_message(
                        session=session,
                        chat_id=user.telegram_chat_id,
                        message=f"🛒 Ваш заказ #{order.order_number} на сумму {order.final_price} ₽ успешно оформлен!",
                    )
            except NotificationTelegramDisabledError:
                pass
            except Exception as exc:
                logger.warning("Failed to send telegram notification: %s", type(exc).__name__)
        return OrderCreateResponse(
            id=order.id,
            order_number=order.order_number,
            status=order.status,
            payment_method=order.payment_method,
            payment_status=order.payment_status,
            delivery_type=order.delivery_type,
            subtotal=order.subtotal,
            discount_amount=order.discount_amount,
            promo_discount_amount=order.promo_discount_amount,
            points_spent=deducted,
            delivery_price=order.delivery_price,
            final_price=order.final_price,
            payment_url=payment_url,
            created_at=order.created_date,
        )
