import os
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from source.db.models.order import Order
from source.db.models.payment import Payment
from source.db.models.refund import Refund
from source.db.models.user import User
from source.repositories.order import OrderRepository


@pytest.mark.asyncio
async def test_customer_totals_with_real_postgres_exclude_unpaid_and_subtract_successful_refunds():
    url = os.environ.get("GROCERY_AUDIT_DATABASE_URL")
    if not url:
        pytest.skip("Requires an explicitly selected local grocery_audit database")
    parsed = make_url(url)
    assert parsed.host in {"localhost", "127.0.0.1"} and parsed.database == "grocery_audit"
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session:
            assert await session.scalar(text("SELECT current_database()")) == "grocery_audit"
            suffix = uuid4().hex
            user = User(name="Financial regression " + suffix, phone="+7" + str(int(suffix, 16))[-10:], password_hash="unusable-test-hash")
            session.add(user)
            await session.flush()
            for index, (amount, payment_status, order_status, refund) in enumerate([
                ("1000", "paid", "completed", "0"),
                ("1000", "partial_refunded", "completed", "200"),
                ("500", "refunded", "completed", "500"),
                ("2000", "unpaid", "completed", "0"),
                ("300", "paid", "cancelled", "100"),
            ]):
                order = Order(user_id=user.id, order_number=f"REG-{suffix}-{index}", status=order_status,
                              payment_status=payment_status, payment_method="online", delivery_type="pickup",
                              final_price=Decimal(amount), customer_name=user.name, customer_phone=user.phone)
                session.add(order)
                await session.flush()
                payment = Payment(order_id=order.id, amount=Decimal(amount), status="paid", provider="audit-only")
                session.add(payment)
                await session.flush()
                if refund != "0":
                    session.add(Refund(payment_id=payment.id, amount=Decimal(refund), currency="RUB", status="succeeded"))
                session.add(Refund(payment_id=payment.id, amount=Decimal("50"), currency="RUB", status="pending"))
            await session.flush()
            repository = OrderRepository()
            single = await repository.get_user_stats(session=session, user_id=user.id)
            grouped = await repository.get_user_stats_grouped(session=session, user_ids=[user.id])
            assert single.total_spent == grouped[user.id].total_spent == Decimal("2000")
            assert single.orders_count == grouped[user.id].orders_count == 4
            assert single.all_orders_count == grouped[user.id].all_orders_count == 5
            assert single.paid_orders_count == grouped[user.id].paid_orders_count == 4
            assert single.average_order_value == grouped[user.id].average_order_value == Decimal("700.00")
            # The automatic difference and a later customer refund share the same original payment.
            weighted = Order(user_id=user.id, order_number=f"WEIGHT-{suffix}", status="completed",
                             payment_status="partial_refunded", payment_method="online", delivery_type="pickup",
                             final_price=Decimal("978.62"), customer_name=user.name, customer_phone=user.phone)
            session.add(weighted)
            await session.flush()
            prepaid = Payment(order_id=weighted.id, amount=Decimal("1079.86"), status="paid", provider="tbank")
            session.add(prepaid)
            await session.flush()
            for value, refund_state in [("101.24", "succeeded"), ("78.62", "succeeded"), ("50", "failed")]:
                session.add(Refund(payment_id=prepaid.id, amount=Decimal(value), currency="RUB", status=refund_state))
            await session.flush()
            after = await repository.get_user_stats(session=session, user_id=user.id)
            assert after.paid_orders_count == 5
            assert after.total_spent == Decimal("2900.00")
            assert after.average_order_value == Decimal("775.97")
            empty = await repository.get_user_stats(session=session, user_id=-1)
            assert empty.all_orders_count == empty.orders_count == empty.paid_orders_count == 0
            assert empty.average_order_value == empty.total_spent == Decimal("0.00")
            await session.rollback()
    finally:
        await engine.dispose()
