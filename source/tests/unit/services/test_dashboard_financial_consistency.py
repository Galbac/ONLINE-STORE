from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from source.config.settings import settings
from source.services.admin_dashboard import AdminDashboardService
from source.services.admin_auth import PermissionService
from source.schemas.pydantic.admin_dashboard import AdminSalesQueryParams
from pydantic import ValidationError


def result(rows=(), orders=()):
    value = MagicMock()
    value.all.return_value = list(rows)
    value.scalars.return_value.all.return_value = list(orders)
    value.scalar.return_value = 0
    value.one.return_value = (None, 0)
    return value


def order(order_id, amount, payment_status, *, day=10, method="online", discount="0", status="new"):
    amount = Decimal(amount)
    discount = Decimal(discount)
    return SimpleNamespace(
        id=order_id, final_price=amount, subtotal=amount + discount,
        payment_status=payment_status, payment_method=method,
        delivery_type="delivery" if order_id == 1 else "pickup", status=status,
        created_date=datetime(2026, 11, day, 10, tzinfo=settings.tz),
        discount_amount=discount, promo_discount_amount=Decimal("0"),
        user_id=order_id, items_count=1, substitution_policy="call",
    )


async def analytics(orders, refunds=(), repeat=(), products=(), product_sales_total=Decimal("0"), dead=(), fail_on=None, retained_points=0, date_from=date(2026, 11, 10), date_to=date(2026, 11, 11)):
    session = AsyncMock()

    async def execute(statement):
        names = [column["name"] for column in statement.column_descriptions]
        if fail_on and fail_on in str(statement):
            raise RuntimeError("analytics query unavailable")
        if names == ["Order"]:
            return result(orders=orders)
        if names == ["order_id", "refund_amount", "captured_amount"]:
            if isinstance(refunds, Exception):
                raise refunds
            return result(rows=refunds)
        if names == ["user_id", "user_orders"]:
            return result(rows=repeat)
        if names == ["product_sales_total"]:
            value = result()
            value.scalar.return_value = product_sales_total
            return value
        if names == ["spent_for_orders"]:
            value = result()
            value.scalar.return_value = -retained_points
            return value
        if "sold_qty" in names:
            return result(rows=products)
        if names == ["id", "name", "stock_quantity", "price", "unit"]:
            return result(rows=dead)
        return result()

    session.execute.side_effect = execute
    permissions = PermissionService()
    return await AdminDashboardService().get_full_analytics(
        session=session, redis_service=AsyncMock(), permission_service=permissions,
        user=SimpleNamespace(is_active=True, is_deleted=False, role="admin"),
        period="custom", date_from=date_from, date_to=date_to,
    )


def test_sales_default_window_before_calendar_start_is_validation_error():
    with pytest.raises(ValidationError):
        AdminSalesQueryParams(date_to=date.min)


def test_sales_rejects_local_midnight_that_cannot_be_encoded_as_utc():
    with pytest.raises(ValidationError):
        AdminSalesQueryParams(date_from=date.min, date_to=date.min)


@pytest.mark.asyncio
@pytest.mark.parametrize("day", [2, 21, 22])
async def test_analytics_early_calendar_dates_do_not_underflow_rfm_window(day):
    response = await analytics([], date_from=date(1, 1, day), date_to=date(1, 1, day))
    assert response.financial.total_revenue == Decimal("0")
    assert response.date_from == date(1, 1, day)
    assert response.rfm_segments.at_risk_count == 0


@pytest.mark.asyncio
async def test_analytics_rejects_utc_overflow_before_querying_database():
    with pytest.raises(ValueError, match="поддерживаемый диапазон"):
        await analytics([], date_from=date.min, date_to=date.min)


@pytest.mark.asyncio
async def test_captured_orders_refunds_timeline_promo_and_payment_shares_agree():
    response = await analytics([
        order(1, "1000", "paid", discount="100"),
        order(2, "1000", "partial_refunded", method="sbp"),
        order(3, "500", "refunded", day=11),
        order(4, "2000", "unpaid", discount="400"),
        order(5, "300", "unpaid", status="cancelled"),
    ], refunds=[(2, Decimal("200"), Decimal("1000")), (3, Decimal("500"), None)], repeat=[(1, 2)])
    financial = response.financial
    assert financial.orders_count == 5
    assert financial.paid_orders_count == 3
    assert financial.total_revenue == Decimal("2500")
    assert financial.refunds_amount == Decimal("700")
    assert financial.net_revenue == Decimal("1800")
    assert financial.gmv == Decimal("4800")
    assert financial.average_order_value == Decimal("833.33")
    assert financial.aov_delivery == Decimal("1000")
    assert financial.aov_pickup == Decimal("750")
    assert financial.total_discount == Decimal("100")
    assert financial.promo_depth_percent == 3.8
    assert [day.amount for day in response.sales_timeline] == [Decimal("1800"), Decimal("0")]
    assert sum(hour.amount for hour in response.hourly_distribution) == financial.net_revenue
    methods = {item.method: item for item in response.payment_breakdown}
    assert methods["online"].amount == Decimal("1500")
    assert methods["online"].count == 2
    assert methods["online"].share_percent == 60
    assert methods["sbp"].share_percent == 40
    assert response.customers.period_buyers == 2
    assert response.customers.repeat_customers == 1
    assert response.customers.repeat_purchase_rate == 50


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["new", "completed"])
async def test_unpaid_orders_do_not_appear_as_received_payments_or_promo_revenue(status):
    response = await analytics([order(1, "1000", "unpaid", discount="200", status=status)])
    assert response.payment_breakdown == []
    assert response.financial.net_revenue == 0
    assert response.financial.paid_orders_count == 0
    assert response.financial.total_discount == 0
    assert response.financial.promo_depth_percent == 0


@pytest.mark.asyncio
async def test_prepaid_weight_difference_reduces_sales_exactly_once():
    response = await analytics(
        [order(1, "978.62", "paid")],
        refunds=[(1, Decimal("101.24"), Decimal("1079.86"))],
    )
    assert response.financial.total_revenue == Decimal("1079.86")
    assert response.financial.gmv == response.financial.net_revenue == Decimal("978.62")
    assert response.financial.aov_delivery == Decimal("1079.86")
    assert response.delivery_breakdown[0].amount == Decimal("978.62")
    assert response.sales_timeline[0].amount == Decimal("978.62")
    assert response.payment_breakdown[0].amount == Decimal("1079.86")


@pytest.mark.asyncio
async def test_refunded_and_cancelled_orders_do_not_create_buyers_for_repeat_rate():
    response = await analytics([
        order(1, "500", "refunded"),
        order(2, "50", "paid", status="cancelled"),
        order(3, "100", "unpaid"),
    ], refunds=[(1, Decimal("500"), None)])
    assert response.financial.paid_orders_count == 2
    assert response.customers.period_buyers == 0
    assert response.customers.repeat_customers == 0
    assert response.customers.repeat_purchase_rate == 0


@pytest.mark.asyncio
async def test_payment_and_fulfillment_labels_are_readable_for_current_and_legacy_values():
    response = await analytics([
        order(1, "100", "paid", method="card", status="created"),
        order(2, "200", "paid", method="cash", status="assembling"),
        order(3, "300", "paid", status="awaiting_confirmation"),
        order(4, "400", "paid", status="assembled"),
        order(5, "500", "paid", status="ready_for_pickup"),
        order(6, "600", "paid", status="completed"),
    ])
    assert {item.method: item.label for item in response.payment_breakdown} == {
        "card": "Банковская карта", "cash": "Наличные", "online": "Банковская карта",
    }
    assert {item.status: item.label for item in response.status_funnel} == {
        "created": "Создан", "assembling": "Собирается", "awaiting_confirmation": "Ожидает подтверждения",
        "assembled": "Собран", "ready_for_pickup": "Готов к выдаче", "completed": "Выполнен",
    }


@pytest.mark.asyncio
async def test_refund_query_failure_is_not_reported_as_zero_refunds():
    with pytest.raises(RuntimeError, match="refund query unavailable"):
        await analytics([order(1, "1000", "paid")], refunds=RuntimeError("refund query unavailable"))


@pytest.mark.asyncio
@pytest.mark.parametrize("cash,refunds,points,expected", [
    ("100", (), 100, 50),
    ("100", [(1, Decimal("50"), Decimal("100"))], 100, 66.7),
    ("100", [(1, Decimal("100"), Decimal("100"))], 0, 0),
])
async def test_bonus_share_uses_order_cohort_and_cash_plus_retained_points(cash, refunds, points, expected):
    response = await analytics([order(1, cash, "paid")], refunds=refunds, retained_points=points)
    assert response.loyalty.points_payment_share_percent == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("query_marker", [
    " AS waiting_cnt", " AS zone_orders", " AS uses_cnt", "sum(loyalty_transactions.amount)",
    "products.stock_quantity, products.price, products.unit", " AS frequency",
    " AS last_order",
])
async def test_failed_analytics_section_is_not_reported_as_empty_or_zero(query_marker):
    with pytest.raises(RuntimeError, match="analytics query unavailable"):
        await analytics([order(1, "1000", "paid")], fail_on=query_marker)


@pytest.mark.asyncio
async def test_legacy_over_refund_is_visible_as_loss_instead_of_clamped_to_zero():
    response = await analytics([order(1, "100", "refunded")], refunds=[(1, Decimal("150"), None)])
    assert response.financial.net_revenue == Decimal("-50")
    assert response.sales_timeline[0].amount == Decimal("-50")


@pytest.mark.asyncio
async def test_unsold_stock_value_uses_quantity_instead_of_unit_price():
    response = await analytics([], dead=[SimpleNamespace(id=1, name="Товар", stock_quantity=Decimal("2.5"), price=Decimal("1.23"), unit="кг")])
    assert response.dead_stock[0].stock_value == Decimal("3.08")


@pytest.mark.asyncio
@pytest.mark.parametrize("amounts,total,groups", [
    (["1000"], "1000", ["A"]),
    (["800", "150", "50"], "1000", ["A", "B", "C"]),
    (["500", "400"], "2000", ["A", "A"]),
])
async def test_abc_uses_all_sales_and_keeps_dominant_product_in_group_a(amounts, total, groups):
    products = [SimpleNamespace(product_id=index, product_name=f"Товар {index}", unit="шт", stock_unit="уп.", sold_qty=1,
                                sales_val=Decimal(amount), stock_quantity=1, category_name=None)
                for index, amount in enumerate(amounts, 1)]
    response = await analytics([order(1, total, "paid")], products=products, product_sales_total=Decimal(total))
    assert [product.abc_group for product in response.top_products] == groups
    assert all(product.unit == "шт" and product.stock_unit == "уп." for product in response.top_products)
