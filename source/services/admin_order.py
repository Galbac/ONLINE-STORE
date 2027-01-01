from datetime import date, datetime
from decimal import Decimal

from source.utils.schedule import preorder_label
from source.repositories.address_review import delivery_completed
from source.config.settings import settings
from source.db.models.user import User
from source.repositories.loyalty import LoyaltyRepository
from source.services.delivery_cache import DeliveryCacheService
from source.services import tbank
from source.services.assembly_payment import settle_assembly, invalidate_settlement
from source.services.notifications import record_order_cancellation, send_cancellation_after_commit
from source.errors.auth import (
    AdminAuthAccessDeniedError,
    EmptyOrderUpdateError,
    InactiveUserError,
    OneCIntegrationDisabledError,
    OneCSyncError,
    OrderAlreadyCancelledError,
    OrderAlreadySyncedError,
    OrderCompletedCancellationError,
    OrderActivePaymentCancellationError,
    OrderConfirmNotAllowedError,
    OrderFieldNotEditableError,
    OrderItemsNotFoundError,
    OrderNotFoundError,
    OrderStatusTransitionError,
    PaymentProviderCreateError,
    OrderUpdateNotAllowedError,
)
from source.schemas.pydantic.order import (
    AdminOrderAddressResponse,
    AdminOrderActionResponse,
    AdminOrderActionShortResponse,
    AdminOrderCancelRequest,
    AdminOrderConfirmRequest,
    AdminOrderCustomerResponse,
    AdminOrderDetailResponse,
    AdminOrderItemResponse,
    AdminOrderListQueryParams,
    AdminOrderListResponse,
    AdminOrderPaymentResponse,
    AdminOrderPickupPointResponse,
    AdminOrderStatusResponse,
    AdminOrderStatusHistoryItemResponse,
    AdminOrderStatusUpdateRequest,
    AdminOrderSync1CRequest,
    AdminOrderSync1CResponse,
    AdminOrderUpdateRequest,
    AdminOrderUpdateResponse,
)
from source.services.admin_auth import STAFF_ROLES
from source.services.one_c import commit_one_c_changes, confirmed_order_id, one_c_error_message
from source.services.redis import RedisService
from source.utils.order import can_cancel_order_payment, verified_customer_email
from source.utils.query_hash import build_query_hash
from source.utils.search import normalize_search_query


class AdminOrderService:
    _allowed_update_fields = {
        "customer_name",
        "customer_phone",
        "customer_email",
        "comment",
        "internal_comment",
        "delivery_date",
        "delivery_time_slot_id",
    }
    _forbidden_update_fields = {
        "final_price",
        "subtotal",
        "discount_amount",
        "promo_discount_amount",
        "delivery_price",
        "payment_status",
        "order_items",
        "items",
        "price",
    }
    _editable_statuses = {
        "created",
        "paid",
        "pending_payment",
        "new",
        "confirmed",
        "awaiting_confirmation",
        "assembling",
        "assembled",
        "ready_for_pickup",
    }

    @staticmethod
    def _check_store(user, order) -> None:
        store_id = getattr(user, "assigned_pickup_point_id", None)
        if order is None or (store_id is not None and order.fulfilling_store_id != store_id):
            raise OrderNotFoundError

    def _check_read_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:orders:read" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    def _check_update_status_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:orders:update_status" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    def _check_update_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:orders:update" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    def _check_confirm_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:orders:confirm" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    def _check_cancel_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:orders:cancel" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    def _check_sync_1c_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:orders:sync_1c" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    def validate_update_payload_fields(self, *, payload: dict | AdminOrderUpdateRequest) -> None:
        if isinstance(payload, AdminOrderUpdateRequest):
            payload = payload.model_dump(exclude_unset=True)
        if not payload:
            raise EmptyOrderUpdateError
        fields = set(payload)
        if fields & self._forbidden_update_fields:
            raise OrderFieldNotEditableError
        if fields - self._allowed_update_fields:
            raise OrderFieldNotEditableError

    async def get_orders(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        query: AdminOrderListQueryParams,
        permission_service,
        order_repository,
        order_cache_service,
    ) -> AdminOrderListResponse:
        self._check_read_permission(user=user, permission_service=permission_service)

        normalized_query = query.model_copy(
            update={"q": normalize_search_query(query.q) if query.q is not None else None},
        )
        store_id = getattr(user, "assigned_pickup_point_id", None)
        scope = {"store_id": store_id} if store_id is not None else {}
        query_hash = build_query_hash({**normalized_query.model_dump(), **scope})
        cached_orders = await order_cache_service.get_admin_list(
            redis_service=redis_service,
            query_hash=query_hash,
        )
        if cached_orders is not None:
            return cached_orders

        items = await order_repository.admin_get_list(session=session, query=normalized_query, **scope)
        total = await order_repository.admin_count(session=session, query=normalized_query, **scope)
        response = AdminOrderListResponse.build(
            items=items,
            total=total,
            page=normalized_query.page,
            limit=normalized_query.limit,
        )
        await order_cache_service.set_admin_list(
            redis_service=redis_service,
            query_hash=query_hash,
            response=response,
            ttl_seconds=settings.orders.admin_list_cache_ttl_seconds,
        )
        return response

    @staticmethod
    async def _with_contact_email(session, detail: AdminOrderDetailResponse) -> AdminOrderDetailResponse:
        if detail.customer.email:
            return detail
        # The profile address may change. Keep it out of the cached order snapshot.
        owner = await session.get(User, detail.customer.id)
        email = verified_customer_email(owner, detail.customer.phone)
        if not email:
            return detail
        customer = detail.customer.model_copy(update={"email": email})
        return detail.model_copy(update={"customer": customer})

    async def get_order_detail(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        order_id: int,
        permission_service,
        order_repository,
        order_item_repository,
        address_repository,
        pickup_point_repository,
        payment_repository,
        refund_repository,
        order_status_history_repository,
        order_cache_service,
        delivery_time_slot_repository,
    ) -> AdminOrderDetailResponse:
        self._check_read_permission(user=user, permission_service=permission_service)

        cached_order = None
        if getattr(user, "assigned_pickup_point_id", None) is None:
            cached_order = await order_cache_service.get_admin_detail(
                redis_service=redis_service,
                order_id=order_id,
            )
        if (
            cached_order is not None
            and not (cached_order.payment and cached_order.payment.provider == "tbank" and cached_order.payment.status == "pending")
            and (cached_order.payment is None or "refundable_amount" in cached_order.payment.model_fields_set)
            and (cached_order.status not in {"cancelled", "canceled"} or {"cancelled_by", "cancelled_at"}.issubset(cached_order.model_fields_set))
            and {"internal_comment", "delivery_date", "delivery_time_slot_label", "points_spent"}.issubset(cached_order.model_fields_set)
            and all({"article", "preview_image_url"}.issubset(item.model_fields_set) for item in cached_order.items)
            and (cached_order.address is None or {"building", "entrance", "floor", "intercom", "comment"}.issubset(cached_order.address.model_fields_set))
        ):
            return await self._with_contact_email(session, cached_order)

        order = await order_repository.admin_get_by_id(session=session, order_id=order_id)
        self._check_store(user, order)

        order_items = await order_item_repository.get_by_order_id(
            session=session, order_id=order.id, include_product=True,
        )
        payment = await payment_repository.get_by_order_id(session=session, order_id=order.id)
        refunds = []
        if payment is not None and payment.refund_status:
            refunds = await refund_repository.history(session=session, payment_id=payment.id)
        refundable_amount = Decimal("0")
        if (
            payment is not None and payment.status == "paid"
            and payment.refund_status not in {"pending", "refunded"}
            and payment.provider_payment_id and not payment.provider_payment_id.startswith("robokassa-")
        ):
            reserved = await refund_repository.sum_refunded_by_payment_id(session=session, payment_id=payment.id)
            refundable_amount = max(Decimal("0"), payment.amount - reserved)
        status_history = await order_status_history_repository.get_by_order_id(session=session, order_id=order.id)
        address = None
        if order.address_id is not None:
            address = await address_repository.get_by_id(session=session, address_id=order.address_id)
        pickup_point = None
        if order.pickup_point_id is not None:
            pickup_point = await pickup_point_repository.get_by_id(session=session, pickup_point_id=order.pickup_point_id)

        slot_id = getattr(order, "delivery_time_slot_id", None)
        slot = await delivery_time_slot_repository.get_by_id(session=session, slot_id=slot_id) if slot_id is not None else None
        slot_label = (slot.label or f"{slot.start_time:%H:%M}–{slot.end_time:%H:%M}") if slot is not None else preorder_label(order)
        cancelled_by = getattr(order, "cancelled_by", None)
        response = AdminOrderDetailResponse(
            id=order.id,
            order_number=order.order_number,
            status=order.status,
            payment_method=order.payment_method,
            payment_status=order.payment_status,
            delivery_type=order.delivery_type,
            delivery_date=getattr(order, "delivery_date", None),
            delivery_time_slot_id=slot_id,
            delivery_time_slot_label=slot_label,
            customer=AdminOrderCustomerResponse(
                id=order.user_id,
                name=order.customer_name,
                phone=order.customer_phone,
                email=order.customer_email,
            ),
            address=self._build_address_response(address),
            pickup_point=self._build_pickup_point_response(pickup_point),
            items=[self._build_item_response(item) for item in order_items],
            payment=self._build_payment_response(
                payment, order=order, refundable_amount=refundable_amount, refunds=refunds,
            ),
            status_history=[self._build_status_history_response(item) for item in status_history],
            comment=order.comment,
            internal_comment=getattr(order, "internal_comment", None),
            cancel_reason=order.cancel_reason,
            cancelled_by=cancelled_by if cancelled_by in {"admin", "customer"} else None,
            cancelled_at=getattr(order, "cancelled_at", None),
            subtotal=order.subtotal,
            discount_amount=order.discount_amount,
            promo_discount_amount=order.promo_discount_amount,
            points_spent=await LoyaltyRepository.get_order_points_spent(session=session, order=order),
            delivery_price=order.delivery_price,
            final_price=order.final_price,
            sync_status=order.sync_status,
            external_1c_id=getattr(order, "external_1c_id", None),
            sync_error=getattr(order, "sync_error", None),
            sync_error_code=getattr(order, "sync_error_code", None),
            last_sync_at=getattr(order, "last_sync_at", None),
            created_at=order.created_date,
        )
        await order_cache_service.set_admin_detail(
            redis_service=redis_service,
            order_id=order_id,
            response=response,
            ttl_seconds=settings.orders.admin_detail_cache_ttl_seconds,
        )
        return await self._with_contact_email(session, response)

    async def update_status(
        self,
        *,
        session,
        commiter,
        redis_service: RedisService,
        user,
        order_id: int,
        data: AdminOrderStatusUpdateRequest,
        promo_code_usage_repository,
        permission_service,
        order_repository,
        order_status_history_repository,
        order_status_service,
        notification_service,
        notification_repository=None,
        web_push_service=None,
        push_subscription_repository=None,
        email_service,
        telegram_service,
        order_cache_service,
        profile_cache_service,
        stock_service=None,
        loyalty_service=None,
        loyalty_repository=None,
        settings_repository=None,
    ) -> AdminOrderStatusResponse:
        self._check_update_status_permission(user=user, permission_service=permission_service)

        order = await order_repository.admin_get_by_id(session=session, order_id=order_id, for_update=True)
        self._check_store(user, order)
        if data.status == "cancelled" and order.status != "cancelled":
            raise OrderStatusTransitionError

        if data.status in {"completed", "delivered"} and order.payment_method != "on_delivery" and order.payment_status != "paid":
            raise OrderStatusTransitionError

        if data.status == order.status:
            return AdminOrderStatusResponse(
                id=order.id,
                order_number=order.order_number,
                status=order.status,
                updated_at=order.updated_date,
            )

        if (order.delivery_type == "pickup" and data.status in {"delivering", "delivered"}) or (
            order.delivery_type == "delivery" and data.status == "ready_for_pickup"
        ):
            raise OrderStatusTransitionError

        old_status = order.status
        weights = getattr(data, "weights", {})
        if weights and (old_status != "assembling" or data.status not in {"assembled", "delivering"}):
            raise OrderStatusTransitionError
        order_status_service.validate_transition(current_status=old_status, new_status=data.status)
        sync_status = "pending_status_update" if order_status_service.affects_one_c(status=data.status) else None

        settlement = None
        previous_total = getattr(order, "final_price", None)
        prepaid = getattr(order, "payment_status", None) == "paid"
        try:
            if old_status == "assembling" and data.status in {"assembled", "delivering"}:
                settlement = await settle_assembly(session, order, weights)
                if settlement:
                    sync_status = "pending"
            order = await order_repository.update_status(
                session=session,
                order=order,
                status=data.status,
                sync_status=sync_status,
            )
            await order_status_history_repository.create(
                session=session,
                order_id=order.id,
                old_status=old_status,
                status=data.status,
                comment=data.comment,
                changed_by=user.id,
            )
            if old_status != order.status and data.notify_customer:
                push_kwargs = (
                    {"web_push_service": web_push_service, "push_subscription_repository": push_subscription_repository}
                    if web_push_service is not None and push_subscription_repository is not None else {}
                )
                if settlement:
                    push_kwargs.update(previous_total=previous_total, prepaid=prepaid)
                await notification_service.notify_order_status_changed(
                    session=session,
                    order=order,
                    notification_repository=notification_repository,
                    email_service=email_service,
                    telegram_service=telegram_service,
                    **push_kwargs,
                )
            if order.status in {"completed", "delivered"} and old_status not in {"completed", "delivered"}:
                await delivery_completed(session, order)
                await promo_code_usage_repository.confirm_by_order_id(session=session, order_id=order.id)
                if order.payment_method == "on_delivery":
                    order.payment_status = "paid"
                if stock_service is not None:
                    await stock_service.complete_order_reservation(session=session, order=order)
                if loyalty_service is not None and loyalty_repository is not None:
                    await loyalty_service.accrue_order_cashback(
                        session=session, loyalty_repository=loyalty_repository, commiter=commiter, order=order,
                        settings_repository=settings_repository,
                    )
            await commiter.commit()
        except PaymentProviderCreateError as error:
            await commiter.rollback()
            raise OrderStatusTransitionError from error
        except Exception:
            await commiter.rollback()
            raise

        await invalidate_settlement(redis_service, order, settlement)
        await order_cache_service.invalidate_admin_orders(redis_service=redis_service)
        await order_cache_service.invalidate_detail(redis_service=redis_service, user_id=order.user_id, order_id=order.id)
        await order_cache_service.invalidate_status(redis_service=redis_service, user_id=order.user_id, order_id=order.id)
        await order_cache_service.invalidate_my_orders(redis_service=redis_service, user_id=order.user_id)
        await profile_cache_service.invalidate_orders(redis_service=redis_service, user_id=order.user_id)
        await profile_cache_service.delete_summary(redis_service=redis_service, user_id=order.user_id)
        if (
            order.status in {"delivered", "completed"}
            and old_status not in {"delivered", "completed"}
            and getattr(order, "delivery_time_slot_id", None) is not None
        ):
            await DeliveryCacheService().invalidate_time_slots(redis_service=redis_service)

        return AdminOrderStatusResponse(
            id=order.id,
            order_number=order.order_number,
            status=order.status,
            updated_at=order.updated_date,
        )

    async def update_order(
        self,
        *,
        session,
        commiter,
        redis_service: RedisService,
        user,
        order_id: int,
        data: AdminOrderUpdateRequest,
        permission_service,
        order_repository,
        admin_audit_log_repository,
        order_cache_service,
        profile_cache_service,
    ) -> AdminOrderUpdateResponse:
        self._check_update_permission(user=user, permission_service=permission_service)

        update_data = data.model_dump(exclude_unset=True)
        if not update_data:
            raise EmptyOrderUpdateError

        order = await order_repository.admin_get_by_id(session=session, order_id=order_id, for_update=True)
        self._check_store(user, order)
        if order.status not in self._editable_statuses:
            raise OrderUpdateNotAllowedError

        diff = self._build_update_diff(order=order, update_data=update_data)
        if not diff:
            raise EmptyOrderUpdateError

        update_data["sync_status"] = "pending_update"
        try:
            order = await order_repository.update_allowed_fields(
                session=session,
                order=order,
                data=update_data,
            )
            await admin_audit_log_repository.create(
                session=session,
                user_id=user.id,
                login=getattr(user, "email", None) or getattr(user, "phone", None) or str(user.id),
                event="admin_order_update",
                status="success",
                details={
                    "order_id": order.id,
                    "order_number": order.order_number,
                    "diff": diff,
                },
            )
            await commiter.commit()
        except Exception:
            await commiter.rollback()
            raise

        await order_cache_service.invalidate_admin_orders(redis_service=redis_service)
        await order_cache_service.invalidate_detail(redis_service=redis_service, user_id=order.user_id, order_id=order.id)
        await order_cache_service.invalidate_status(redis_service=redis_service, user_id=order.user_id, order_id=order.id)
        await order_cache_service.invalidate_my_orders(redis_service=redis_service, user_id=order.user_id)
        await profile_cache_service.invalidate_orders(redis_service=redis_service, user_id=order.user_id)
        await profile_cache_service.delete_summary(redis_service=redis_service, user_id=order.user_id)

        return AdminOrderUpdateResponse(
            id=order.id,
            order_number=order.order_number,
            customer_name=order.customer_name,
            customer_phone=order.customer_phone,
            comment=order.comment,
            internal_comment=getattr(order, "internal_comment", None),
            updated_at=order.updated_date,
        )

    async def confirm_order(
        self,
        *,
        session,
        commiter,
        redis_service: RedisService,
        user,
        order_id: int,
        data: AdminOrderConfirmRequest,
        permission_service,
        order_repository,
        order_item_repository,
        product_repository,
        order_status_history_repository,
        stock_service,
        notification_service,
        notification_repository,
        web_push_service=None,
        push_subscription_repository=None,
        email_service,
        telegram_service,
        order_cache_service,
        profile_cache_service,
    ) -> AdminOrderActionResponse:
        self._check_confirm_permission(user=user, permission_service=permission_service)

        order = await order_repository.admin_get_by_id(session=session, order_id=order_id, for_update=True)
        self._check_store(user, order)
        can_confirm_unpaid_on_delivery = (
            order.status == "pending_payment"
            and order.payment_method == "on_delivery"
            and order.payment_status != "paid"
        )
        if order.status not in {"created", "new", "awaiting_confirmation"} and not can_confirm_unpaid_on_delivery:
            raise OrderConfirmNotAllowedError(order.status)

        order_items = await order_item_repository.get_by_order_id(session=session, order_id=order.id)
        await stock_service.validate_order_reserve(
            session=session,
            order_items=order_items,
            product_repository=product_repository,
        )

        old_status = order.status
        try:
            order = await order_repository.update_status(
                session=session,
                order=order,
                status="confirmed",
                sync_status="pending",
            )
            await order_status_history_repository.create(
                session=session,
                order_id=order.id,
                old_status=old_status,
                status="confirmed",
                comment=data.comment,
                changed_by=user.id,
            )
            push_kwargs = (
                {"web_push_service": web_push_service, "push_subscription_repository": push_subscription_repository}
                if web_push_service is not None and push_subscription_repository is not None else {}
            )
            if data.notify_customer:
                await notification_service.notify_order_confirmed(
                    session=session,
                    order=order,
                    notification_repository=notification_repository,
                    email_service=email_service,
                    telegram_service=telegram_service,
                    **push_kwargs,
                )
            await commiter.commit()
        except Exception:
            await commiter.rollback()
            raise

        await order_cache_service.invalidate_admin_orders(redis_service=redis_service)
        await order_cache_service.invalidate_detail(redis_service=redis_service, user_id=order.user_id, order_id=order.id)
        await order_cache_service.invalidate_status(redis_service=redis_service, user_id=order.user_id, order_id=order.id)
        await order_cache_service.invalidate_my_orders(redis_service=redis_service, user_id=order.user_id)
        await profile_cache_service.invalidate_orders(redis_service=redis_service, user_id=order.user_id)
        await profile_cache_service.delete_summary(redis_service=redis_service, user_id=order.user_id)

        return AdminOrderActionResponse(
            message="Заказ подтверждён",
            order=AdminOrderActionShortResponse(
                id=order.id,
                order_number=order.order_number,
                status=order.status,
            ),
        )

    async def cancel_order(
        self,
        *,
        session,
        commiter,
        redis_service: RedisService,
        user,
        order_id: int,
        data: AdminOrderCancelRequest,
        permission_service,
        order_repository,
        order_item_repository,
        product_repository,
        promo_code_usage_repository,
        payment_repository,
        order_status_history_repository,
        admin_audit_log_repository,
        stock_service,
        promo_code_service,
        payment_service,
        one_c_integration_service,
        notification_service,
        notification_repository=None,
        web_push_service=None,
        push_subscription_repository=None,
        email_service,
        telegram_service,
        order_cache_service,
        profile_cache_service,
        product_cache_service,
        loyalty_service=None,
        loyalty_repository=None,
    ) -> AdminOrderActionResponse:
        self._check_cancel_permission(user=user, permission_service=permission_service)

        order = await order_repository.admin_get_by_id(session=session, order_id=order_id, for_update=True)
        self._check_store(user, order)
        if order.status == "cancelled":
            raise OrderAlreadyCancelledError
        if order.status in {"delivered", "completed"}:
            raise OrderCompletedCancellationError

        payment = await payment_repository.get_by_order_id(session=session, order_id=order.id)
        if (
            payment is not None and getattr(payment, "status", None) in {"pending", "waiting_for_capture", "authorized"}
        ) or order.payment_status in {"waiting_for_capture", "authorized"}:
            raise OrderActivePaymentCancellationError
        order_items = await order_item_repository.get_by_order_id(session=session, order_id=order.id)
        products_by_id = {}
        if data.release_stock:
            products = await product_repository.get_by_ids(
                session=session,
                product_ids=[item.product_id for item in order_items],
                for_update=True,
            )
            products_by_id = {product.id: product for product in products}

        released_products = []
        old_status = order.status
        try:
            order = await order_repository.update_status(session=session, order=order, status="cancelled")
            order.cancel_reason = data.reason
            order.cancelled_at = datetime.now(settings.tz)
            order.cancelled_by = "admin"
            order.cancelled_by_user_id = user.id
            if data.release_stock:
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
            if payment is not None and order.payment_status in {"paid", "partial_refunded"}:
                if settings.payments.auto_refund_enabled:
                    await payment_service.create_refund_request(order=order, session=session, payment=payment)
                elif getattr(payment, "provider", None) != "tbank" and getattr(payment, "refund_status", None) not in {"pending", "refunded"}:
                    await payment_repository.update_refund_status(
                        session=session,
                        payment=payment,
                        refund_status="pending",
                    )
            await one_c_integration_service.mark_cancel_pending(order=order)
            await order_status_history_repository.create(
                session=session,
                order_id=order.id,
                old_status=old_status,
                status="cancelled",
                comment=data.reason,
                changed_by=user.id,
            )
            await admin_audit_log_repository.create(
                session=session,
                user_id=user.id,
                login=getattr(user, "email", None) or getattr(user, "phone", None) or str(user.id),
                event="admin_order_cancel",
                status="success",
                details={
                    "order_id": order.id,
                    "order_number": order.order_number,
                    "old_status": old_status,
                    "reason": data.reason,
                    "release_stock": data.release_stock,
                },
            )
            notice = None
            if data.notify_customer:
                notice = await record_order_cancellation(
                    session=session, order=order, notification_repository=notification_repository,
                )
            await commiter.commit()
        except Exception:
            await commiter.rollback()
            raise

        await order_cache_service.invalidate_admin_orders(redis_service=redis_service)
        await order_cache_service.invalidate_detail(redis_service=redis_service, user_id=order.user_id, order_id=order.id)
        await order_cache_service.invalidate_status(redis_service=redis_service, user_id=order.user_id, order_id=order.id)
        await order_cache_service.invalidate_my_orders(redis_service=redis_service, user_id=order.user_id)
        await profile_cache_service.invalidate_orders(redis_service=redis_service, user_id=order.user_id)
        await profile_cache_service.delete_summary(redis_service=redis_service, user_id=order.user_id)
        await product_cache_service.invalidate_by_stock_changes(redis_service=redis_service, products=released_products)
        if getattr(order, "delivery_time_slot_id", None) is not None:
            await DeliveryCacheService().invalidate_time_slots(redis_service=redis_service)
        if data.notify_customer:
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

        return AdminOrderActionResponse(
            message="Заказ отменён",
            order=AdminOrderActionShortResponse(
                id=order.id,
                order_number=order.order_number,
                status=order.status,
                cancel_reason=order.cancel_reason,
            ),
        )

    async def sync_order_1c(
        self,
        *,
        session,
        commiter,
        redis_service: RedisService,
        user,
        order_id: int,
        data: AdminOrderSync1CRequest,
        permission_service,
        order_repository,
        order_item_repository,
        payment_repository,
        product_repository,
        address_repository,
        pickup_point_repository,
        delivery_time_slot_repository,
        order_payload_builder,
        integration_log_repository,
        one_c_integration_service,
        order_cache_service,
        profile_cache_service,
    ) -> AdminOrderSync1CResponse:
        self._check_sync_1c_permission(user=user, permission_service=permission_service)
        if not settings.one_c.sync_enabled or not settings.one_c.api_url:
            raise OneCIntegrationDisabledError

        order = await order_repository.admin_get_by_id(session=session, order_id=order_id, for_update=True)
        self._check_store(user, order)
        if order.sync_status == "synced" and not data.force:
            raise OrderAlreadySyncedError

        order_items = await order_item_repository.get_by_order_id(session=session, order_id=order.id)
        payment = await payment_repository.get_by_order_id(session=session, order_id=order.id)
        products = await product_repository.get_by_ids(
            session=session, product_ids=[item.product_id for item in order_items],
        )
        store_id = getattr(order, "fulfilling_store_id", None) or order.pickup_point_id
        pickup_point = await pickup_point_repository.get_by_id(
            session=session, pickup_point_id=store_id,
        ) if store_id is not None else None
        address = await address_repository.get_by_id(
            session=session, address_id=order.address_id,
        ) if order.address_id is not None else None
        slot = await delivery_time_slot_repository.get_by_id(
            session=session, slot_id=order.delivery_time_slot_id,
        ) if order.delivery_time_slot_id is not None else None
        payload = order_payload_builder.build(
            order=order,
            order_items=order_items,
            products_by_id={product.id: product for product in products},
            address=address,
            pickup_point=pickup_point,
            payment=payment,
            delivery_time_slot=slot,
        ).model_dump(mode="json")
        now = datetime.now(settings.tz)

        try:
            sync_response = await one_c_integration_service.sync_order(payload=payload)
            external_1c_id = confirmed_order_id(payload=payload, response=sync_response)
            order = await order_repository.update_sync_status(
                session=session,
                order=order,
                sync_status="synced",
                external_1c_id=external_1c_id,
                sync_error=None,
                last_sync_at=now,
            )
            await integration_log_repository.create(
                session=session,
                system="1c",
                entity_type="order",
                entity_id=order.id,
                action="sync_order",
                status="success",
                request_payload=payload,
                response_payload=sync_response,
                error_message=None,
            )
            await commit_one_c_changes(commiter=commiter, redis_service=redis_service)
        except Exception as error:
            error_message = one_c_error_message(error)
            order = await order_repository.update_sync_status(
                session=session,
                order=order,
                sync_status="error",
                external_1c_id=getattr(order, "external_1c_id", None),
                sync_error=error_message,
                last_sync_at=now,
            )
            await integration_log_repository.create(
                session=session,
                system="1c",
                entity_type="order",
                entity_id=order.id,
                action="sync_order",
                status="error",
                request_payload=payload,
                response_payload=None,
                error_message=error_message,
            )
            await commit_one_c_changes(commiter=commiter, redis_service=redis_service)
            await order_cache_service.invalidate_order(redis_service=redis_service, user_id=order.user_id, order_id=order.id)
            raise OneCSyncError(error_message) from error

        await order_cache_service.invalidate_admin_orders(redis_service=redis_service)
        await order_cache_service.invalidate_detail(redis_service=redis_service, user_id=order.user_id, order_id=order.id)
        await order_cache_service.invalidate_status(redis_service=redis_service, user_id=order.user_id, order_id=order.id)
        await order_cache_service.invalidate_my_orders(redis_service=redis_service, user_id=order.user_id)
        await profile_cache_service.invalidate_orders(redis_service=redis_service, user_id=order.user_id)
        await profile_cache_service.delete_summary(redis_service=redis_service, user_id=order.user_id)

        return AdminOrderSync1CResponse(
            order_id=order.id,
            order_number=order.order_number,
            sync_status=order.sync_status,
            external_1c_id=order.external_1c_id,
            last_sync_at=order.last_sync_at,
        )

    def _build_update_diff(self, *, order, update_data: dict) -> dict:
        diff = {}
        for field, new_value in update_data.items():
            old_value = getattr(order, field)
            if old_value != new_value:
                diff[field] = {
                    "old": self._serialize_audit_value(old_value),
                    "new": self._serialize_audit_value(new_value),
                }
        return diff

    def _serialize_audit_value(self, value):
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, Decimal):
            return str(value)
        return value

    def _build_address_response(self, address) -> AdminOrderAddressResponse | None:
        if address is None:
            return None
        return AdminOrderAddressResponse(
            latitude=getattr(address, "latitude", None),
            longitude=getattr(address, "longitude", None),
            city=address.city,
            street=address.street,
            house=address.house,
            apartment=address.apartment,
            building=getattr(address, "building", None),
            entrance=getattr(address, "entrance", None),
            floor=getattr(address, "floor", None),
            intercom=getattr(address, "intercom", None),
            comment=getattr(address, "comment", None),
        )

    def _build_pickup_point_response(self, pickup_point) -> AdminOrderPickupPointResponse | None:
        if pickup_point is None:
            return None
        return AdminOrderPickupPointResponse(
            id=pickup_point.id,
            name=pickup_point.name,
            city=pickup_point.city,
            address=pickup_point.address,
        )

    def _build_item_response(self, item) -> AdminOrderItemResponse:
        product = getattr(item, "product", None)
        return AdminOrderItemResponse(
            id=item.id,
            article=product.article if product else None,
            preview_image_url=product.preview_image_url if product else None,
            product_id=item.product_id,
            product_name=item.product_name,
            quantity=item.quantity,
            unit=item.unit,
            price=item.price,
            final_price=item.final_price,
        )

    def _build_payment_response(
        self, payment, *, order, refundable_amount: Decimal, refunds=None,
    ) -> AdminOrderPaymentResponse | None:
        if payment is None:
            return None
        return AdminOrderPaymentResponse(
            can_cancel=can_cancel_order_payment(order=order, payment=payment),
            refunds=refunds or [],
            id=payment.id,
            amount=payment.amount,
            currency=payment.currency,
            status=payment.status,
            provider=payment.provider,
            provider_payment_id=payment.provider_payment_id,
            paid_at=payment.paid_at,
            cancelled_at=payment.cancelled_at,
            refund_status=payment.refund_status,
            refundable_amount=refundable_amount,
            payment_url=tbank.pending_url(payment),
            created_at=getattr(payment, "created_date", None),
            updated_at=getattr(payment, "updated_date", None),
        )

    def _build_status_history_response(self, item) -> AdminOrderStatusHistoryItemResponse:
        return AdminOrderStatusHistoryItemResponse(
            status=item.status,
            created_at=item.created_date,
            comment=getattr(item, "comment", None),
        )
