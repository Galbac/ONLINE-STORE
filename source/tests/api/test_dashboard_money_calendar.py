import asyncio
from datetime import datetime, UTC
from decimal import Decimal
import os
from urllib.parse import urlparse
from uuid import uuid4

import pytest
from sqlalchemy import delete

from source.db.models.order import Order
from source.db.models.payment import Payment
from source.db.models.refund import Refund
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import send


@pytest.mark.asyncio
async def test_analytics_calendar_boundaries_and_refunds_match_real_database(address_database):
    api = os.environ.get("GROCERY_AUDIT_API_URL")
    if not api:
        pytest.skip("Requires the dedicated local audit API")
    parsed = urlparse(api)
    assert parsed.hostname in {"127.0.0.1", "localhost"} and parsed.scheme == "http"
    assert parsed.port in {18009, 18019} and parsed.path in {"", "/"}
    factory, owner_id = address_database
    order_ids = []
    payment_ids = []
    cases = [
        (datetime(2050, 1, 31, 20, 59, 59, tzinfo=UTC), "paid", "100.10", None, "completed"),
        (datetime(2050, 1, 31, 21, 0, tzinfo=UTC), "partial_refunded", "250.25", "50.05", "completed"),
        (datetime(2050, 2, 1, 20, 59, 59, tzinfo=UTC), "refunded", "500.50", "500.50", "completed"),
        (datetime(2050, 2, 1, 21, 0, tzinfo=UTC), "unpaid", "9999.99", None, "new"),
        (datetime(2050, 2, 1, 12, 0, tzinfo=UTC), "paid", "80.00", None, "cancelled"),
        (datetime(2050, 2, 3, 10, 0, tzinfo=UTC), "paid", "978.62", "101.24", "completed"),
    ]
    try:
        async with factory() as session:
            for created, payment_status, amount, refund, status in cases:
                order = Order(user_id=owner_id, order_number="MONEY-CALENDAR-" + uuid4().hex,
                    status=status, payment_status=payment_status, payment_method="online", delivery_type="pickup",
                    customer_name="Calendar audit", customer_phone="+79990000003", subtotal=Decimal(amount),
                    final_price=Decimal(amount), items_count=0, created_date=created)
                session.add(order)
                await session.flush()
                order_ids.append(order.id)
                if refund:
                    reweighed = payment_status == "paid"
                    payment = Payment(order_id=order.id, amount=Decimal("1079.86" if reweighed else amount),
                        status="paid" if reweighed else "succeeded", provider="tbank" if reweighed else "yookassa",
                        provider_payment_id="calendar-" + uuid4().hex, created_date=created)
                    session.add(payment)
                    await session.flush()
                    payment_ids.append(payment.id)
                    session.add(Refund(payment_id=payment.id, amount=Decimal(refund), status="succeeded", currency="RUB",
                        provider_refund_id="calendar-refund-" + uuid4().hex, created_date=datetime(2050, 3, 1, tzinfo=UTC)))
            await session.commit()
        status, login = await asyncio.to_thread(send, api, "/api/auth/login", "unused-test-token",
            {"login": "+79990000001", "password": "StrongPassword123"})
        assert status == 200
        for date_from, date_to, count, gross, refunds, net in [
            ("2050-01-31", "2050-01-31", 1, "100.10", "0", "100.10"),
            ("2050-02-01", "2050-02-01", 3, "830.75", "550.55", "280.20"),
            ("2050-02-02", "2050-02-02", 1, "0", "0", "0"),
            ("2050-02-03", "2050-02-03", 1, "1079.86", "101.24", "978.62"),
            ("2050-01-31", "2050-02-02", 5, "930.85", "550.55", "380.30"),
        ]:
            status, report = await asyncio.to_thread(send, api,
                f"/api/admin/dashboard/analytics?period=custom&date_from={date_from}&date_to={date_to}",
                login["access_token"], {}, method="GET")
            assert status == 200, report
            financial = report["financial"]
            assert financial["orders_count"] == count
            if date_from == "2050-02-03":
                assert Decimal(financial["gmv"]) == Decimal("978.62")
                assert Decimal(financial["average_order_value"]) == Decimal(gross)
                assert Decimal(financial["aov_pickup"]) == Decimal(gross)
            for field, expected in [("total_revenue", gross), ("refunds_amount", refunds), ("net_revenue", net)]:
                assert Decimal(financial[field]) == Decimal(expected), (date_from, date_to, field)
            assert sum(Decimal(item["amount"]) for item in report["sales_timeline"]) == Decimal(net)
            assert sum(Decimal(item["amount"]) for item in report["hourly_distribution"]) == Decimal(net)
            assert sum(item["orders_count"] for item in report["sales_timeline"]) == count
            assert sum(Decimal(item["amount"]) for item in report["payment_breakdown"]) == Decimal(gross)
    finally:
        async with factory() as session:
            if payment_ids:
                await session.execute(delete(Refund).where(Refund.payment_id.in_(payment_ids)))
                await session.execute(delete(Payment).where(Payment.id.in_(payment_ids)))
            if order_ids:
                await session.execute(delete(Order).where(Order.id.in_(order_ids)))
            await session.commit()
