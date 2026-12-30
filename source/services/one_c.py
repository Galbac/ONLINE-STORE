import base64
import asyncio
import binascii
import json
from decimal import Decimal
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, unquote, urlparse
from urllib.request import Request, urlopen

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from source.repositories.product_stock import ProductStockRepository
from source.repositories.pickup_point import PickupPointRepository
from source.repositories.order_item import OrderItemRepository

from source.config.settings import settings
from source.errors.auth import AdminAuthAccessDeniedError, InactiveUserError, OneCIntegrationDisabledError, OneCSyncAlreadyRunningError, OneCSyncError
from source.errors.upload import UploadInvalidImageError
from source.schemas.pydantic.one_c import (
    AdminOneCLogItemResponse,
    AdminOneCLogsQueryParams,
    AdminOneCLogsResponse,
    AdminOneCOrderSyncRequest,
    AdminOneCOrderSyncResponse,
    AdminOneCStatusResponse,
    AdminOneCSyncRequest,
    AdminOneCSyncResponse,
    OneCCategoryImportItem,
    OneCCategoryImportRequest,
    OneCImageImportItem,
    OneCImageImportRequest,
    OneCImportItemErrorResponse,
    OneCOrderSyncErrorRequest,
    OneCOrderCustomerResponse,
    OneCOrderDeliveryResponse,
    OneCOrderItemResponse,
    OneCOrderSyncResponse,
    OneCMarkOrderSyncedRequest,
    OneCOrderPayloadResponse,
    OneCOrderPaymentResponse,
    OneCOrdersPendingQueryParams,
    OneCOrdersPendingResponse,
    OneCOrderTotalsResponse,
    OneCPriceImportItem,
    OneCPriceImportRequest,
    OneCProductImportItem,
    OneCProductImportRequest,
    OneCStockImportItem,
    OneCStockImportRequest,
    OneCImportResultResponse,
)
from source.schemas.pydantic.one_c_bridge import OneCAvailabilityRequest, OneCAvailabilityResponse
from source.services.admin_auth import STAFF_ROLES
from source.services.admin_one_c_integration_cache import AdminOneCIntegrationCacheService
from source.services.admin_category import CategoryTreeService
from source.utils.query_hash import build_query_hash
from source.utils.upload import (
    convert_image_to_webp,
    detect_mime_type,
    generate_safe_filename,
    get_file_extension,
    validate_file_size,
)
from source.utils.slug import generate_slug, normalize_slug


async def commit_one_c_changes(*, commiter, redis_service) -> None:
    await commiter.commit()
    await AdminOneCIntegrationCacheService.invalidate_all(redis_service=redis_service)


def _sync_result_status(*, accepted: int, errors: int) -> Literal["success", "partial", "error"]:
    if not errors:
        return "success"
    return "partial" if accepted else "error"


def one_c_error_message(error: Exception) -> str:
    if not isinstance(error, OneCSyncError):
        return "Не удалось выполнить обмен с 1С"
    message = str(error)
    if settings.one_c.api_token:
        return message.replace(settings.one_c.api_token, "***")
    return message


def _order_operation(payload: dict) -> str:
    cancel = payload.get("status") == "cancelled" or payload.get("sync_status") == "pending_cancel"
    return "cancelled" if cancel else "reserved"


def confirmed_order_id(*, payload: dict, response: dict) -> str:
    if not isinstance(response, dict) or response.get("error") or response.get("success", True) is not True:
        raise OneCSyncError("1С не подтвердила обработку заказа")
    # Older adapters return only the document ID. A supplied operation must match the request.
    if "status" in response and response["status"] != _order_operation(payload):
        raise OneCSyncError("1С подтвердила другую операцию")
    document_id = response.get("external_1c_id", response.get("id"))
    if type(document_id) is int and document_id > 0:
        document_id = str(document_id)
    if not isinstance(document_id, str) or not 1 <= len(document_id.strip()) <= 100:
        raise OneCSyncError("1С не вернула идентификатор документа")
    return document_id.strip()


def _status_after_confirmation(order, operation: str | None, source_updated_at: datetime | None) -> str:
    # A reservation confirms the snapshot sent to 1C, not a later edit or cancellation.
    if order.status in {"cancelled", "canceled"} and operation == "reserved":
        return "pending_cancel"
    if source_updated_at is not None and order.updated_date != source_updated_at:
        if order.sync_status in {"pending_cancel", "pending_update", "pending_status_update"}:
            return order.sync_status
        if order.sync_status == "pending":
            return "pending_update"
    return "synced"


class OneCIntegrationService:
    async def validate_checkout(self, *, cart_items, products_by_id, warehouse_external_1c_id) -> None:
        if not settings.one_c.checkout_validation_enabled:
            return
        if not settings.one_c.sync_enabled or not settings.one_c.api_url or not settings.one_c.api_token:
            raise OneCSyncError("Проверка заказа в 1С не настроена")
        from source.errors.auth import OrderPriceChangedError, OrderUnavailableItemsError

        try:
            payload = OneCAvailabilityRequest(
                warehouse_external_1c_id=warehouse_external_1c_id,
                items=[{
                    "product_external_1c_id": products_by_id[item.product_id].external_1c_id,
                    "quantity": item.quantity, "price": products_by_id[item.product_id].price,
                    "unit": products_by_id[item.product_id].unit,
                } for item in cart_items],
            )
        except ValueError:
            raise OneCSyncError("Не настроено сопоставление товаров или склада с 1С") from None

        def request_availability():
            request = Request(
                settings.one_c.api_url.rstrip("/") + "/availability",
                data=payload.model_dump_json().encode(),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {settings.one_c.api_token}"},
                method="POST",
            )
            try:
                with urlopen(request, timeout=settings.one_c.checkout_timeout_seconds) as response:
                    return OneCAvailabilityResponse.model_validate_json(response.read())
            except (OSError, ValueError):
                raise OneCSyncError("Не удалось проверить цену и остаток в 1С") from None

        result = await asyncio.to_thread(request_availability)
        if result.available and result.issues:
            raise OneCSyncError("Противоречивый ответ проверки 1С")
        if not result.available and not result.issues:
            raise OneCSyncError("Не получены причины отказа 1С")
        requested = {
            entry.product_external_1c_id: item
            for entry, item in zip(payload.items, cart_items, strict=True)
        }
        if any(issue.product_external_1c_id not in requested for issue in result.issues):
            raise OneCSyncError("Ответ 1С содержит неизвестный товар")
        if any(issue.reason == "price_changed" for issue in result.issues):
            raise OrderPriceChangedError
        if result.issues:
            reasons = {
                "unavailable": "Товар сейчас недоступен",
                "invalid_quantity": "Выберите другое количество",
                "insufficient_stock": "Недостаточно товара в магазине",
            }
            unavailable = []
            for issue in result.issues:
                item = requested[issue.product_external_1c_id]
                unavailable.append({
                    "product_id": item.product_id,
                    "name": products_by_id[item.product_id].name,
                    "reason": reasons[issue.reason],
                    "requested_quantity": item.quantity,
                    "available_quantity": issue.available_quantity,
                })
            raise OrderUnavailableItemsError(unavailable)

    async def mark_order_pending_sync(self, *, order) -> None:
        order.sync_status = "pending"

    async def mark_order_cancel_pending_sync(self, *, order) -> None:
        # A pending order may already be in transit even when no acknowledgement has arrived.
        skip = order.sync_status in {"cancelled", "no_sync_needed"} or (
            order.sync_status == "pending" and not settings.one_c.sync_enabled
        )
        order.sync_status = "cancelled" if skip else "pending_cancel"

    async def mark_cancel_pending(self, *, order) -> None:
        await self.mark_order_cancel_pending_sync(order=order)

    async def sync_order(self, *, payload: dict) -> dict:
        return await OneCClient().sync_order(payload=payload)

    async def health_check(self, *, timeout_seconds: int) -> None:
        return await asyncio.to_thread(self._health_check, timeout_seconds=timeout_seconds)

    def _health_check(self, *, timeout_seconds: int) -> None:
        if not settings.one_c.api_url:
            raise OneCSyncError("URL API 1С не настроен")

        url = settings.one_c.api_url.rstrip("/") + "/health"
        headers = {}
        if settings.one_c.api_token:
            headers["Authorization"] = f"Bearer {settings.one_c.api_token}"
        request = Request(url, headers=headers, method="GET")
        try:
            with urlopen(request, timeout=timeout_seconds) as response:
                result = json.loads(response.read())
                if response.status != 200 or not isinstance(result, dict) or result.get("status") != "ok":
                    raise OneCSyncError("Сервис 1С не подтвердил готовность")
        except HTTPError as error:
            raise OneCSyncError(f"Ошибка HTTP {error.code} при проверке 1С") from error
        except OSError as error:
            raise OneCSyncError("Сервис 1С недоступен") from error
        except ValueError:
            raise OneCSyncError("Некорректный ответ от 1С") from None


class OneCClient:
    async def sync_order(self, *, payload: dict) -> dict:
        return await asyncio.to_thread(self._sync_order, payload=payload)

    def _sync_order(self, *, payload: dict) -> dict:
        if not settings.one_c.api_url:
            raise OneCSyncError("URL API 1С не настроен")

        url = settings.one_c.api_url.rstrip("/") + "/orders"
        headers = {"Content-Type": "application/json"}
        if settings.one_c.api_token:
            headers["Authorization"] = f"Bearer {settings.one_c.api_token}"

        request = Request(
            url,
            data=json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urlopen(request, timeout=20) as response:
                response_body = response.read().decode("utf-8")
        except HTTPError as error:
            raise OneCSyncError(f"Ошибка HTTP {error.code} при обмене с 1С") from error
        except (OSError, UnicodeError) as error:
            raise OneCSyncError("Не удалось получить ответ от 1С") from error

        if not response_body:
            return {}
        try:
            return json.loads(response_body)
        except json.JSONDecodeError as error:
            raise OneCSyncError("Некорректный ответ от 1С") from error

    async def fetch_products(self, *, full_sync: bool = False) -> OneCProductImportRequest:
        return await asyncio.to_thread(self._fetch_import, "products", OneCProductImportRequest, full_sync=full_sync)

    async def fetch_prices(self, *, full_sync: bool = False) -> OneCPriceImportRequest:
        return await asyncio.to_thread(self._fetch_import, "prices", OneCPriceImportRequest, full_sync=full_sync)

    async def fetch_stocks(self, *, full_sync: bool = False) -> OneCStockImportRequest:
        return await asyncio.to_thread(self._fetch_import, "stocks", OneCStockImportRequest, full_sync=full_sync)

    def _fetch_import[T: BaseModel](self, resource: str, model: type[T], *, full_sync: bool) -> T:
        if not settings.one_c.api_url:
            raise OneCSyncError("URL API 1С не настроен")

        query = urlencode({"full_sync": str(full_sync).lower()})
        url = settings.one_c.api_url.rstrip("/") + f"/{resource}?{query}"
        headers = {"Accept": "application/json"}
        if settings.one_c.api_token:
            headers["Authorization"] = f"Bearer {settings.one_c.api_token}"

        request = Request(url, headers=headers, method="GET")
        try:
            with urlopen(request, timeout=30) as response:
                response_body = response.read().decode("utf-8")
        except HTTPError as error:
            raise OneCSyncError(f"Ошибка HTTP {error.code} при обмене с 1С") from error
        except (OSError, UnicodeError) as error:
            raise OneCSyncError("Не удалось получить ответ от 1С") from error

        try:
            payload = json.loads(response_body)
            if isinstance(payload, list):
                payload = {"items": payload}
            return model.model_validate(payload)
        except ValueError:
            raise OneCSyncError("Некорректный ответ от 1С") from None


class OneCOrderPayloadBuilder:
    def build(
        self,
        *,
        order,
        order_items: list,
        products_by_id: dict[int, object],
        address,
        pickup_point,
        payment,
        delivery_time_slot,
    ) -> OneCOrderPayloadResponse:
        return self.build_order_payload(
            order=order,
            order_items=order_items,
            products_by_id=products_by_id,
            address=address,
            pickup_point=pickup_point,
            payment=payment,
            delivery_time_slot=delivery_time_slot,
        )

    def build_order_payload(
        self,
        *,
        order,
        order_items: list,
        products_by_id: dict[int, object],
        address,
        pickup_point,
        payment,
        delivery_time_slot,
    ) -> OneCOrderPayloadResponse:
        return OneCOrderPayloadResponse(
            id=order.id,
            order_number=order.order_number,
            status=order.status,
            sync_status=order.sync_status,
            customer=OneCOrderCustomerResponse(
                name=order.customer_name,
                phone=order.customer_phone,
                email=order.customer_email,
            ),
            delivery=OneCOrderDeliveryResponse(
                type=order.delivery_type,
                address=self._build_delivery_address(order=order, address=address, pickup_point=pickup_point),
                date=order.delivery_date,
                time_slot=self._build_time_slot(delivery_time_slot=delivery_time_slot),
                pickup_point=pickup_point.name if pickup_point is not None else None,
                warehouse_external_1c_id=getattr(pickup_point, "external_1c_id", None) if pickup_point is not None else None,
            ),
            payment=OneCOrderPaymentResponse(
                method=order.payment_method,
                status=payment.status if payment is not None else order.payment_status,
                **({
                    "provider": "tbank",
                    "provider_payment_id": (payment.provider_payment_id or "").rsplit("-", 1)[-1] or None,
                    "amount": payment.amount,
                    "refund_status": payment.refund_status,
                } if getattr(payment, "provider", None) == "tbank" else {}),
            ),
            items=[
                OneCOrderItemResponse(
                    product_id=item.product_id,
                    product_external_1c_id=getattr(products_by_id.get(item.product_id), "external_1c_id", None),
                    name=item.product_name,
                    quantity=item.quantity,
                    unit=item.unit,
                    price=item.price,
                    final_price=item.final_price,
                )
                for item in order_items
            ],
            totals=OneCOrderTotalsResponse(
                subtotal=order.subtotal,
                discount_amount=order.discount_amount,
                promo_discount_amount=order.promo_discount_amount,
                delivery_price=order.delivery_price,
                final_price=order.final_price,
            ),
            created_at=order.created_date,
            updated_at=getattr(order, "updated_date", None),
        )

    def _build_delivery_address(self, *, order, address, pickup_point) -> str | None:
        if order.delivery_type == "pickup":
            return pickup_point.address if pickup_point is not None else None
        if address is None:
            return None
        parts = [
            address.city,
            f"{address.street} {address.house}".strip(),
        ]
        if address.building:
            parts.append(f"корп. {address.building}")
        if address.apartment:
            parts.append(f"кв. {address.apartment}")
        return ", ".join(part for part in parts if part)

    def _build_time_slot(self, *, delivery_time_slot) -> str | None:
        if delivery_time_slot is None:
            return None
        if delivery_time_slot.label:
            return delivery_time_slot.label
        return f"{delivery_time_slot.start_time.strftime('%H:%M')}-{delivery_time_slot.end_time.strftime('%H:%M')}"


class OneCOrderService:
    async def get_pending_orders(
        self,
        *,
        session,
        query: OneCOrdersPendingQueryParams,
        order_repository,
        order_item_repository,
        payment_repository,
        address_repository,
        pickup_point_repository,
        delivery_time_slot_repository,
        product_repository,
        order_payload_builder: OneCOrderPayloadBuilder,
    ) -> OneCOrdersPendingResponse:
        orders = await order_repository.get_pending_sync(
            session=session,
            limit=query.limit,
            sync_status=query.status,
        )
        order_ids = [order.id for order in orders]
        order_items = await order_item_repository.get_by_order_ids(session=session, order_ids=order_ids)
        payments = await payment_repository.get_by_order_ids(session=session, order_ids=order_ids)
        addresses = await address_repository.get_by_ids(
            session=session,
            address_ids=[order.address_id for order in orders if order.address_id is not None],
        )
        pickup_points = await pickup_point_repository.get_by_ids(
            session=session,
            pickup_point_ids=list({getattr(order, "fulfilling_store_id", None) or order.pickup_point_id for order in orders} - {None}),
        )
        delivery_time_slots = await delivery_time_slot_repository.get_by_ids(
            session=session,
            slot_ids=[order.delivery_time_slot_id for order in orders if order.delivery_time_slot_id is not None],
        )
        products = await product_repository.get_by_ids(
            session=session,
            product_ids=list({item.product_id for item in order_items}),
        )

        items_by_order_id: dict[int, list] = {}
        for item in order_items:
            items_by_order_id.setdefault(item.order_id, []).append(item)
        payments_by_order_id = {payment.order_id: payment for payment in payments}
        addresses_by_id = {address.id: address for address in addresses}
        pickup_points_by_id = {pickup_point.id: pickup_point for pickup_point in pickup_points}
        slots_by_id = {slot.id: slot for slot in delivery_time_slots}
        products_by_id = {product.id: product for product in products}

        payloads = [
            order_payload_builder.build_order_payload(
                order=order,
                order_items=items_by_order_id.get(order.id, []),
                products_by_id=products_by_id,
                address=addresses_by_id.get(order.address_id),
                pickup_point=pickup_points_by_id.get(getattr(order, "fulfilling_store_id", None) or order.pickup_point_id),
                payment=payments_by_order_id.get(order.id),
                delivery_time_slot=slots_by_id.get(order.delivery_time_slot_id),
            )
            for order in orders
        ]
        return OneCOrdersPendingResponse(items=payloads, total=len(payloads))

    async def mark_order_synced(
        self,
        *,
        session,
        redis_service,
        order_id: int,
        data: OneCMarkOrderSyncedRequest,
        commiter,
        order_repository,
        integration_log_repository,
        order_cache_service,
    ) -> OneCOrderSyncResponse | None:
        order = await order_repository.get_by_id(session=session, order_id=order_id, for_update=True)
        if order is None:
            return None

        now = datetime.now(settings.tz)
        external_1c_id = data.external_1c_id or order.external_1c_id
        order = await order_repository.update_sync_success(
            session=session,
            order=order,
            external_1c_id=external_1c_id,
            last_sync_at=now,
            sync_status=_status_after_confirmation(order, data.message, data.source_updated_at),
        )
        response = OneCOrderSyncResponse(
            order_id=order.id,
            order_number=order.order_number,
            sync_status=order.sync_status,
            external_1c_id=order.external_1c_id,
            last_sync_at=order.last_sync_at,
        )
        await integration_log_repository.create(
            session=session,
            system="1c",
            entity_type="orders",
            entity_id=order.id,
            action="inbound_mark_synced",
            status="success" if order.sync_status == "synced" else "partial",
            request_payload={
                "direction": "inbound",
                "order_id": order.id,
                "external_1c_id": data.external_1c_id,
                "message": data.message,
            },
            response_payload=response.model_dump(mode="json"),
            error_message=None if order.sync_status == "synced" else "Заказ изменился во время обмена и остался в очереди",
        )
        await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

        await order_cache_service.invalidate_order(
            redis_service=redis_service,
            user_id=order.user_id,
            order_id=order.id,
        )
        return response

    async def mark_order_sync_error(
        self,
        *,
        session,
        redis_service,
        order_id: int,
        data: OneCOrderSyncErrorRequest,
        commiter,
        order_repository,
        integration_log_repository,
        order_cache_service,
        admin_order_cache_service,
    ) -> OneCOrderSyncResponse | None:
        order = await order_repository.get_by_id(session=session, order_id=order_id, for_update=True)
        if order is None:
            return None

        if data.source_updated_at is None or order.updated_date == data.source_updated_at:
            order = await order_repository.update_sync_error(
                session=session,
                order=order,
                sync_error=data.error,
                sync_error_code=data.error_code,
                last_sync_at=datetime.now(settings.tz),
            )
        response = OneCOrderSyncResponse(
            order_id=order.id,
            order_number=order.order_number,
            sync_status=order.sync_status,
            external_1c_id=order.external_1c_id,
            sync_error=order.sync_error,
            sync_error_code=getattr(order, "sync_error_code", None),
            last_sync_at=order.last_sync_at,
        )
        await integration_log_repository.create(
            session=session,
            system="1c",
            entity_type="orders",
            entity_id=order.id,
            action="inbound_sync_error",
            status="error",
            request_payload={
                "direction": "inbound",
                "order_id": order.id,
                "error": data.error,
                "error_code": data.error_code,
            },
            response_payload=response.model_dump(mode="json"),
            error_message=data.error,
        )
        await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

        await admin_order_cache_service.invalidate_order(
            redis_service=redis_service,
            order_id=order.id,
        )
        await order_cache_service.invalidate_order(
            redis_service=redis_service,
            user_id=order.user_id,
            order_id=order.id,
        )
        return response


class CategorySyncService:
    async def upsert_categories_from_1c(
        self,
        *,
        session,
        data: OneCCategoryImportRequest,
        category_repository,
    ) -> OneCImportResultResponse:
        await category_repository.lock_tree(session=session)
        now = datetime.now(settings.tz)
        external_ids = {item.external_1c_id for item in data.items}
        parent_external_ids = {
            item.parent_external_1c_id
            for item in data.items
            if item.parent_external_1c_id is not None
        }
        existing_categories = await category_repository.get_by_external_1c_ids(
            session=session,
            external_1c_ids=external_ids | parent_external_ids,
        )
        categories_by_external_id = {
            category.external_1c_id: category
            for category in existing_categories
            if category.external_1c_id is not None
        }

        candidate_slugs = {self._target_slug(item=item) for item in data.items}
        slug_categories = await category_repository.get_by_slugs(session=session, slugs=candidate_slugs)
        taken_slugs = {
            category.slug: category.external_1c_id
            for category in slug_categories
        }

        errors: list[OneCImportItemErrorResponse] = []
        skipped = 0
        create_payloads: list[dict] = []
        update_categories = []
        process_items: list[OneCCategoryImportItem] = []

        payload_external_ids = {item.external_1c_id for item in data.items}
        seen_external_ids: set[str] = set()
        for item in data.items:
            if item.external_1c_id in seen_external_ids:
                skipped += 1
                errors.append(
                    OneCImportItemErrorResponse(
                        external_1c_id=item.external_1c_id,
                        message="Дублирующийся external_1c_id в batch",
                        field="external_1c_id",
                    ),
                )
                continue
            seen_external_ids.add(item.external_1c_id)

            parent = categories_by_external_id.get(item.parent_external_1c_id)
            if item.parent_external_1c_id and (
                (parent is not None and parent.is_deleted)
                or (parent is None and item.parent_external_1c_id not in payload_external_ids)
            ):
                skipped += 1
                errors.append(
                    OneCImportItemErrorResponse(
                        external_1c_id=item.external_1c_id,
                        message="Родительская категория не найдена",
                        field="parent_external_1c_id",
                    ),
                )
                continue

            category = categories_by_external_id.get(item.external_1c_id)
            slug = self._resolve_slug(
                item=item,
                category=category,
                taken_slugs=taken_slugs,
            )
            taken_slugs[slug] = item.external_1c_id
            process_items.append(item)

            if category is None:
                create_payloads.append(
                    {
                        "external_1c_id": item.external_1c_id,
                        "name": item.name,
                        "slug": slug,
                        "parent_id": None,
                        "sort_order": item.sort_order,
                        "is_active": item.is_active,
                        "sync_status": "synced",
                        "last_sync_at": now,
                    },
                )
                continue

            category.name = item.name
            category.slug = slug
            category.is_active = item.is_active
            category.sort_order = item.sort_order
            category.sync_status = "synced"
            category.last_sync_at = now
            update_categories.append(category)

        created_categories = await category_repository.bulk_create(session=session, items=create_payloads)
        for category in created_categories:
            categories_by_external_id[category.external_1c_id] = category

        updates_by_id = {}
        for item in process_items:
            category = categories_by_external_id[item.external_1c_id]
            parent_id = None
            if item.parent_external_1c_id is not None:
                parent = categories_by_external_id.get(item.parent_external_1c_id)
                parent_id = parent.id if parent is not None else None
            if category.parent_id != parent_id:
                updates_by_id[category.id] = {"parent_id": parent_id}

        if updates_by_id:
            await CategoryTreeService().validate_no_cycles(
                session=session,
                category_repository=category_repository,
                updates_by_id=updates_by_id,
            )
        parent_updates = []
        for category in categories_by_external_id.values():
            if category.id in updates_by_id:
                category.parent_id = updates_by_id[category.id]["parent_id"]
                parent_updates.append(category)

        categories_to_update = list({category.id: category for category in update_categories + parent_updates if category.id is not None}.values())
        if categories_to_update:
            await category_repository.bulk_update(session=session, categories=categories_to_update)

        return OneCImportResultResponse(
            created=len(created_categories),
            updated=len({category.id for category in update_categories if category.id is not None}),
            skipped=skipped,
            errors=errors,
        )

    def _target_slug(self, *, item: OneCCategoryImportItem) -> str:
        slug = normalize_slug(item.slug) if item.slug else generate_slug(item.name)
        return slug or f"category-{normalize_slug(item.external_1c_id)}"

    def _resolve_slug(self, *, item: OneCCategoryImportItem, category, taken_slugs: dict[str, str | None]) -> str:
        current_external_id = item.external_1c_id
        target_slug = self._target_slug(item=item)
        if category is not None and not self._can_update_slug(category=category, item=item):
            return category.slug
        slug = target_slug
        suffix = normalize_slug(current_external_id).replace(" ", "-") or "1c"
        counter = 2
        while slug in taken_slugs and taken_slugs[slug] != current_external_id:
            slug = f"{target_slug}-{suffix}"
            if slug in taken_slugs and taken_slugs[slug] != current_external_id:
                slug = f"{target_slug}-{suffix}-{counter}"
                counter += 1
        return slug

    def _can_update_slug(self, *, category, item: OneCCategoryImportItem) -> bool:
        if item.slug is not None:
            return True
        return category.slug == generate_slug(category.name)


class SlugService:
    async def generate_unique_slug(
        self,
        *,
        session,
        product_repository,
        name: str,
        external_1c_id: str,
        taken_slugs: dict[str, str | None] | None = None,
        checked: set[str] | None = None,
    ) -> str:
        base_slug = generate_slug(name) or f"product-{normalize_slug(external_1c_id)}"
        taken_slugs = taken_slugs if taken_slugs is not None else {}
        checked = checked if checked is not None else set()
        suffix = normalize_slug(external_1c_id).replace(" ", "-") or "1c"
        slug = base_slug
        counter = 1
        while True:
            if slug not in taken_slugs and slug not in checked:
                existing = await product_repository.get_by_slugs(session=session, slugs={slug})
                taken_slugs.update({p.slug: p.external_1c_id for p in existing})
                checked.add(slug)
            if slug not in taken_slugs or taken_slugs[slug] == external_1c_id:
                taken_slugs[slug] = external_1c_id
                return slug
            slug = f"{base_slug}-{suffix}" if counter == 1 else f"{base_slug}-{suffix}-{counter}"
            counter += 1


class ProductSyncService:
    async def upsert_products_from_1c(
        self,
        *,
        session,
        data: OneCProductImportRequest,
        product_repository,
        category_repository,
        slug_service: SlugService,
    ) -> OneCImportResultResponse:
        now = datetime.now(settings.tz)
        product_external_ids = {item.external_1c_id for item in data.items}
        category_external_ids = {
            item.category_external_1c_id
            for item in data.items
            if item.category_external_1c_id is not None
        }
        if category_external_ids:
            await category_repository.lock_tree(session=session)
        existing_products = await product_repository.get_by_external_1c_ids(
            session=session,
            external_1c_ids=product_external_ids,
        )
        products_by_external_id = {
            product.external_1c_id: product
            for product in existing_products
            if product.external_1c_id is not None
        }
        categories = await category_repository.get_by_external_1c_ids(
            session=session,
            external_1c_ids=category_external_ids,
        )
        categories_by_external_id = {
            category.external_1c_id: category
            for category in categories
            if category.external_1c_id is not None
        }

        candidate_slugs = set()
        for item in data.items:
            base = generate_slug(item.name) or f"product-{normalize_slug(item.external_1c_id)}"
            suffix = normalize_slug(item.external_1c_id).replace(" ", "-") or "1c"
            candidate_slugs.update((base, f"{base}-{suffix}"))
        slug_products = await product_repository.get_by_slugs(session=session, slugs=candidate_slugs)
        taken_slugs = {
            product.slug: product.external_1c_id
            for product in slug_products
        }

        errors: list[OneCImportItemErrorResponse] = []
        skipped = 0
        create_payloads: list[dict] = []
        update_products = []
        seen_external_ids: set[str] = set()

        for item in data.items:
            if item.external_1c_id in seen_external_ids:
                skipped += 1
                errors.append(
                    OneCImportItemErrorResponse(
                        external_1c_id=item.external_1c_id,
                        message="Дублирующийся external_1c_id в batch",
                        field="external_1c_id",
                    ),
                )
                continue
            seen_external_ids.add(item.external_1c_id)

            category_id = None
            if item.category_external_1c_id is not None:
                category = categories_by_external_id.get(item.category_external_1c_id)
                if category is None or category.is_deleted:
                    skipped += 1
                    errors.append(
                        OneCImportItemErrorResponse(
                            external_1c_id=item.external_1c_id,
                            message="Категория из 1С не найдена",
                            field="category_external_1c_id",
                        ),
                    )
                    continue
                category_id = category.id

            product = products_by_external_id.get(item.external_1c_id)
            if product is None:
                slug = await slug_service.generate_unique_slug(
                    session=session,
                    product_repository=product_repository,
                    name=item.name,
                    external_1c_id=item.external_1c_id,
                    taken_slugs=taken_slugs, checked=candidate_slugs,
                )
                create_payloads.append(
                    {
                        "external_1c_id": item.external_1c_id,
                        "name": item.name,
                        "slug": slug,
                        "article": item.sku,
                        "barcode": item.barcode,
                        "category_id": category_id,
                        "unit": item.unit,
                        "product_type": item.product_type,
                        "quantity_step": item.quantity_step,
                        "min_quantity": item.min_quantity,
                        "price": Decimal("0"),
                        "is_active": item.is_active,
                        "is_available": item.is_available,
                        "sync_status": "synced",
                        "last_sync_at": now,
                        "source": "1c",
                    },
                )
                continue

            if self._can_update_slug(product=product):
                product.slug = await slug_service.generate_unique_slug(
                    session=session,
                    product_repository=product_repository,
                    name=item.name,
                    external_1c_id=item.external_1c_id,
                    taken_slugs=taken_slugs, checked=candidate_slugs,
                )
            product.name = item.name
            product.article = item.sku
            product.barcode = item.barcode
            if not (item.preserve_existing_category and item.category_external_1c_id is None):
                product.category_id = category_id
            product.unit = item.unit
            product.product_type = item.product_type
            product.quantity_step = item.quantity_step
            product.min_quantity = item.min_quantity
            product.is_active = item.is_active
            product.is_available = item.is_available
            product.sync_status = "synced"
            product.last_sync_at = now
            product.source = "1c"
            update_products.append(product)

        created_products = await product_repository.bulk_create(session=session, items=create_payloads)
        if update_products:
            await product_repository.bulk_update(session=session, products=update_products)

        return OneCImportResultResponse(
            created=len(created_products),
            updated=len({product.id for product in update_products if product.id is not None}),
            skipped=skipped,
            errors=errors,
        )

    def _can_update_slug(self, *, product) -> bool:
        return product.slug == generate_slug(product.name)


class ProductPriceSyncService:
    async def update_prices_from_1c(
        self,
        *,
        session,
        data: OneCPriceImportRequest,
        product_repository,
        product_price_history_repository,
    ) -> OneCImportResultResponse:
        now = datetime.now(settings.tz)
        product_external_ids = {item.product_external_1c_id for item in data.items}
        products = await product_repository.get_by_external_1c_ids(
            session=session,
            external_1c_ids=product_external_ids,
        )
        if isinstance(session, AsyncSession) and products:
            await product_repository.get_by_ids(
                session=session, product_ids=[product.id for product in products], for_update=True,
            )
        products_by_external_id = {
            product.external_1c_id: product
            for product in products
            if product.external_1c_id is not None
        }

        errors: list[OneCImportItemErrorResponse] = []
        skipped = 0
        updated_products = []
        history_payloads: list[dict] = []
        seen_external_ids: set[tuple[str, str | None]] = set()
        updated_store_products: set[int] = set()
        prices = []
        point_ids = {item.warehouse_external_1c_id for item in data.items if item.warehouse_external_1c_id}
        points = await PickupPointRepository().get_by_external_ids(session=session, ids=point_ids)

        for item in data.items:
            item_errors = self._validate_item(item=item)
            if item_errors:
                skipped += 1
                errors.extend(item_errors)
                continue
            batch_key = (item.product_external_1c_id, item.warehouse_external_1c_id)
            if batch_key in seen_external_ids:
                skipped += 1
                errors.append(
                    OneCImportItemErrorResponse(
                        product_external_1c_id=item.product_external_1c_id,
                        message="Дублирующийся product_external_1c_id в batch",
                        field="product_external_1c_id",
                    ),
                )
                continue
            seen_external_ids.add(batch_key)

            product = products_by_external_id.get(item.product_external_1c_id)
            if product is None:
                skipped += 1
                errors.append(
                    OneCImportItemErrorResponse(
                        product_external_1c_id=item.product_external_1c_id,
                        message="Товар не найден",
                        field="product_external_1c_id",
                    ),
                )
                continue

            if item.warehouse_external_1c_id is not None:
                point = points.get(item.warehouse_external_1c_id)
                if point is None or not point.is_active or point.is_deleted:
                    skipped += 1
                    errors.append(OneCImportItemErrorResponse(
                        product_external_1c_id=item.product_external_1c_id,
                        message="Магазин не найден или недоступен", field="warehouse_external_1c_id",
                    ))
                    continue
                if item.currency != product.currency:
                    skipped += 1
                    errors.append(OneCImportItemErrorResponse(
                        product_external_1c_id=item.product_external_1c_id,
                        message="Валюта цены филиала должна совпадать с валютой товара", field="currency",
                    ))
                    continue
                prices.append({
                    "product_id": product.id, "pickup_point_id": point.id,
                    "price": item.price, "old_price": item.old_price, "price_updated_at": now,
                })
                updated_store_products.add(product.id)
                continue

            previous_price = product.price
            if previous_price != item.price:
                history_payloads.append(
                    {
                        "product_id": product.id,
                        "old_price": previous_price,
                        "new_price": item.price,
                        "source": "1c",
                        "changed_at": now,
                    },
                )
            product.price = item.price
            product.old_price = item.old_price
            product.currency = item.currency
            product.price_updated_at = now
            product.sync_status = "synced"
            product.last_sync_at = now
            updated_products.append(product)

        if updated_products:
            await product_repository.bulk_update_prices(session=session, products=updated_products)
        if prices:
            await ProductStockRepository().import_prices(session=session, rows=prices)
        if history_payloads:
            await product_price_history_repository.bulk_create(session=session, items=history_payloads)

        return OneCImportResultResponse(
            updated=len({product.id for product in updated_products if product.id is not None} | updated_store_products),
            skipped=skipped,
            errors=errors,
        )

    def _validate_item(self, *, item: OneCPriceImportItem) -> list[OneCImportItemErrorResponse]:
        errors: list[OneCImportItemErrorResponse] = []
        if item.price < 0:
            errors.append(
                OneCImportItemErrorResponse(
                    product_external_1c_id=item.product_external_1c_id,
                    message="Цена не может быть отрицательной",
                    field="price",
                ),
            )
        if item.old_price is not None and item.old_price < 0:
            errors.append(
                OneCImportItemErrorResponse(
                    product_external_1c_id=item.product_external_1c_id,
                    message="Старая цена не может быть отрицательной",
                    field="old_price",
                ),
            )
        if item.old_price is not None and item.old_price < item.price:
            errors.append(OneCImportItemErrorResponse(
                product_external_1c_id=item.product_external_1c_id,
                message="Старая цена должна быть не меньше текущей", field="old_price",
            ))
        if item.currency not in settings.admin_delivery.supported_currencies:
            errors.append(
                OneCImportItemErrorResponse(
                    product_external_1c_id=item.product_external_1c_id,
                    message="Валюта не поддерживается",
                    field="currency",
                ),
            )
        return errors


class ProductStockSyncService:
    async def update_stocks_from_1c(
        self,
        *,
        session,
        data: OneCStockImportRequest,
        product_repository,
        stock_movement_service,
        stock_movement_repository,
        product_stock_repository=None,
        pickup_point_repository=None,
    ) -> OneCImportResultResponse:
        now = datetime.now(settings.tz)
        product_external_ids = {item.product_external_1c_id for item in data.items}
        products = await product_repository.get_by_external_1c_ids(
            session=session,
            external_1c_ids=product_external_ids,
        )
        if isinstance(session, AsyncSession) and products:
            await product_repository.get_by_ids(
                session=session, product_ids=[product.id for product in products], for_update=True,
            )
        products_by_external_id = {
            product.external_1c_id: product
            for product in products
            if product.external_1c_id is not None
        }

        errors: list[OneCImportItemErrorResponse] = []
        skipped = 0
        updated_products = []
        movement_payloads: list[dict] = []
        seen_batch_keys: set[tuple[str, str | None]] = set()
        pending_by_snapshot: dict[tuple[int, datetime], dict] = {}
        stock_repository = product_stock_repository or ProductStockRepository()
        point_repository = pickup_point_repository or PickupPointRepository()
        point_ids = {item.warehouse_external_1c_id for item in data.items if item.warehouse_external_1c_id}
        points = await point_repository.get_by_external_ids(session=session, ids=point_ids) if point_ids else {}
        keys = {
            (product.id, point.id) for item in data.items
            if (point := points.get(item.warehouse_external_1c_id)) is not None
            and (product := products_by_external_id.get(item.product_external_1c_id)) is not None
        }
        previous = await stock_repository.get_for_import(session=session, keys=keys) if keys else {}
        stock_rows = []
        aggregate = {}

        for item in data.items:
            item_errors = self._validate_item(item=item)
            if item_errors:
                skipped += 1
                errors.extend(item_errors)
                continue
            batch_key = (item.product_external_1c_id, item.warehouse_external_1c_id)
            if batch_key in seen_batch_keys:
                skipped += 1
                errors.append(
                    OneCImportItemErrorResponse(
                        product_external_1c_id=item.product_external_1c_id,
                        message="Дублирующийся product_external_1c_id в batch",
                        field="product_external_1c_id",
                    ),
                )
                continue
            seen_batch_keys.add(batch_key)

            product = products_by_external_id.get(item.product_external_1c_id)
            if product is None:
                skipped += 1
                errors.append(
                    OneCImportItemErrorResponse(
                        product_external_1c_id=item.product_external_1c_id,
                        message="Товар не найден",
                        field="product_external_1c_id",
                    ),
                )
                continue

            if item.warehouse_external_1c_id:
                pickup_point = points.get(item.warehouse_external_1c_id)
                if pickup_point is None or not pickup_point.is_active or pickup_point.is_deleted:
                    skipped += 1
                    errors.append(OneCImportItemErrorResponse(
                        product_external_1c_id=item.product_external_1c_id,
                        message="Магазин не найден или недоступен", field="warehouse_external_1c_id",
                    ))
                    continue
                previous_store_stock = previous.get((product.id, pickup_point.id))
                if (
                    item.deduct_unmirrored_site_orders and previous_store_stock is not None
                    and previous_store_stock.stock_updated_at is not None
                    and item.source_snapshot_at < previous_store_stock.stock_updated_at
                ):
                    skipped += 1
                    continue
                stock_quantity = item.stock_quantity
                reserved_quantity = item.reserved_quantity
                if item.deduct_unmirrored_site_orders:
                    snapshot_key = (pickup_point.id, item.source_snapshot_at)
                    if snapshot_key not in pending_by_snapshot:
                        pending_by_snapshot[snapshot_key] = await OrderItemRepository().get_unmirrored_reservations(
                            session=session, product_ids=[p.id for p in products],
                            store_id=pickup_point.id, snapshot_at=item.source_snapshot_at,
                        )
                    pending_quantity = pending_by_snapshot[snapshot_key].get(product.id, Decimal(0))
                    stock_quantity = max(Decimal(0), stock_quantity - pending_quantity)
                    reserved_quantity = (reserved_quantity or Decimal(0)) + pending_quantity
                previous_quantity = previous_store_stock.stock_quantity if previous_store_stock else Decimal("0")
                if previous_quantity != stock_quantity:
                    movement_payloads.append({
                        "product_id": product.id, "user_id": None, "operation": "set",
                        "quantity": stock_quantity, "previous_stock_quantity": previous_quantity,
                        "new_stock_quantity": stock_quantity, "old_quantity": previous_quantity,
                        "new_quantity": stock_quantity, "low_stock_threshold": product.low_stock_threshold,
                        "source": "1c", "warehouse_external_1c_id": item.warehouse_external_1c_id,
                        "created_at": now, "reason": "1C warehouse stock import",
                    })
                stock_rows.append({
                    "product_id": product.id, "pickup_point_id": pickup_point.id,
                    "stock_quantity": stock_quantity, "low_stock_threshold": product.low_stock_threshold,
                    "stock_updated_at": now,
                    **({"reserved_quantity": reserved_quantity} if reserved_quantity is not None else {}),
                })
                aggregate[product.id] = product
                continue

            aggregate.pop(product.id, None)
            previous_stock_quantity = product.stock_quantity
            if previous_stock_quantity != item.stock_quantity:
                movement_payloads.append(
                    {
                        "product_id": product.id,
                        "user_id": None,
                        "operation": "set",
                        "quantity": item.stock_quantity,
                        "previous_stock_quantity": previous_stock_quantity,
                        "new_stock_quantity": item.stock_quantity,
                        "old_quantity": previous_stock_quantity,
                        "new_quantity": item.stock_quantity,
                        "low_stock_threshold": product.low_stock_threshold,
                        "source": "1c",
                        "warehouse_external_1c_id": item.warehouse_external_1c_id,
                        "created_at": now,
                        "reason": "1C stock import",
                    },
                )

            product.stock_quantity = item.stock_quantity
            product.reserved_quantity = item.reserved_quantity if item.reserved_quantity is not None else 0
            product.stock_updated_at = now
            product.last_sync_at = now
            if settings.one_c.auto_availability_from_stock:
                if item.stock_quantity <= 0:
                    product.is_available = False
                elif product.is_active:
                    product.is_available = True
            updated_products.append(product)

        if stock_rows:
            totals = await stock_repository.import_stocks(session=session, rows=stock_rows)
            for product_id, product in aggregate.items():
                product.stock_quantity, product.reserved_quantity = totals[product_id]
                product.is_available = product.stock_quantity > 0
                product.stock_updated_at = now
                updated_products.append(product)
        if updated_products:
            await product_repository.bulk_update_stocks(session=session, products=updated_products)
        if movement_payloads:
            await stock_movement_service.create_bulk(
                session=session,
                stock_movement_repository=stock_movement_repository,
                items=movement_payloads,
            )

        return OneCImportResultResponse(
            updated=len({product.id for product in updated_products if product.id is not None}),
            skipped=skipped,
            errors=errors,
        )

    def _validate_item(self, *, item: OneCStockImportItem) -> list[OneCImportItemErrorResponse]:
        errors: list[OneCImportItemErrorResponse] = []
        if item.stock_quantity < 0:
            errors.append(
                OneCImportItemErrorResponse(
                    product_external_1c_id=item.product_external_1c_id,
                    message="Остаток не может быть отрицательным",
                    field="stock_quantity",
                ),
            )
        if item.reserved_quantity is not None and item.reserved_quantity < 0:
            errors.append(
                OneCImportItemErrorResponse(
                    product_external_1c_id=item.product_external_1c_id,
                    message="Резерв не может быть отрицательным",
                    field="reserved_quantity",
                ),
            )
        return errors


class ImageDownloadService:
    async def download(self, *, image_url: str, max_size_bytes: int) -> tuple[bytes, str | None, str | None]:
        request = Request(image_url, method="GET")
        try:
            with urlopen(request, timeout=20) as response:
                content = response.read(max_size_bytes + 1)
                content_type = response.headers.get_content_type()
        except (HTTPError, URLError, OSError) as error:
            raise ValueError("Не удалось скачать изображение") from error
        filename = Path(unquote(urlparse(image_url).path)).name or None
        return content, content_type, filename


class ProductImageSyncService:
    def __init__(self) -> None:
        self.changed_products: list = []

    async def import_images_from_1c(
        self,
        *,
        session,
        data: OneCImageImportRequest,
        product_repository,
        product_image_repository,
        upload_repository,
        storage_service,
        image_download_service: ImageDownloadService,
    ) -> OneCImportResultResponse:
        self.changed_products = []
        product_external_ids = {item.product_external_1c_id for item in data.items}
        products = await product_repository.get_by_external_1c_ids(
            session=session,
            external_1c_ids=product_external_ids,
        )
        products_by_external_id = {
            product.external_1c_id: product
            for product in products
            if product.external_1c_id is not None
        }

        errors: list[OneCImportItemErrorResponse] = []
        created = 0
        updated = 0
        skipped = 0

        images = await product_image_repository.get_for_import(
            session=session, product_ids={product.id for product in products},
            image_ids={item.image_external_1c_id for item in data.items if item.image_external_1c_id},
        )
        by_external_id = {image.image_external_1c_id: image for image in images if image.image_external_1c_id}
        by_product = {}
        for image in images:
            by_product.setdefault(image.product_id, []).append(image)

        for item in data.items:
            item_errors = self._validate_item(item=item)
            if item_errors:
                skipped += 1
                errors.extend(item_errors)
                continue

            product = products_by_external_id.get(item.product_external_1c_id)
            if product is None:
                skipped += 1
                errors.append(
                    OneCImportItemErrorResponse(
                        product_external_1c_id=item.product_external_1c_id,
                        message="Товар не найден",
                        field="product_external_1c_id",
                    ),
                )
                continue

            existing_image = by_external_id.get(item.image_external_1c_id)
            product_images = by_product.setdefault(product.id, [])
            has_main_image = any(image.is_main for image in product_images)
            should_be_main = item.is_main or not has_main_image

            if existing_image is not None:
                if should_be_main:
                    for image in product_images:
                        image.is_main = False
                await product_image_repository.update(
                    session=session,
                    image=existing_image,
                    sort_order=item.sort_order,
                    is_main=should_be_main,
                )
                updated += 1
                self.changed_products.append(product)
                continue

            try:
                file_id, image_url, external_url = await self._resolve_image_storage(
                    session=session,
                    item=item,
                    upload_repository=upload_repository,
                    storage_service=storage_service,
                    image_download_service=image_download_service,
                )
            except ValueError as error:
                skipped += 1
                errors.append(
                    OneCImportItemErrorResponse(
                        product_external_1c_id=item.product_external_1c_id,
                        message=str(error),
                    ),
                )
                continue

            if should_be_main:
                for image in product_images:
                    image.is_main = False
            new_image = await product_image_repository.create(
                session=session,
                product_id=product.id,
                file_id=file_id,
                url=image_url,
                sort_order=item.sort_order,
                is_main=should_be_main,
                image_external_1c_id=item.image_external_1c_id,
                external_url=external_url,
            )
            product_images.append(new_image)
            if item.image_external_1c_id:
                by_external_id[item.image_external_1c_id] = new_image
            created += 1
            self.changed_products.append(product)

        return OneCImportResultResponse(
            created=created,
            updated=updated,
            skipped=skipped,
            errors=errors,
        )

    def _validate_item(self, *, item: OneCImageImportItem) -> list[OneCImportItemErrorResponse]:
        errors: list[OneCImportItemErrorResponse] = []
        if item.sort_order < 0:
            errors.append(
                OneCImportItemErrorResponse(
                    product_external_1c_id=item.product_external_1c_id,
                    message="sort_order не может быть отрицательным",
                    field="sort_order",
                ),
            )
        if item.image_url is None and item.content_base64 is None:
            errors.append(
                OneCImportItemErrorResponse(
                    product_external_1c_id=item.product_external_1c_id,
                    message="Нужно передать image_url или content_base64",
                ),
            )
        if item.content_base64 is not None and item.filename is None:
            errors.append(
                OneCImportItemErrorResponse(
                    product_external_1c_id=item.product_external_1c_id,
                    message="filename обязателен для content_base64",
                    field="filename",
                ),
            )
        return errors

    async def _resolve_image_storage(
        self,
        *,
        session,
        item: OneCImageImportItem,
        upload_repository,
        storage_service,
        image_download_service: ImageDownloadService,
    ) -> tuple[int | None, str, str | None]:
        if item.image_url is not None and not settings.one_c.download_images:
            return None, item.image_url, item.image_url

        if item.content_base64 is not None:
            try:
                content = base64.b64decode(item.content_base64, validate=True)
            except (binascii.Error, ValueError) as error:
                raise ValueError("Некорректный base64") from error
            filename = item.filename
            mime_type = detect_mime_type(content)
        else:
            content, header_mime_type, downloaded_filename = await image_download_service.download(
                image_url=item.image_url,
                max_size_bytes=settings.media.max_image_size_mb * 1024 * 1024,
            )
            filename = item.filename or downloaded_filename
            detected_mime_type = detect_mime_type(content)
            mime_type = detected_mime_type or header_mime_type

        if filename is None:
            raise ValueError("filename обязателен")
        max_size_bytes = settings.media.max_image_size_mb * 1024 * 1024
        try:
            validate_file_size(content=content, max_size_bytes=max_size_bytes)
        except Exception as error:
            raise ValueError("Файл слишком большой") from error
        if mime_type not in settings.media.allowed_image_type_set:
            raise ValueError("Тип изображения не поддерживается")
        detected_mime_type = detect_mime_type(content)
        if detected_mime_type is None or detected_mime_type != mime_type:
            raise ValueError("Некорректное изображение")
        extension = get_file_extension(filename)
        if extension not in settings.media.allowed_image_extension_set:
            raise ValueError("Расширение изображения не поддерживается")

        try:
            webp_content, mime_type, extension = convert_image_to_webp(content, original_content_type=mime_type)
        except UploadInvalidImageError as error:
            raise ValueError("Некорректное изображение") from error
        stored_filename = generate_safe_filename(extension=extension, entity_type="product")
        saved_url, storage_type = await storage_service.save_file(stored_filename=stored_filename, content=webp_content)
        upload = await upload_repository.create(
            session=session,
            original_filename=filename,
            stored_filename=stored_filename,
            mime_type=mime_type,
            size=len(webp_content),
            storage_type=storage_type,
            url=saved_url,
            entity_type="product",
            uploaded_by=None,
        )
        return upload.id, saved_url, None


class IntegrationLogService:
    async def create_log(
        self,
        *,
        session,
        integration_log_repository,
        status: str,
        request_payload: dict | None,
        response_payload: dict | None,
        entity_type: str = "categories",
        error_message: str | None = None,
    ) -> None:
        await integration_log_repository.create(
            session=session,
            system="1c",
            entity_type=entity_type,
            entity_id=0,
            action="inbound_import",
            status=status,
            request_payload=request_payload,
            response_payload=response_payload,
            error_message=error_message,
        )


class IntegrationJobService:
    async def create_job(
        self,
        *,
        session,
        integration_job_repository,
        job_type: str,
        started_by: int,
        full_sync: bool,
    ):
        return await integration_job_repository.create(
            session=session,
            type=job_type,
            status="started",
            started_by=started_by,
            full_sync=full_sync,
            started_at=datetime.now(settings.tz),
        )

    async def finish_job(
        self,
        *,
        session,
        integration_job_repository,
        job,
        status: str,
        result_payload: dict | None = None,
        error_message: str | None = None,
    ):
        return await integration_job_repository.update_status(
            session=session,
            job=job,
            status=status,
            finished_at=datetime.now(settings.tz),
            result_payload=result_payload,
            error_message=error_message,
        )


class OneCImportService:
    async def import_categories(
        self,
        *,
        session,
        redis_service,
        data: OneCCategoryImportRequest,
        commiter,
        category_repository,
        integration_log_repository,
        category_sync_service: CategorySyncService,
        integration_log_service: IntegrationLogService,
        category_cache_service,
        admin_category_cache_service,
        product_cache_service,
    ) -> OneCImportResultResponse:
        result = await category_sync_service.upsert_categories_from_1c(
            session=session,
            data=data,
            category_repository=category_repository,
        )
        status = _sync_result_status(accepted=result.created + result.updated, errors=len(result.errors))
        await integration_log_service.create_log(
            session=session,
            integration_log_repository=integration_log_repository,
            status=status,
            request_payload=data.model_dump(mode="json"),
            response_payload=result.model_dump(),
        )
        await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

        await category_cache_service.invalidate_all(redis_service=redis_service)
        await admin_category_cache_service.invalidate_all(redis_service=redis_service)
        await product_cache_service.invalidate_lists(redis_service=redis_service)
        return result

    async def import_products(
        self,
        *,
        session,
        redis_service,
        data: OneCProductImportRequest,
        commiter,
        product_repository,
        category_repository,
        integration_log_repository,
        product_sync_service: ProductSyncService,
        slug_service: SlugService,
        integration_log_service: IntegrationLogService,
        product_cache_service,
        admin_product_cache_service,
        category_cache_service,
    ) -> OneCImportResultResponse:
        result = await product_sync_service.upsert_products_from_1c(
            session=session,
            data=data,
            product_repository=product_repository,
            category_repository=category_repository,
            slug_service=slug_service,
        )
        status = _sync_result_status(accepted=result.created + result.updated, errors=len(result.errors))
        await integration_log_service.create_log(
            session=session,
            integration_log_repository=integration_log_repository,
            status=status,
            request_payload=data.model_dump(mode="json"),
            response_payload=result.model_dump(),
            entity_type="products",
        )
        await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

        await product_cache_service.invalidate_all(redis_service=redis_service)
        await admin_product_cache_service.invalidate_all(redis_service=redis_service)
        await category_cache_service.invalidate_tree(redis_service=redis_service)
        return result

    async def import_prices(
        self,
        *,
        session,
        redis_service,
        data: OneCPriceImportRequest,
        commiter,
        product_repository,
        product_price_history_repository,
        integration_log_repository,
        product_price_sync_service: ProductPriceSyncService,
        integration_log_service: IntegrationLogService,
        product_cache_service,
        cart_cache_service,
        admin_product_cache_service,
    ) -> OneCImportResultResponse:
        result = await product_price_sync_service.update_prices_from_1c(
            session=session,
            data=data,
            product_repository=product_repository,
            product_price_history_repository=product_price_history_repository,
        )
        status = _sync_result_status(accepted=result.created + result.updated, errors=len(result.errors))
        await integration_log_service.create_log(
            session=session,
            integration_log_repository=integration_log_repository,
            status=status,
            request_payload=data.model_dump(mode="json"),
            response_payload=result.model_dump(),
            entity_type="product_prices",
        )
        await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

        await product_cache_service.invalidate_all(redis_service=redis_service)
        await cart_cache_service.invalidate_all(redis_service=redis_service)
        await admin_product_cache_service.invalidate_all(redis_service=redis_service)
        return result

    async def import_stocks(
        self,
        *,
        session,
        redis_service,
        data: OneCStockImportRequest,
        commiter,
        product_repository,
        stock_movement_repository,
        integration_log_repository,
        product_stock_sync_service: ProductStockSyncService,
        stock_movement_service,
        integration_log_service: IntegrationLogService,
        product_cache_service,
        cart_cache_service,
        admin_dashboard_cache_service,
        admin_product_cache_service,
        product_stock_repository=None,
        pickup_point_repository=None,
    ) -> OneCImportResultResponse:
        result = await product_stock_sync_service.update_stocks_from_1c(
            session=session,
            data=data,
            product_repository=product_repository,
            stock_movement_service=stock_movement_service,
            stock_movement_repository=stock_movement_repository,
            product_stock_repository=product_stock_repository,
            pickup_point_repository=pickup_point_repository,
        )
        status = _sync_result_status(accepted=result.created + result.updated, errors=len(result.errors))
        await integration_log_service.create_log(
            session=session,
            integration_log_repository=integration_log_repository,
            status=status,
            request_payload=data.model_dump(mode="json"),
            response_payload=result.model_dump(),
            entity_type="product_stocks",
        )
        await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

        await product_cache_service.invalidate_by_stock_changes(redis_service=redis_service, products=[])
        await cart_cache_service.invalidate_all(redis_service=redis_service)
        await admin_dashboard_cache_service.invalidate_low_stock(redis_service=redis_service)
        await admin_product_cache_service.invalidate_all(redis_service=redis_service)
        return result

    async def import_images(
        self,
        *,
        session,
        redis_service,
        data: OneCImageImportRequest,
        commiter,
        product_repository,
        product_image_repository,
        upload_repository,
        integration_log_repository,
        product_image_sync_service: ProductImageSyncService,
        image_download_service: ImageDownloadService,
        storage_service,
        integration_log_service: IntegrationLogService,
        product_cache_service,
        admin_product_cache_service,
    ) -> OneCImportResultResponse:
        result = await product_image_sync_service.import_images_from_1c(
            session=session,
            data=data,
            product_repository=product_repository,
            product_image_repository=product_image_repository,
            upload_repository=upload_repository,
            storage_service=storage_service,
            image_download_service=image_download_service,
        )
        status = _sync_result_status(accepted=result.created + result.updated, errors=len(result.errors))
        await integration_log_service.create_log(
            session=session,
            integration_log_repository=integration_log_repository,
            status=status,
            request_payload=data.model_dump(mode="json", exclude={"items": {"__all__": {"content_base64"}}}),
            response_payload=result.model_dump(),
            entity_type="product_images",
        )
        await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

        changed_by_product_id = {
            product.id: product
            for product in product_image_sync_service.changed_products
            if product.id is not None
        }
        if changed_by_product_id:
            await product_cache_service.invalidate_by_stock_changes(
                redis_service=redis_service, products=list(changed_by_product_id.values()),
            )
            if len(changed_by_product_id) == 1:
                await admin_product_cache_service.invalidate_product(
                    redis_service=redis_service, product_id=next(iter(changed_by_product_id)),
                )
            else:
                await admin_product_cache_service.invalidate_all(redis_service=redis_service)
        return result


class AdminOneCIntegrationService:
    _products_lock_key = "integration:1c:lock:products"
    _prices_lock_key = "integration:1c:lock:prices"
    _stocks_lock_key = "integration:1c:lock:stocks"
    _orders_lock_key = "integration:1c:lock:orders"

    def _check_sync_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:integration_1c:sync" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    def _check_read_permission(self, *, user, permission_service) -> list[str]:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        permissions = permission_service.get_user_permissions(role=user.role)
        if "admin:integration_1c:read" not in permissions:
            raise AdminAuthAccessDeniedError
        return permissions

    async def get_logs(
        self,
        *,
        session,
        redis_service,
        user,
        query: AdminOneCLogsQueryParams,
        permission_service,
        integration_log_repository,
        admin_one_c_integration_cache_service,
    ) -> AdminOneCLogsResponse:
        permissions = self._check_read_permission(user=user, permission_service=permission_service)
        can_read_raw = "admin:integration_1c:read_raw" in permissions
        version = await admin_one_c_integration_cache_service.get_version(redis_service=redis_service)
        query_hash = build_query_hash({**query.model_dump(), "raw": can_read_raw, "version": version})

        cached_response = await admin_one_c_integration_cache_service.get_logs(
            redis_service=redis_service,
            query_hash=query_hash,
        )
        if cached_response is not None:
            return cached_response

        logs = await integration_log_repository.get_list(session=session, query=query)
        total = await integration_log_repository.count(session=session, query=query)
        response = AdminOneCLogsResponse(
            items=[self._build_log_response(log=log, can_read_raw=can_read_raw) for log in logs],
            total=total,
            page=query.page,
            limit=query.limit,
            pages=(total + query.limit - 1) // query.limit,
        )
        await admin_one_c_integration_cache_service.set_logs(
            redis_service=redis_service,
            query_hash=query_hash,
            response=response,
            ttl_seconds=60,
        )
        return response

    async def get_status(
        self,
        *,
        session,
        redis_service,
        user,
        config,
        permission_service,
        one_c_integration_service: OneCIntegrationService,
        integration_log_repository,
        integration_job_repository,
        admin_one_c_integration_cache_service,
    ) -> AdminOneCStatusResponse:
        self._check_read_permission(user=user, permission_service=permission_service)

        version = await admin_one_c_integration_cache_service.get_version(redis_service=redis_service)
        cached_response = await admin_one_c_integration_cache_service.get_status(
            redis_service=redis_service, version=version,
        )
        if cached_response is not None:
            return cached_response

        enabled = bool(config.one_c.sync_enabled)
        api_url_configured = bool(config.one_c.api_url)

        if not enabled:
            response = AdminOneCStatusResponse(
                enabled=False,
                available=False,
                status="disabled",
                api_url_configured=api_url_configured,
                active_jobs_count=0,
            )
            await admin_one_c_integration_cache_service.set_status(
                redis_service=redis_service,
                version=version,
                response=response,
                ttl_seconds=30,
            )
            return response

        available = False
        status = "error"
        health_error: str | None = None
        if api_url_configured:
            try:
                await one_c_integration_service.health_check(timeout_seconds=config.one_c.health_timeout_seconds)
                available = True
                status = "ok"
            except Exception as error:
                health_error = one_c_error_message(error)
        else:
            health_error = "URL API 1С не настроен"

        last_success = await integration_log_repository.get_last_success(session=session)
        last_error = await integration_log_repository.get_last_error(session=session)
        active_jobs_count = await integration_job_repository.count_active(session=session)
        last_products_sync = await integration_log_repository.get_last_success_by_entity_type(session=session, entity_type="products")
        last_prices_sync = await integration_log_repository.get_last_success_by_entity_type(session=session, entity_type="prices")
        last_stocks_sync = await integration_log_repository.get_last_success_by_entity_type(session=session, entity_type="stocks")
        last_orders_sync = await integration_log_repository.get_last_success_by_entity_type(session=session, entity_type="orders")

        response = AdminOneCStatusResponse(
            enabled=True,
            available=available,
            status=status,
            api_url_configured=api_url_configured,
            last_success_sync_at=last_success.created_date if last_success is not None else None,
            last_error_at=last_error.created_date if last_error is not None else None,
            last_error_message=self._build_log_message(log=last_error) if last_error is not None else health_error,
            active_jobs_count=active_jobs_count,
            last_products_sync_at=last_products_sync.created_date if last_products_sync is not None else None,
            last_prices_sync_at=last_prices_sync.created_date if last_prices_sync is not None else None,
            last_stocks_sync_at=last_stocks_sync.created_date if last_stocks_sync is not None else None,
            last_orders_sync_at=last_orders_sync.created_date if last_orders_sync is not None else None,
        )
        await admin_one_c_integration_cache_service.set_status(
            redis_service=redis_service,
            version=version,
            response=response,
            ttl_seconds=30,
        )
        return response

    def _build_log_response(self, *, log, can_read_raw: bool) -> AdminOneCLogItemResponse:
        status = "error" if log.status == "failed" else log.status
        request_payload = self._sanitize_payload(getattr(log, "request_payload", None))
        response_payload = self._sanitize_payload(getattr(log, "response_payload", None))
        response_payload_dict = response_payload if isinstance(response_payload, dict) else {}
        errors_value = response_payload_dict.get("errors")
        error_count = len(errors_value) if isinstance(errors_value, list) else (1 if status == "error" else 0)

        return AdminOneCLogItemResponse(
            id=log.id,
            direction=self._normalize_log_direction(log=log),
            entity_type=self._normalize_log_entity_type(entity_type=log.entity_type),
            status=status,
            message=self._build_log_message(log=log),
            created_count=int(response_payload_dict.get("created") or 0),
            updated_count=int(response_payload_dict.get("updated") or response_payload_dict.get("synced") or 0),
            error_count=int(response_payload_dict.get("errors") if isinstance(response_payload_dict.get("errors"), int) else error_count),
            created_at=log.created_date,
            request_payload=request_payload if can_read_raw else None,
            response_payload=response_payload if can_read_raw else None,
        )

    def _normalize_log_direction(self, *, log) -> str:
        if log.entity_type in {"orders", "order"}:
            return "outbound"
        return "inbound"

    def _normalize_log_entity_type(self, *, entity_type: str) -> str:
        entity_type_map = {
            "product_prices": "prices",
            "prices": "prices",
            "product_stocks": "stocks",
            "stocks": "stocks",
            "product_images": "images",
            "images": "images",
            "order": "orders",
            "orders": "orders",
            "categories": "categories",
            "products": "products",
        }
        return entity_type_map.get(entity_type, entity_type)

    def _build_log_message(self, *, log) -> str | None:
        if log.error_message:
            return self._sanitize_error_message(log.error_message)
        job = f" №{log.entity_id}" if getattr(log, "entity_id", None) else ""
        if log.status in {"error", "failed", "partial"} and log.action in {"inbound_import", "manual_sync_finished"}:
            stage = "Загрузка из 1С" if log.action == "inbound_import" else f"Итог обмена{job}"
            result = "Часть данных не обработана" if log.status == "partial" else "Данные не обработаны"
            return f"{stage} · {result}"
        action_messages = {
            "manual_sync_started": f"Обмен{job} начат",
            "manual_sync_finished": f"Обмен{job} завершён",
            "manual_sync_order": "Заказ отправлен в 1С",
            "inbound_import": "Импорт из 1С",
            "sync_order": "Заказ отправлен в 1С",
            "inbound_mark_synced": "Заказ отмечен синхронизированным",
            "inbound_sync_error": "Ошибка синхронизации заказа",
        }
        return action_messages.get(log.action, log.action)

    def _sanitize_payload(self, payload):
        if payload is None:
            return None
        if isinstance(payload, dict):
            sanitized = {}
            for key, value in payload.items():
                key_lower = str(key).lower()
                if key_lower in {"authorization", "password", "token", "api_token", "secret"} or "password" in key_lower or "token" in key_lower:
                    sanitized[key] = "***"
                else:
                    sanitized[key] = self._sanitize_payload(value)
            return sanitized
        if isinstance(payload, list):
            return [self._sanitize_payload(item) for item in payload]
        if isinstance(payload, str):
            return self._sanitize_error_message(payload)
        return payload

    async def sync_products(
        self,
        *,
        session,
        redis_service,
        user,
        data: AdminOneCSyncRequest,
        commiter,
        config,
        permission_service,
        redis_lock_service,
        one_c_client: OneCClient,
        one_c_import_service: OneCImportService,
        product_sync_service: ProductSyncService,
        slug_service: SlugService,
        integration_job_service: IntegrationJobService,
        integration_log_service: IntegrationLogService,
        integration_job_repository,
        integration_log_repository,
        product_repository,
        category_repository,
        product_cache_service,
        admin_product_cache_service,
        category_cache_service,
    ) -> AdminOneCSyncResponse:
        self._check_sync_permission(user=user, permission_service=permission_service)
        if not config.one_c.sync_enabled or not config.one_c.api_url:
            raise OneCIntegrationDisabledError

        lock_acquired = await redis_lock_service.acquire(
            redis_service=redis_service,
            key=self._products_lock_key,
            ttl_seconds=config.one_c.sync_lock_ttl_seconds,
        )
        if not lock_acquired:
            raise OneCSyncAlreadyRunningError

        job = None
        try:
            job = await integration_job_service.create_job(
                session=session,
                integration_job_repository=integration_job_repository,
                job_type="products",
                started_by=user.id,
                full_sync=data.full_sync,
            )
            await integration_log_repository.create(
                session=session,
                system="1c",
                entity_type="products",
                entity_id=job.id,
                action="manual_sync_started",
                status="started",
                request_payload={"full_sync": data.full_sync},
                response_payload=None,
                error_message=None,
            )
            await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

            products = await one_c_client.fetch_products(full_sync=data.full_sync)
            result = await one_c_import_service.import_products(
                session=session,
                redis_service=redis_service,
                data=products,
                commiter=commiter,
                product_repository=product_repository,
                category_repository=category_repository,
                integration_log_repository=integration_log_repository,
                product_sync_service=product_sync_service,
                slug_service=slug_service,
                integration_log_service=integration_log_service,
                product_cache_service=product_cache_service,
                admin_product_cache_service=admin_product_cache_service,
                category_cache_service=category_cache_service,
            )
            await product_cache_service.invalidate_all(redis_service=redis_service)
            await admin_product_cache_service.invalidate_all(redis_service=redis_service)
            await category_cache_service.invalidate_all(redis_service=redis_service)

            status = _sync_result_status(accepted=result.created + result.updated, errors=len(result.errors))
            result_payload = result.model_dump()
            await integration_job_service.finish_job(
                session=session,
                integration_job_repository=integration_job_repository,
                job=job,
                status=status,
                result_payload=result_payload,
            )
            await integration_log_repository.create(
                session=session,
                system="1c",
                entity_type="products",
                entity_id=job.id,
                action="manual_sync_finished",
                status=status,
                request_payload={"full_sync": data.full_sync},
                response_payload=result_payload,
                error_message=None,
            )
            await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

            return AdminOneCSyncResponse(
                status=status,
                job_id=job.id,
                created=result.created,
                updated=result.updated,
                errors=result.errors,
            )
        except Exception as error:
            await commiter.rollback()
            error_message = one_c_error_message(error)
            if job is not None:
                await integration_job_service.finish_job(
                    session=session,
                    integration_job_repository=integration_job_repository,
                    job=job,
                    status="error",
                    error_message=error_message,
                )
                await integration_log_repository.create(
                    session=session,
                    system="1c",
                    entity_type="products",
                    entity_id=job.id,
                    action="manual_sync_finished",
                    status="error",
                    request_payload={"full_sync": data.full_sync},
                    response_payload=None,
                    error_message=error_message,
                )
                await commit_one_c_changes(commiter=commiter, redis_service=redis_service)
            raise OneCSyncError(error_message) from error
        finally:
            await redis_lock_service.release(redis_service=redis_service, key=self._products_lock_key)

    async def sync_prices(
        self,
        *,
        session,
        redis_service,
        user,
        data: AdminOneCSyncRequest,
        commiter,
        config,
        permission_service,
        redis_lock_service,
        one_c_client: OneCClient,
        one_c_import_service: OneCImportService,
        product_price_sync_service: ProductPriceSyncService,
        integration_job_service: IntegrationJobService,
        integration_log_service: IntegrationLogService,
        integration_job_repository,
        integration_log_repository,
        product_repository,
        product_price_history_repository,
        product_cache_service,
        cart_cache_service,
        discount_cache_service,
        admin_product_cache_service,
    ) -> AdminOneCSyncResponse:
        self._check_sync_permission(user=user, permission_service=permission_service)
        if not config.one_c.sync_enabled or not config.one_c.api_url:
            raise OneCIntegrationDisabledError

        lock_acquired = await redis_lock_service.acquire(
            redis_service=redis_service,
            key=self._prices_lock_key,
            ttl_seconds=config.one_c.sync_lock_ttl_seconds,
        )
        if not lock_acquired:
            raise OneCSyncAlreadyRunningError

        job = None
        try:
            job = await integration_job_service.create_job(
                session=session,
                integration_job_repository=integration_job_repository,
                job_type="prices",
                started_by=user.id,
                full_sync=data.full_sync,
            )
            await integration_log_repository.create(
                session=session,
                system="1c",
                entity_type="product_prices",
                entity_id=job.id,
                action="manual_sync_started",
                status="started",
                request_payload={"full_sync": data.full_sync},
                response_payload=None,
                error_message=None,
            )
            await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

            prices = await one_c_client.fetch_prices(full_sync=data.full_sync)
            result = await one_c_import_service.import_prices(
                session=session,
                redis_service=redis_service,
                data=prices,
                commiter=commiter,
                product_repository=product_repository,
                product_price_history_repository=product_price_history_repository,
                integration_log_repository=integration_log_repository,
                product_price_sync_service=product_price_sync_service,
                integration_log_service=integration_log_service,
                product_cache_service=product_cache_service,
                cart_cache_service=cart_cache_service,
                admin_product_cache_service=admin_product_cache_service,
            )
            await product_cache_service.invalidate_all(redis_service=redis_service)
            await cart_cache_service.invalidate_all(redis_service=redis_service)
            await discount_cache_service.invalidate_products(redis_service=redis_service)
            await admin_product_cache_service.invalidate_all(redis_service=redis_service)

            status = _sync_result_status(accepted=result.created + result.updated, errors=len(result.errors))
            result_payload = result.model_dump()
            await integration_job_service.finish_job(
                session=session,
                integration_job_repository=integration_job_repository,
                job=job,
                status=status,
                result_payload=result_payload,
            )
            await integration_log_repository.create(
                session=session,
                system="1c",
                entity_type="product_prices",
                entity_id=job.id,
                action="manual_sync_finished",
                status=status,
                request_payload={"full_sync": data.full_sync},
                response_payload=result_payload,
                error_message=None,
            )
            await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

            return AdminOneCSyncResponse(
                status=status,
                job_id=job.id,
                updated=result.updated,
                errors=result.errors,
            )
        except Exception as error:
            await commiter.rollback()
            error_message = one_c_error_message(error)
            if job is not None:
                await integration_job_service.finish_job(
                    session=session,
                    integration_job_repository=integration_job_repository,
                    job=job,
                    status="error",
                    error_message=error_message,
                )
                await integration_log_repository.create(
                    session=session,
                    system="1c",
                    entity_type="product_prices",
                    entity_id=job.id,
                    action="manual_sync_finished",
                    status="error",
                    request_payload={"full_sync": data.full_sync},
                    response_payload=None,
                    error_message=error_message,
                )
                await commit_one_c_changes(commiter=commiter, redis_service=redis_service)
            raise OneCSyncError(error_message) from error
        finally:
            await redis_lock_service.release(redis_service=redis_service, key=self._prices_lock_key)

    async def sync_stocks(
        self,
        *,
        session,
        redis_service,
        user,
        data: AdminOneCSyncRequest,
        commiter,
        config,
        permission_service,
        redis_lock_service,
        one_c_client: OneCClient,
        one_c_import_service: OneCImportService,
        product_stock_sync_service: ProductStockSyncService,
        stock_movement_service,
        integration_job_service: IntegrationJobService,
        integration_log_service: IntegrationLogService,
        integration_job_repository,
        integration_log_repository,
        product_repository,
        stock_movement_repository,
        product_cache_service,
        cart_cache_service,
        admin_dashboard_cache_service,
        admin_product_cache_service,
        product_stock_repository=None,
        pickup_point_repository=None,
    ) -> AdminOneCSyncResponse:
        self._check_sync_permission(user=user, permission_service=permission_service)
        if not config.one_c.sync_enabled or not config.one_c.api_url:
            raise OneCIntegrationDisabledError

        lock_acquired = await redis_lock_service.acquire(
            redis_service=redis_service,
            key=self._stocks_lock_key,
            ttl_seconds=config.one_c.sync_lock_ttl_seconds,
        )
        if not lock_acquired:
            raise OneCSyncAlreadyRunningError

        job = None
        try:
            job = await integration_job_service.create_job(
                session=session,
                integration_job_repository=integration_job_repository,
                job_type="stocks",
                started_by=user.id,
                full_sync=data.full_sync,
            )
            await integration_log_repository.create(
                session=session,
                system="1c",
                entity_type="product_stocks",
                entity_id=job.id,
                action="manual_sync_started",
                status="started",
                request_payload={"full_sync": data.full_sync},
                response_payload=None,
                error_message=None,
            )
            await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

            stocks = await one_c_client.fetch_stocks(full_sync=data.full_sync)
            result = await one_c_import_service.import_stocks(
                session=session,
                redis_service=redis_service,
                data=stocks,
                commiter=commiter,
                product_repository=product_repository,
                stock_movement_repository=stock_movement_repository,
                integration_log_repository=integration_log_repository,
                product_stock_sync_service=product_stock_sync_service,
                stock_movement_service=stock_movement_service,
                integration_log_service=integration_log_service,
                product_cache_service=product_cache_service,
                cart_cache_service=cart_cache_service,
                admin_dashboard_cache_service=admin_dashboard_cache_service,
                admin_product_cache_service=admin_product_cache_service,
                product_stock_repository=product_stock_repository,
                pickup_point_repository=pickup_point_repository,
            )
            await product_cache_service.invalidate_by_stock_changes(redis_service=redis_service, products=[])
            await cart_cache_service.invalidate_all(redis_service=redis_service)
            await admin_dashboard_cache_service.invalidate_low_stock(redis_service=redis_service)
            await admin_product_cache_service.invalidate_all(redis_service=redis_service)

            status = _sync_result_status(accepted=result.created + result.updated, errors=len(result.errors))
            result_payload = result.model_dump()
            await integration_job_service.finish_job(
                session=session,
                integration_job_repository=integration_job_repository,
                job=job,
                status=status,
                result_payload=result_payload,
            )
            await integration_log_repository.create(
                session=session,
                system="1c",
                entity_type="product_stocks",
                entity_id=job.id,
                action="manual_sync_finished",
                status=status,
                request_payload={"full_sync": data.full_sync},
                response_payload=result_payload,
                error_message=None,
            )
            await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

            return AdminOneCSyncResponse(
                status=status,
                job_id=job.id,
                updated=result.updated,
                errors=result.errors,
            )
        except Exception as error:
            await commiter.rollback()
            error_message = one_c_error_message(error)
            if job is not None:
                await integration_job_service.finish_job(
                    session=session,
                    integration_job_repository=integration_job_repository,
                    job=job,
                    status="error",
                    error_message=error_message,
                )
                await integration_log_repository.create(
                    session=session,
                    system="1c",
                    entity_type="product_stocks",
                    entity_id=job.id,
                    action="manual_sync_finished",
                    status="error",
                    request_payload={"full_sync": data.full_sync},
                    response_payload=None,
                    error_message=error_message,
                )
                await commit_one_c_changes(commiter=commiter, redis_service=redis_service)
            raise OneCSyncError(error_message) from error
        finally:
            await redis_lock_service.release(redis_service=redis_service, key=self._stocks_lock_key)

    async def sync_orders(
        self,
        *,
        session,
        redis_service,
        user,
        data: AdminOneCOrderSyncRequest,
        commiter,
        config,
        permission_service,
        redis_lock_service,
        one_c_client: OneCClient,
        order_payload_builder: OneCOrderPayloadBuilder,
        integration_job_service: IntegrationJobService,
        integration_job_repository,
        integration_log_repository,
        order_repository,
        order_item_repository,
        payment_repository,
        address_repository,
        pickup_point_repository,
        delivery_time_slot_repository,
        product_repository,
        admin_order_cache_service,
        order_cache_service,
    ) -> AdminOneCOrderSyncResponse:
        self._check_sync_permission(user=user, permission_service=permission_service)
        if not config.one_c.sync_enabled or not config.one_c.api_url:
            raise OneCIntegrationDisabledError

        lock_acquired = await redis_lock_service.acquire(
            redis_service=redis_service,
            key=self._orders_lock_key,
            ttl_seconds=config.one_c.sync_lock_ttl_seconds,
        )
        if not lock_acquired:
            raise OneCSyncAlreadyRunningError

        job = None
        processed = 0
        synced = 0
        errors = 0
        try:
            job = await integration_job_service.create_job(
                session=session,
                integration_job_repository=integration_job_repository,
                job_type="orders",
                started_by=user.id,
                full_sync=False,
            )
            await integration_log_repository.create(
                session=session,
                system="1c",
                entity_type="orders",
                entity_id=job.id,
                action="manual_sync_started",
                status="started",
                request_payload=data.model_dump(mode="json"),
                response_payload=None,
                error_message=None,
            )
            await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

            if data.only_errors:
                orders = await order_repository.get_error_sync(session=session, limit=data.limit)
            else:
                orders = await order_repository.get_pending_sync(session=session, limit=data.limit)

            order_ids = [order.id for order in orders]
            order_items = await order_item_repository.get_by_order_ids(session=session, order_ids=order_ids)
            payments = await payment_repository.get_by_order_ids(session=session, order_ids=order_ids)
            addresses = await address_repository.get_by_ids(
                session=session,
                address_ids=[order.address_id for order in orders if order.address_id is not None],
            )
            pickup_points = await pickup_point_repository.get_by_ids(
                session=session,
                pickup_point_ids=list({getattr(order, "fulfilling_store_id", None) or order.pickup_point_id for order in orders} - {None}),
            )
            delivery_time_slots = await delivery_time_slot_repository.get_by_ids(
                session=session,
                slot_ids=[order.delivery_time_slot_id for order in orders if order.delivery_time_slot_id is not None],
            )
            products = await product_repository.get_by_ids(
                session=session,
                product_ids=list({item.product_id for item in order_items}),
            )

            items_by_order_id: dict[int, list] = {}
            for item in order_items:
                items_by_order_id.setdefault(item.order_id, []).append(item)
            payments_by_order_id = {payment.order_id: payment for payment in payments}
            addresses_by_id = {address.id: address for address in addresses}
            pickup_points_by_id = {pickup_point.id: pickup_point for pickup_point in pickup_points}
            slots_by_id = {slot.id: slot for slot in delivery_time_slots}
            products_by_id = {product.id: product for product in products}

            for order in orders:
                processed += 1
                payload_model = order_payload_builder.build(
                    order=order,
                    order_items=items_by_order_id.get(order.id, []),
                    products_by_id=products_by_id,
                    address=addresses_by_id.get(order.address_id),
                    pickup_point=pickup_points_by_id.get(getattr(order, "fulfilling_store_id", None) or order.pickup_point_id),
                    payment=payments_by_order_id.get(order.id),
                    delivery_time_slot=slots_by_id.get(order.delivery_time_slot_id),
                )
                payload = payload_model.model_dump(mode="json")
                source_updated_at = order.updated_date
                now = datetime.now(settings.tz)
                try:
                    sync_response = await one_c_client.sync_order(payload=payload)
                    external_1c_id = confirmed_order_id(payload=payload, response=sync_response)
                    current = await order_repository.get_by_id(session=session, order_id=order.id, for_update=True)
                    if current is None:
                        raise OneCSyncError("Заказ не найден после отправки в 1С")
                    next_status = _status_after_confirmation(current, _order_operation(payload), source_updated_at)
                    await order_repository.update_sync_success(
                        session=session,
                        order=current,
                        external_1c_id=external_1c_id,
                        last_sync_at=now,
                        sync_status=next_status,
                    )
                    await integration_log_repository.create(
                        session=session,
                        system="1c",
                        entity_type="orders",
                        entity_id=order.id,
                        action="manual_sync_order",
                        status="success" if next_status == "synced" else "partial",
                        request_payload=payload,
                        response_payload=sync_response,
                        error_message=None if next_status == "synced" else "Заказ изменился во время обмена и остался в очереди",
                    )
                    if next_status == "synced":
                        synced += 1
                    else:
                        errors += 1
                except Exception as error:
                    error_message = one_c_error_message(error)
                    current = await order_repository.get_by_id(session=session, order_id=order.id, for_update=True)
                    if current is not None and current.updated_date == source_updated_at:
                        await order_repository.update_sync_error(
                            session=session,
                            order=current,
                            sync_error=error_message,
                            sync_error_code=None,
                            last_sync_at=now,
                        )
                    await integration_log_repository.create(
                        session=session,
                        system="1c",
                        entity_type="orders",
                        entity_id=order.id,
                        action="manual_sync_order",
                        status="error",
                        request_payload=payload,
                        response_payload=None,
                        error_message=error_message,
                    )
                    errors += 1

            status = _sync_result_status(accepted=synced, errors=errors)
            result_payload = {"processed": processed, "synced": synced, "errors": errors}
            await integration_job_service.finish_job(
                session=session,
                integration_job_repository=integration_job_repository,
                job=job,
                status=status,
                result_payload=result_payload,
            )
            await integration_log_repository.create(
                session=session,
                system="1c",
                entity_type="orders",
                entity_id=job.id,
                action="manual_sync_finished",
                status=status,
                request_payload=data.model_dump(mode="json"),
                response_payload=result_payload,
                error_message=None,
            )
            await commit_one_c_changes(commiter=commiter, redis_service=redis_service)

            await admin_order_cache_service.invalidate_all(redis_service=redis_service)
            await order_cache_service.invalidate_all(redis_service=redis_service)

            return AdminOneCOrderSyncResponse(
                status=status,
                job_id=job.id,
                processed=processed,
                synced=synced,
                errors=errors,
            )
        except Exception as error:
            await commiter.rollback()
            error_message = one_c_error_message(error)
            if job is not None:
                await integration_job_service.finish_job(
                    session=session,
                    integration_job_repository=integration_job_repository,
                    job=job,
                    status="error",
                    result_payload={"processed": processed, "synced": synced, "errors": errors},
                    error_message=error_message,
                )
                await integration_log_repository.create(
                    session=session,
                    system="1c",
                    entity_type="orders",
                    entity_id=job.id,
                    action="manual_sync_finished",
                    status="error",
                    request_payload=data.model_dump(mode="json"),
                    response_payload={"processed": processed, "synced": synced, "errors": errors},
                    error_message=error_message,
                )
                await commit_one_c_changes(commiter=commiter, redis_service=redis_service)
            raise OneCSyncError(error_message) from error
        finally:
            await redis_lock_service.release(redis_service=redis_service, key=self._orders_lock_key)

    def _sanitize_error_message(self, message: str) -> str:
        if settings.one_c.api_token:
            return message.replace(settings.one_c.api_token, "***")
        return message
