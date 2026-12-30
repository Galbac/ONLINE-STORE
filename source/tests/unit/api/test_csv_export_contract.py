import csv
import io
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from source.api.api_v1.views.staff_ops import export_orders_csv, export_products_csv


async def export_rows(route, item):
    result = MagicMock()
    result.scalars.return_value.all.return_value = [item]
    session = AsyncMock()
    session.execute.return_value = result
    response = await getattr(route, "__dishka_orig_func__", route)(current_user=None, session=session)
    assert response.media_type == "text/csv"
    assert response.body.startswith(b"\xef\xbb\xbf")
    return list(csv.reader(io.StringIO(response.body.decode("utf-8-sig")), delimiter=";"))


def order(name, created_at=datetime(2026, 11, 27, 23, 30, tzinfo=UTC)):
    return SimpleNamespace(
        id=1, order_number="ORD-000001", created_date=created_at,
        status="new", payment_status="not_paid", delivery_type="pickup",
        final_price=Decimal("1234.50"), customer_name=name,
        customer_phone="+79990000003", customer_email="audit@example.com",
    )


def product(name):
    return SimpleNamespace(
        id=1, name=name, slug="csv-audit", price=Decimal("1234.50"),
        old_price=Decimal("1500"), stock_quantity=Decimal("2.500"), unit="кг",
        is_active=True, external_1c_id="audit-1c", is_available=False,
        article="SET-1", barcode="001234567890",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "=1+1", "+1+1", "-1+1", "@SUM(1;1)",
    "\t=1+1", "\r=1+1", "\n=1+1", "  =1+1",
    "＝1+1", "＋1+1", "－1+1", "＠SUM(1;1)",
])
@pytest.mark.parametrize("route,build,column", [
    (export_orders_csv, order, 7), (export_products_csv, product, 1),
])
async def test_csv_untrusted_formula_prefix_is_exported_as_literal_text(route, build, column, text):
    rows = await export_rows(route, build(text))
    assert len(rows) == 2
    assert rows[1][column] == "'" + text


@pytest.mark.asyncio
@pytest.mark.parametrize("route,build,column", [
    (export_orders_csv, order, 7), (export_products_csv, product, 1),
])
async def test_csv_quotes_delimiters_and_preserves_plain_russian_text(route, build, column):
    text = 'Кефир; "фермерский"\n3,2%'
    rows = await export_rows(route, build(text))
    assert len(rows) == 2
    assert rows[1][column] == text
    assert rows[1][6 if route is export_orders_csv else 3] == "1234.50"


@pytest.mark.asyncio
@pytest.mark.parametrize("created_at,expected", [
    (datetime(2026, 11, 27, 23, 30, tzinfo=UTC), "2026-11-28 02:30:00"),
    (datetime(2026, 11, 28, 2, 30), "2026-11-28 02:30:00"),
    (None, ""),
])
async def test_order_csv_date_matches_moscow_ui_and_preserves_phone(created_at, expected):
    rows = await export_rows(export_orders_csv, order("Покупатель", created_at))
    assert rows[0][2] == "Дата (МСК)"
    assert rows[1][2] == expected
    assert rows[1][8] == "'+79990000003"


@pytest.mark.asyncio
async def test_product_export_distinguishes_hidden_and_paused_items():
    item = product("Ассорти")
    header, values = await export_rows(export_products_csv, item)
    row = dict(zip(header, values, strict=True))
    assert row["Активен"] == "Да"
    assert row["Продажа разрешена"] == "Нет"
    assert row["Артикул"] == "SET-1"
    assert row["Штрихкод"] == "001234567890"

    item.is_available = True
    item.barcode = None
    item.article = "=1+1"
    header, values = await export_rows(export_products_csv, item)
    row = dict(zip(header, values, strict=True))
    assert row["Продажа разрешена"] == "Да"
    assert row["Артикул"] == "'=1+1"
    assert row["Штрихкод"] == ""
