import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from source.config.settings import settings
from source.errors.auth import OneCSyncError, OrderPriceChangedError, OrderUnavailableItemsError
from source.schemas.pydantic.one_c import OneCStockImportItem, OneCStockImportRequest
from source.services.one_c import OneCIntegrationService, ProductStockSyncService
from source.repositories.order_item import OrderItemRepository


PRODUCT, WAREHOUSE = str(UUID(int=1)), str(UUID(int=2))


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled, expected", [(True, "pending_cancel"), (False, "cancelled")])
async def test_cancel_before_first_acknowledgement(monkeypatch, enabled, expected):
    monkeypatch.setattr(settings.one_c, "sync_enabled", enabled)
    order = SimpleNamespace(sync_status="pending")
    await OneCIntegrationService().mark_order_cancel_pending_sync(order=order)
    assert order.sync_status == expected


@pytest.mark.asyncio
async def test_disabled_checkout_validation_never_contacts_one_c(monkeypatch):
    monkeypatch.setattr(settings.one_c, "checkout_validation_enabled", False)
    send = Mock(side_effect=AssertionError("Network call"))
    monkeypatch.setattr("source.services.one_c.urlopen", send)
    await OneCIntegrationService().validate_checkout(cart_items=[], products_by_id={}, warehouse_external_1c_id=None)
    send.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,exception,message", [
    ("price_changed", OrderPriceChangedError, None),
    ("insufficient_stock", OrderUnavailableItemsError, "Недостаточно товара в магазине"),
    ("unavailable", OrderUnavailableItemsError, "Товар сейчас недоступен"),
    ("invalid_quantity", OrderUnavailableItemsError, "Выберите другое количество"),
])
async def test_checkout_uses_live_response_and_store_mapping(monkeypatch, reason, exception, message):
    monkeypatch.setattr(settings.one_c, "checkout_validation_enabled", True)
    monkeypatch.setattr(settings.one_c, "sync_enabled", True)
    monkeypatch.setattr(settings.one_c, "api_url", "http://localhost:8010")
    monkeypatch.setattr(settings.one_c, "api_token", "test-token")
    requests = []

    def send(request, **kwargs):
        requests.append(json.loads(request.data))
        return BytesIO(json.dumps({"available": False, "issues": [{"product_external_1c_id": PRODUCT,
            "reason": reason, "available_quantity": "0", "current_price": "10.00"}]}).encode())

    monkeypatch.setattr("source.services.one_c.urlopen", send)
    with pytest.raises(exception) as exc:
        await OneCIntegrationService().validate_checkout(
            cart_items=[SimpleNamespace(product_id=1, quantity=Decimal(2))],
            products_by_id={1: SimpleNamespace(id=1, external_1c_id=PRODUCT.replace("-", ""), price=Decimal(10), name="Товар", unit="шт")},
            warehouse_external_1c_id=WAREHOUSE,
        )
    assert requests[0]["warehouse_external_1c_id"] == WAREHOUSE
    assert requests[0]["items"][0]["product_external_1c_id"] == PRODUCT
    if message:
        assert exc.value.items == [{
            "product_id": 1, "name": "Товар", "reason": message,
            "requested_quantity": Decimal(2), "available_quantity": Decimal(0),
        }]


@pytest.mark.asyncio
async def test_checkout_unreachable_one_c_fails_closed(monkeypatch):
    monkeypatch.setattr(settings.one_c, "checkout_validation_enabled", True)
    monkeypatch.setattr(settings.one_c, "sync_enabled", True)
    monkeypatch.setattr(settings.one_c, "api_url", "http://localhost:8010")
    monkeypatch.setattr(settings.one_c, "api_token", "secret")
    monkeypatch.setattr("source.services.one_c.urlopen", Mock(side_effect=TimeoutError("secret")))
    with pytest.raises(OneCSyncError) as error:
        await OneCIntegrationService().validate_checkout(
            cart_items=[SimpleNamespace(product_id=1, quantity=Decimal(2))],
            products_by_id={1: SimpleNamespace(id=1, external_1c_id=PRODUCT, price=Decimal(10), unit="шт")},
            warehouse_external_1c_id=WAREHOUSE,
        )
    assert "secret" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("pending,expected", [(Decimal(2), Decimal(4)), (Decimal(9), Decimal(0))])
async def test_stock_snapshot_cannot_restore_unmirrored_site_reservation(monkeypatch, pending, expected):
    now = datetime.now(timezone.utc)
    session = SimpleNamespace(flush=AsyncMock(), scalar=AsyncMock(side_effect=[expected, pending]))
    product = SimpleNamespace(id=1, external_1c_id=PRODUCT, low_stock_threshold=0)
    products = SimpleNamespace(get_by_external_1c_ids=AsyncMock(return_value=[product]), bulk_update_stocks=AsyncMock())
    stock_repository = SimpleNamespace(
        get_for_import=AsyncMock(return_value={(1, 2): SimpleNamespace(stock_quantity=4, stock_updated_at=now - timedelta(seconds=60))}),
        import_stocks=AsyncMock(return_value={1: (expected, pending)}),
    )
    point_repository = SimpleNamespace(get_by_external_ids=AsyncMock(return_value={WAREHOUSE: SimpleNamespace(id=2, is_active=True, is_deleted=False)}))
    query = AsyncMock(return_value={1: pending})
    monkeypatch.setattr(OrderItemRepository, "get_unmirrored_reservations", query)
    result = await ProductStockSyncService().update_stocks_from_1c(
        session=session,
        data=OneCStockImportRequest(items=[OneCStockImportItem(
            product_external_1c_id=PRODUCT, warehouse_external_1c_id=WAREHOUSE,
            stock_quantity=Decimal(6), deduct_unmirrored_site_orders=True, source_snapshot_at=now,
        )]),
        product_repository=products, product_stock_repository=stock_repository,
        pickup_point_repository=point_repository,
        stock_movement_service=SimpleNamespace(create_bulk=AsyncMock()), stock_movement_repository=object(),
    )
    assert result.updated == 1
    assert stock_repository.import_stocks.call_args.kwargs["rows"][0]["stock_quantity"] == expected
    assert stock_repository.import_stocks.call_args.kwargs["rows"][0]["reserved_quantity"] == pending


@pytest.mark.asyncio
async def test_stale_stock_snapshot_is_ignored(monkeypatch):
    now = datetime.now(timezone.utc)
    product = SimpleNamespace(id=1, external_1c_id=PRODUCT)
    stock_repository = SimpleNamespace(
        get_for_import=AsyncMock(return_value={(1, 2): SimpleNamespace(stock_updated_at=now)}),
        import_stocks=AsyncMock(),
    )
    result = await ProductStockSyncService().update_stocks_from_1c(
        session=object(), data=OneCStockImportRequest(items=[OneCStockImportItem(
            product_external_1c_id=PRODUCT, warehouse_external_1c_id=WAREHOUSE, stock_quantity=100,
            deduct_unmirrored_site_orders=True, source_snapshot_at=now - timedelta(seconds=1),
        )]), product_repository=SimpleNamespace(get_by_external_1c_ids=AsyncMock(return_value=[product])),
        product_stock_repository=stock_repository,
        pickup_point_repository=SimpleNamespace(get_by_external_ids=AsyncMock(return_value={WAREHOUSE: SimpleNamespace(id=2, is_active=True, is_deleted=False)})),
        stock_movement_service=object(), stock_movement_repository=object(),
    )
    assert result.skipped == 1
    stock_repository.import_stocks.assert_not_called()
