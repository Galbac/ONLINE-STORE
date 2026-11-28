import csv
import io
from datetime import datetime, UTC
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from source.api.api_v1.views.staff_ops import export_products_csv
from source.api.api_v1.views.health import get_redis_health
from source.db.models.product import Product
from source.services.one_c import AdminOneCIntegrationService


@pytest.mark.asyncio
async def test_export_product_with_real_model_stock():
    product = Product(id=1, name="Товар", slug="product", price=Decimal("10"),
                      stock_quantity=Decimal("2.500"), unit="кг", is_active=True)
    result = MagicMock()
    result.scalars.return_value.all.return_value = [product]
    session = AsyncMock()
    session.execute.return_value = result
    fn = getattr(export_products_csv, "__dishka_orig_func__", export_products_csv)
    response = await fn(current_user=None, session=session)
    rows = list(csv.reader(io.StringIO(response.body.decode("utf-8-sig")), delimiter=";"))
    assert rows[1][5] == "2.500"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["ok", b"ok"])
async def test_redis_health_accepts_decoded_and_binary_values(value):
    redis = AsyncMock()
    redis.get.return_value = value
    fn = getattr(get_redis_health, "__dishka_orig_func__", get_redis_health)
    response = await fn(
        redis_service=redis, authorization=None, x_internal_token=None,
        config=SimpleNamespace(app=SimpleNamespace(health_protect_internal_endpoints=False)),
    )
    assert response["status"] == "ok"


def test_legacy_failed_integration_log_is_serializable():
    log = SimpleNamespace(id=1, status="failed", entity_type="products", error_message="Ошибка",
                          request_payload=None, response_payload=None, created_date=datetime.now(UTC))
    response = AdminOneCIntegrationService()._build_log_response(log=log, can_read_raw=False)
    assert response.status == "error"
    assert response.error_count == 1
