from decimal import Decimal, ROUND_DOWN
from uuid import UUID
from datetime import datetime, timezone

from source.schemas.pydantic.one_c import (
    OneCOrderPayloadResponse, OneCPriceImportItem, OneCPriceImportRequest,
    OneCProductImportItem, OneCProductImportRequest, OneCStockImportItem, OneCStockImportRequest,
)
from source.schemas.pydantic.one_c_bridge import (
    OneCAvailabilityIssue, OneCAvailabilityRequest, OneCAvailabilityResponse,
    OneCBridgeOrderResponse, OneCBridgeSettings,
)


class OneCBridgeError(Exception):
    pass


class OneCBridgeConflict(OneCBridgeError):
    pass


class OneCBridgeReadOnly(OneCBridgeError):
    pass


def normalize_guid(value) -> str:
    return str(UUID(str(value)))


def allocate_order_amounts(order) -> list[Decimal]:
    """Allocate order-level discounts/points without losing or inventing kopecks."""
    source = [item.final_price for item in order.items]
    total = sum(source)
    target = order.totals.final_price - order.totals.delivery_price
    if target < 0 or target > total or target != target.quantize(Decimal("0.01")):
        raise OneCBridgeConflict("Итог заказа не соответствует стоимости товаров")
    if total == 0:
        return source
    amounts = [(value * target / total).quantize(Decimal("0.01"), rounding=ROUND_DOWN) for value in source]
    cents = int((target - sum(amounts)) * 100)
    for index, value in enumerate(source):
        if cents and amounts[index] < value:
            amounts[index] += Decimal("0.01")
            cents -= 1
    if cents:
        raise OneCBridgeConflict("Не удалось распределить скидку по строкам")
    return amounts


def product_from_row(row: dict, config: OneCBridgeSettings) -> OneCProductImportItem:
    if row["uses_characteristics"]:
        raise OneCBridgeConflict("Товар с характеристиками требует отдельного сопоставления")
    unit = row["unit"].strip().lower().rstrip(".")
    if unit in {"шт", "штука", "штук"}:
        product_type, step, minimum, unit = "piece", Decimal(1), Decimal(1), "шт"
    elif unit in {"кг", "килограмм"}:
        product_type, step, minimum, unit = "weight", config.weight_step, config.weight_min_quantity, "кг"
    else:
        raise OneCBridgeConflict(f"Не поддерживается базовая единица: {unit}")
    return OneCProductImportItem(
        external_1c_id=normalize_guid(row["id"]), name=row["name"], sku=row["sku"] or None,
        barcode=row["barcode"] or None, unit=unit, product_type=product_type,
        quantity_step=step, min_quantity=minimum,
        is_active=not row["deleted"] and not row["excluded"],
        is_available=not row["deleted"] and not row["excluded"],
        preserve_existing_category=True,
    )


class OneCBridgeService:
    """Gateway calls run together on one COM worker; COM objects never cross threads."""

    def __init__(self, config: OneCBridgeSettings, gateway):
        self.config = config
        self.gateway = gateway

    def health(self) -> dict:
        self.gateway.check_configuration()
        return {"status": "ok", "writes_enabled": self.config.writes_enabled}

    def products(self) -> OneCProductImportRequest:
        rows = self.gateway.products(
            limit=self.config.max_products + 1,
            ids=[str(key) for key in self.config.product_ids] or None,
        )
        if len(rows) > self.config.max_products:
            raise OneCBridgeConflict("Каталог превышает размер batch; уменьшите отбор до включения обмена")
        # Fail the whole batch rather than silently omit unsupported products.
        return OneCProductImportRequest(items=[product_from_row(row, self.config) for row in rows])

    def prices(self) -> OneCPriceImportRequest:
        products = self.products().items
        values = self.gateway.values([p.external_1c_id for p in products])
        items = []
        for product in products:
            value = values.get(product.external_1c_id)
            if value is None or value["price"] is None:
                raise OneCBridgeConflict(f"Нет цены в базовой единице: {product.external_1c_id}")
            price = Decimal(str(value["price"]))
            if not price.is_finite() or price < 0 or price != price.quantize(Decimal("0.01")):
                raise OneCBridgeConflict("Цена должна быть неотрицательной и иметь не более двух знаков")
            items.append(OneCPriceImportItem(
                product_external_1c_id=product.external_1c_id,
                warehouse_external_1c_id=str(self.config.warehouse_id), price=price, currency="RUB",
            ))
        return OneCPriceImportRequest(items=items)

    def stocks(self) -> OneCStockImportRequest:
        products = self.products().items
        snapshot_at = datetime.now(timezone.utc)
        values = self.gateway.values([p.external_1c_id for p in products])
        return OneCStockImportRequest(items=[OneCStockImportItem(
            product_external_1c_id=p.external_1c_id,
            warehouse_external_1c_id=str(self.config.warehouse_id),
            stock_quantity=self._available(values[p.external_1c_id]) if p.is_active else Decimal(0),
            reserved_quantity=Decimal(0),
            deduct_unmirrored_site_orders=True, source_snapshot_at=snapshot_at,
        ) for p in products])

    @staticmethod
    def _available(value: dict) -> Decimal:
        return max(Decimal(0), Decimal(str(value["stock"])) - Decimal(str(value["reserved"])))

    def availability(self, request: OneCAvailabilityRequest) -> OneCAvailabilityResponse:
        if request.warehouse_external_1c_id != self.config.warehouse_id:
            raise OneCBridgeConflict("Склад запроса не соответствует настройкам сервиса")
        ids = [str(item.product_external_1c_id) for item in request.items]
        if self.config.product_ids and not set(ids).issubset({str(key) for key in self.config.product_ids}):
            raise OneCBridgeConflict("Товар не включён в настроенный отбор обмена")
        values = self.gateway.values(ids)
        rows = {normalize_guid(r["id"]): r for r in self.gateway.products(ids=ids)}
        issues = []
        for item in request.items:
            key = str(item.product_external_1c_id)
            value, row = values.get(key), rows.get(key)
            quantity = self._available(value) if value is not None else Decimal(0)
            price = Decimal(str(value["price"])) if value and value["price"] is not None else None
            reason = None
            if row is None or row["deleted"] or row["excluded"] or price is None:
                reason = "unavailable"
            else:
                product = product_from_row(row, self.config)
                if item.unit is not None and item.unit != product.unit:
                    reason = "unavailable"
                elif item.quantity < product.min_quantity or item.quantity % product.quantity_step:
                    reason = "invalid_quantity"
                elif price != item.price:
                    reason = "price_changed"
                elif quantity < item.quantity:
                    reason = "insufficient_stock"
            if reason:
                issues.append(OneCAvailabilityIssue(
                    product_external_1c_id=item.product_external_1c_id, reason=reason,
                    available_quantity=quantity, current_price=price,
                ))
        return OneCAvailabilityResponse(available=not issues, issues=issues)

    def sync_order(self, order: OneCOrderPayloadResponse) -> OneCBridgeOrderResponse:
        if not self.config.writes_enabled:
            raise OneCBridgeReadOnly("Запись заказов в 1С отключена")
        if order.id <= 0 or order.status in {"draft", "pending_payment"}:
            raise OneCBridgeConflict("Заказ ещё не готов к передаче в 1С")
        if order.delivery.warehouse_external_1c_id != str(self.config.warehouse_id):
            raise OneCBridgeConflict("В заказе отсутствует корректный идентификатор склада")
        if not order.items or len(order.items) > 200:
            raise OneCBridgeConflict("Недопустимое количество строк заказа")
        if len({i.product_external_1c_id for i in order.items}) != len(order.items):
            raise OneCBridgeConflict("В заказе повторяется товар")
        for item in order.items:
            if item.quantity <= 0 or item.price < 0 or item.final_price < 0:
                raise OneCBridgeConflict("Некорректная цена или количество строки")
            if item.quantity != item.quantity.quantize(Decimal("0.001")) or item.final_price != item.final_price.quantize(Decimal("0.01")):
                raise OneCBridgeConflict("Недопустимая точность количества или суммы")
        if order.status != "cancelled" and order.sync_status != "pending_cancel":
            allocate_order_amounts(order)
            if order.totals.delivery_price and self.config.delivery_service_id is None:
                raise OneCBridgeConflict("Для платной доставки требуется настроить услугу доставки в 1С")
        # The gateway rechecks stock under 1C transaction locks before reserving.
        return self.gateway.sync_order(order, self)
