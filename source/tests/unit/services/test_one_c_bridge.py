from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID
import json

import pytest
from pydantic import ValidationError

from source.api.one_c_bridge import create_one_c_bridge_app
from source.schemas.pydantic.one_c import OneCOrderPayloadResponse
from source.schemas.pydantic.one_c_bridge import OneCAvailabilityRequest, OneCBridgeSettings
from source.services.one_c_bridge import (
    OneCBridgeConflict, OneCBridgeReadOnly, OneCBridgeService, allocate_order_amounts, product_from_row,
)
from source.services.one_c_com import OneCComGateway


PRODUCT = str(UUID(int=1))
WAREHOUSE = str(UUID(int=2))
PRICE_TYPE = str(UUID(int=3))
COMPANY = str(UUID(int=4))
TOKEN = "bridge-test-token-" * 3


def config(**changes):
    return OneCBridgeSettings(
        _env_file=None, token=TOKEN, user="test", warehouse_id=WAREHOUSE,
        price_type_id=PRICE_TYPE, company_id=COMPANY, **changes,
    )


def product(**changes):
    return {"id": PRODUCT, "name": "Молоко", "sku": "001", "barcode": "0012345678901",
            "unit": "шт", "uses_characteristics": False, "deleted": False, "excluded": False, **changes}


class FakeGateway:
    def __init__(self):
        self.rows = [product()]
        self.current = {PRODUCT: {"price": Decimal("100.10"), "stock": Decimal(8), "reserved": Decimal(2)}}

    def check_configuration(self):
        pass

    def products(self, **kwargs):
        return deepcopy(self.rows)

    def values(self, ids):
        return deepcopy(self.current)


def availability(**changes):
    return OneCAvailabilityRequest.model_validate({
        "warehouse_external_1c_id": WAREHOUSE,
        "items": [{"product_external_1c_id": PRODUCT, "quantity": "1", "price": "100.10"}],
        **changes,
    })


def order():
    return OneCOrderPayloadResponse.model_validate({
        "id": 123, "order_number": "GS-123", "status": "new", "sync_status": "pending",
        "customer": {"name": "Покупатель", "phone": "+79990000000"},
        "delivery": {"type": "pickup", "warehouse_external_1c_id": WAREHOUSE},
        "payment": {"method": "on_delivery", "status": "unpaid"},
        "items": [{"product_id": 1, "product_external_1c_id": PRODUCT, "name": "Молоко",
                   "quantity": "2", "unit": "шт", "price": "100.10", "final_price": "200.20"}],
        "totals": {"subtotal": "200.20", "discount_amount": "0", "promo_discount_amount": "0",
                   "delivery_price": "0", "final_price": "200.20"},
    })


def test_preserves_barcode_leading_zero_and_category():
    item = product_from_row(product(), config())
    assert item.barcode == "0012345678901"
    assert item.preserve_existing_category is True


@pytest.mark.parametrize("changes", [{"unit": "г"}, {"uses_characteristics": True}])
def test_ambiguous_units_and_characteristics_fail_instead_of_guessing(changes):
    with pytest.raises(OneCBridgeConflict):
        product_from_row(product(**changes), config())


def test_weight_rules_are_explicit():
    item = product_from_row(product(unit="кг."), config(weight_step="0.050", weight_min_quantity="0.100"))
    assert item.product_type == "weight"
    assert item.quantity_step == Decimal("0.050")


def test_stock_is_available_quantity_and_carries_snapshot_marker():
    response = OneCBridgeService(config(), FakeGateway()).stocks()
    assert response.items[0].stock_quantity == 6
    assert response.items[0].reserved_quantity == 0
    assert response.items[0].deduct_unmirrored_site_orders
    assert response.items[0].source_snapshot_at.utcoffset() is not None


@pytest.mark.parametrize("quantity,price,reason", [
    ("7", "100.10", "insufficient_stock"), ("1", "99", "price_changed"),
    ("0.5", "100.10", "invalid_quantity"),
])
def test_live_validation(quantity, price, reason):
    request = availability(items=[{"product_external_1c_id": PRODUCT, "quantity": quantity, "price": price}])
    response = OneCBridgeService(config(), FakeGateway()).availability(request)
    assert not response.available
    assert response.issues[0].reason == reason


def test_missing_price_never_turns_into_free_product():
    gateway = FakeGateway()
    gateway.current[PRODUCT]["price"] = None
    service = OneCBridgeService(config(), gateway)
    assert service.availability(availability()).issues[0].reason == "unavailable"
    with pytest.raises(OneCBridgeConflict):
        service.prices()


def test_other_warehouse_and_duplicate_lines_rejected():
    service = OneCBridgeService(config(), FakeGateway())
    with pytest.raises(OneCBridgeConflict):
        service.availability(availability(warehouse_external_1c_id=str(UUID(int=9))))
    item = availability().items[0]
    with pytest.raises(ValidationError):
        availability(items=[item.model_dump(), item.model_dump()])


def test_catalog_overflow_is_not_a_silent_partial_sync():
    gateway = FakeGateway()
    gateway.rows.append(product(id=str(UUID(int=10))))
    with pytest.raises(OneCBridgeConflict):
        OneCBridgeService(config(max_products=1), gateway).products()


def test_writes_disabled_by_default_and_template_required():
    with pytest.raises(OneCBridgeReadOnly):
        OneCBridgeService(config(), FakeGateway()).sync_order(order())
    with pytest.raises(ValidationError):
        config(writes_enabled=True)


def test_order_discount_allocation_preserves_every_kopeck():
    payload = order()
    payload.items = [payload.items[0].model_copy(update={"product_external_1c_id": str(UUID(int=n)), "final_price": Decimal("1.00")}) for n in (1, 2, 3)]
    payload.totals.final_price = Decimal("1.00")
    amounts = allocate_order_amounts(payload)
    assert amounts == [Decimal("0.34"), Decimal("0.33"), Decimal("0.33")]
    assert sum(amounts) == payload.totals.final_price


async def http_request(app, path, *, method="GET", body=None, token=None):
    data = json.dumps(body).encode() if body is not None else b""
    headers = [(b"content-type", b"application/json")]
    if token is not None:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    messages = []

    async def receive():
        return {"type": "http.request", "body": data, "more_body": False}

    async def send(message):
        messages.append(message)

    await app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "http",
               "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
               "root_path": "", "headers": headers, "server": ("test", 80), "client": ("test", 1)}, receive, send)
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    response = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return status, json.loads(response)


@pytest.mark.asyncio
async def test_http_auth_hides_database_details_and_readonly_order_rejected():
    calls = []

    @contextmanager
    def factory(settings):
        calls.append(True)
        yield FakeGateway()

    app = create_one_c_bridge_app(config(), gateway_factory=factory)
    async with app.router.lifespan_context(app):
        assert (await http_request(app, "/health"))[0] == 401
        assert calls == []
        assert (await http_request(app, "/health", token=TOKEN))[1]["writes_enabled"] is False
        assert (await http_request(app, "/orders", method="POST", body=order().model_dump(mode="json"), token=TOKEN))[0] == 503
        assert (await http_request(app, "/availability", method="POST", body=availability().model_dump(mode="json"), token=TOKEN))[1]["available"] is True


@pytest.mark.asyncio
async def test_http_does_not_leak_com_secrets():
    @contextmanager
    def factory(settings):
        raise RuntimeError("Pwd=secret; customer=phone")
        yield

    app = create_one_c_bridge_app(config(), gateway_factory=factory)
    async with app.router.lifespan_context(app):
        status, response = await http_request(app, "/health", token=TOKEN)
        assert status == 503
        assert "secret" not in str(response)


class Lines:
    def __init__(self):
        self.items = []

    def Add(self):
        value = SimpleNamespace()
        self.items.append(value)
        return value

    def Clear(self):
        self.items.clear()

    def Count(self):
        return len(self.items)

    def Get(self, index):
        return self.items[index]


class Document:
    def __init__(self, identity):
        self.identity = identity
        self.Ref = self
        self.Товары = Lines()
        self.Услуги = Lines()
        self.ПредварительныеОплаты = Lines()
        self.Склад = self.Фирма = self.ТорговыйОбъект = self.Автор = object()
        self.fail_write = False

    def GetObject(self):
        return self

    def Fill(self, reference):
        pass

    def Write(self, *args):
        if self.fail_write:
            raise RuntimeError("Проведение отклонено")


class TransactionGateway(OneCComGateway):
    def __init__(self, fail=False):
        self.document = Document(str(UUID(int=20)))
        self.reservation = Document(str(UUID(int=21)))
        self.reservation.fail_write = fail
        self.existing = []
        self.events = []
        connection = SimpleNamespace(
            BeginTransaction=lambda: self.events.append("begin"),
            CommitTransaction=lambda: self.events.append("commit"),
            RollbackTransaction=lambda: self.events.append("rollback"),
            TransactionActive=lambda: True,
            DocumentWriteMode=SimpleNamespace(Posting="post"),
            Documents=SimpleNamespace(Резервирование=SimpleNamespace(CreateDocument=lambda: self.reservation)),
        )
        super().__init__(config(writes_enabled=True, order_template_id=str(UUID(int=12))), connection)

    def uid(self, value):
        return value.identity

    def ref(self, catalog, identity):
        return SimpleNamespace(identity=identity, БазоваяЕдиница=object(), СтавкаНДС=SimpleNamespace(ПроцентНДС=20))

    def _parameters(self):
        return {}

    def _lock_warehouse(self):
        self.events.append("lock")

    def _existing_order(self, key):
        return self.existing

    def _new_order(self, order, key, marker):
        self.document.Комментарий = marker + "\ncustomer"
        return self.document

    def query(self, text, **parameters):
        return [{"Номенклатура": SimpleNamespace(identity=PRODUCT), "Количество": 2}]


def test_order_and_reservation_commit_together_and_repeat_does_not_write():
    gateway = TransactionGateway()
    service = SimpleNamespace(availability=lambda request: SimpleNamespace(available=True))
    result = gateway.sync_order(order(), service)
    assert result.status == "reserved"
    assert gateway.events == ["begin", "lock", "commit"]
    gateway.existing = [{"Ссылка": gateway.document, "Комментарий": gateway.document.Комментарий,
                         "ОтмененНаСайте": False, "ПометкаУдаления": False}]
    gateway.document.Write = Mock(side_effect=AssertionError("Повторная запись"))
    again = gateway.sync_order(order(), service)
    assert again.external_1c_id == result.external_1c_id
    gateway.document.Write.assert_not_called()


def test_posting_failure_rolls_back_order_and_no_success_ack():
    gateway = TransactionGateway(fail=True)
    with pytest.raises(RuntimeError):
        gateway.sync_order(order(), SimpleNamespace(availability=lambda request: SimpleNamespace(available=True)))
    assert gateway.events == ["begin", "lock", "rollback"]


def test_reservation_rechecks_stock_under_lock():
    gateway = TransactionGateway()
    with pytest.raises(OneCBridgeConflict):
        gateway.sync_order(order(), SimpleNamespace(availability=lambda request: SimpleNamespace(available=False)))
    assert gateway.events == ["begin", "lock", "rollback"]


def test_cancelled_order_is_not_resurrected():
    gateway = TransactionGateway()
    gateway.existing = [{"Ссылка": gateway.document, "Комментарий": "GroceryStore:x\n", "ОтмененНаСайте": True, "ПометкаУдаления": False}]
    with pytest.raises(OneCBridgeConflict):
        gateway.sync_order(order(), None)
    assert gateway.events[-1] == "rollback"


def test_cancellation_releases_only_remaining_reserve_and_repeat_is_noop():
    gateway = TransactionGateway()
    doc = gateway.document
    doc.ОтмененНаСайте = False
    doc.Posted = False
    release = Document(str(UUID(int=22)))
    gateway.connection.Documents.СнятиеСРезерва = SimpleNamespace(CreateDocument=lambda: release)
    gateway.connection.Enums = SimpleNamespace(СтатусыЗаказовПокупателей=SimpleNamespace(Отменен="cancelled"))
    product_ref = SimpleNamespace(identity=PRODUCT, БазоваяЕдиница=object())
    gateway.query = Mock(side_effect=[[{"Номенклатура": product_ref, "ХарактеристикаНоменклатуры": object(), "Количество": Decimal("1")}], []])
    gateway._cancel(doc)
    assert release.Товары.Get(0).Количество == 1
    assert doc.ОтмененНаСайте is True
    gateway.query.reset_mock()
    gateway._cancel(doc)
    gateway.query.assert_not_called()


def test_externally_posted_order_is_not_cancelled_automatically():
    gateway = TransactionGateway()
    gateway.document.ОтмененНаСайте = False
    gateway.document.Posted = True
    with pytest.raises(OneCBridgeConflict):
        gateway._cancel(gateway.document)


def test_missing_transaction_prevents_any_document_write():
    gateway = TransactionGateway()
    gateway.connection.TransactionActive = lambda: False
    gateway.document.Write = Mock(side_effect=AssertionError("Unexpected write"))
    with pytest.raises(OneCBridgeConflict):
        gateway.sync_order(order(), None)
    gateway.document.Write.assert_not_called()


@pytest.mark.asyncio
async def test_bridge_import_preserves_existing_site_category():
    from source.tests.unit.services.test_one_c_import_service import (
        FakeProductRepository, build_product, build_product_item, build_product_request, import_products,
    )
    existing = build_product(category_id=99)
    await import_products(
        product_repository=FakeProductRepository([existing]),
        data=build_product_request(build_product_item(category_external_1c_id=None, preserve_existing_category=True)),
    )
    assert existing.category_id == 99
