from datetime import datetime, timedelta, UTC
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from source.db.models.delivery_zone import DeliveryZone
from source.db.models.loyalty import LoyaltyAccount, LoyaltyTransaction
from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.order_status_history import OrderStatusHistory
from source.db.models.payment import Payment
from source.db.models.product import Product
from source.db.models.product_review import ProductReview
from source.db.models.refund import Refund
from source.db.models.stock_alert import StockAlert
from source.db.models.user import User
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
async def test_advanced_dashboard_sections_match_independent_known_business_fixture(address_database, staff_api):
    factory, owner_id = address_database
    api, admin = staff_api
    query = "/api/admin/dashboard/analytics?period=custom&date_from=2055-02-01&date_to=2055-02-01"
    status, baseline = await call(api, query, token=admin)
    assert status == 200
    prefix = "advanced-audit-" + uuid4().hex
    products = []
    orders = []
    payment_ids = []
    base = datetime(2055, 2, 1, 6, tzinfo=UTC)
    try:
        async with factory() as session:
            courier_id = await session.scalar(select(User.id).where(User.role == "courier", User.is_deleted.is_(False)).limit(1))
            zone_id = await session.scalar(select(DeliveryZone.id).where(DeliveryZone.is_deleted.is_(False)).limit(1))
            assert courier_id is not None and zone_id is not None
            for label, quantity in [("A", 10), ("B", 2), ("C", 1000), ("D", 1000), ("E", 0), ("F", 1000), ("G", 1000)]:
                product = Product(name=prefix + label, slug=prefix + label.lower(), price=10000, unit="шт",
                    stock_quantity=quantity, low_stock_threshold=5, is_deleted=label == "G")
                session.add(product)
                products.append(product)
            await session.flush()
            products[1].unit = "уп."
            configurations = [
                ("completed", "paid", "90", base, "delivery", [(0, 2, 20), (1, 1, 70)]),
                ("completed", "partial_refunded", "110", base + timedelta(hours=2), "pickup", [(0, 1, 10), (1, 1, 100)]),
                ("new", "unpaid", "10000", base + timedelta(hours=3), "pickup", [(2, 1, 5000), (3, 1, 5000)]),
                ("cancelled", "paid", "500", base + timedelta(hours=4), "delivery", [(3, 1, 500)]),
                ("completed", "refunded", "50", base + timedelta(hours=5), "pickup", [(4, 1, 50)]),
                ("completed", "paid", "500", datetime(2054, 12, 1, 6, tzinfo=UTC), "pickup", []),
                ("completed", "paid", "30000", datetime(2055, 3, 15, 6, tzinfo=UTC), "pickup", []),
            ]
            for index, (order_status, payment_status, amount, created, delivery, lines) in enumerate(configurations):
                order = Order(user_id=owner_id, order_number=prefix + str(index), status=order_status,
                    payment_status=payment_status, payment_method="online", delivery_type=delivery,
                    # A legacy pickup may still reference its customer's delivery zone.
                    delivery_zone_id=zone_id if delivery == "delivery" or index == 1 else None,
                    customer_name="Advanced analytics fixture", customer_phone="+79990000003",
                    subtotal=Decimal(amount), final_price=Decimal(amount), items_count=sum(line[1] for line in lines), created_date=created)
                session.add(order)
                await session.flush()
                orders.append(order)
                for product_index, quantity, total in lines:
                    product = products[product_index]
                    historical_name = prefix + "Old" if index == 0 and product_index == 0 else product.name
                    session.add(OrderItem(order_id=order.id, product_id=product.id, product_name=historical_name,
                        product_slug=product.slug, product_type="piece", unit="шт", quantity=quantity,
                        price=Decimal(total) / quantity, total_price=total, final_price=total))
            for order_index, amount in [(1, 20), (4, 50)]:
                payment = Payment(order_id=orders[order_index].id, amount=orders[order_index].final_price,
                    status="paid", provider="yookassa", provider_payment_id=prefix + str(order_index))
                session.add(payment)
                await session.flush()
                payment_ids.append(payment.id)
                session.add(Refund(payment_id=payment.id, amount=amount, status="succeeded", currency="RUB",
                    created_date=base + timedelta(days=2)))
            for order_index, events in [(0, [("assembling", 10), ("assembled", 40), ("delivering", 45), ("delivered", 60)]),
                (1, [("assembling", 15), ("ready_for_pickup", 45), ("completed", 90)])]:
                for state, minute in events:
                    session.add(OrderStatusHistory(order_id=orders[order_index].id, status=state,
                        changed_by=courier_id if state == "delivered" else None,
                        created_date=orders[order_index].created_date + timedelta(minutes=minute)))
            session.add(LoyaltyAccount(user_id=owner_id, balance=78))
            for index, amount, kind in [(0, -10, "write_off"), (0, 3, "refund"), (1, -20, "write_off"), (1, 5, "refund"), (0, 100, "accrual")]:
                session.add(LoyaltyTransaction(user_id=owner_id, order_id=orders[index].id, amount=amount,
                    transaction_type=kind, description="Advanced audit ledger", created_date=base))
            for product_index, rating, approved in [(0, 2, True), (1, 4, True), (4, 5, False)]:
                session.add(ProductReview(product_id=products[product_index].id, user_id=owner_id,
                    rating=rating, text="Advanced audit review", is_approved=approved, created_date=base))
            for product_index, notified in [(2, False), (5, False), (3, True), (6, False)]:
                session.add(StockAlert(product_id=products[product_index].id, user_id=owner_id, is_notified=notified))
            await session.commit()
        status, report = await call(api, query, token=admin)
        assert status == 200, report
        financial = report["financial"]
        assert financial["orders_count"] == 5
        assert financial["paid_orders_count"] == 4
        assert Decimal(financial["total_revenue"]) == 750
        assert Decimal(financial["refunds_amount"]) == 70
        assert Decimal(financial["net_revenue"]) == 680
        assert Decimal(financial["gmv"]) == 10750
        top = {item["id"]: item for item in report["top_products"]}
        assert len(top) == len(report["top_products"])
        assert top[products[0].id]["name"] == products[0].name
        assert set(top) == {products[index].id for index in [0, 1, 4]}
        assert Decimal(top[products[0].id]["sold_quantity"]) == 3
        assert Decimal(top[products[0].id]["total_sales"]) == 30
        assert Decimal(top[products[1].id]["total_sales"]) == 170
        assert top[products[1].id]["unit"] == "шт"
        assert top[products[1].id]["stock_unit"] == "уп."
        assert sum(Decimal(item["total_amount"]) for item in report["category_sales"]) == 250
        assert report["category_sales"][0]["orders_count"] == 3
        assert report["market_basket"] == [{"product_a": products[0].name, "product_b": products[1].name, "frequency": 2}]
        dead = {item["id"] for item in report["dead_stock"]}
        assert {products[index].id for index in [2, 3, 5]} <= dead
        assert not {products[index].id for index in [0, 1, 4, 6]} & dead
        inventory = report["inventory"]
        for field, delta in [("total_products", 6), ("out_of_stock_count", 1), ("low_stock_count", 1), ("active_stock_alerts", 2)]:
            assert inventory[field] == baseline["inventory"][field] + delta, field
        assert Decimal(inventory["total_stock_value"]) == Decimal(baseline["inventory"]["total_stock_value"]) + 30120000
        operations = report["operations"]
        assert (operations["picking_minutes"], operations["transit_minutes"], operations["total_lifecycle_minutes"]) == (30, 15, 75)
        assert operations["cancel_rate_percent"] == 20
        assert operations["csat_score"] == 3 and operations["total_reviews_count"] == 2
        assert operations["top_couriers"] == [{"id": courier_id, "name": operations["top_couriers"][0]["name"], "delivered_orders_count": 1, "tips_amount": None, "rating": None}]
        assert Decimal(report["zone_sales"][0]["total_amount"]) == 90 and report["zone_sales"][0]["orders_count"] == 1
        loyalty = report["loyalty"]
        assert loyalty["total_points_accrued"] == 100 and loyalty["total_points_spent"] == 30
        assert loyalty["points_payment_share_percent"] == 3.1
        assert loyalty["active_accounts_count"] == baseline["loyalty"]["active_accounts_count"] + 1
        assert report["customers"]["period_buyers"] == 1
        assert report["customers"]["repeat_customers"] == 1 and report["customers"]["repeat_purchase_rate"] == 100
        for field, delta in [("regular_count", 1), ("vip_count", 0), ("newbies_count", 0), ("at_risk_count", 0)]:
            assert report["rfm_segments"][field] == baseline["rfm_segments"][field] + delta, field
        cohort = next(item for item in report["retention_cohorts"] if item["cohort_name"] == "12.2054")
        assert (cohort["users_count"], cohort["m0"], cohort["m1"], cohort["m2"], cohort["m3"]) == (1, 100, 0, 100, None)
    finally:
        async with factory() as session:
            if payment_ids:
                await session.execute(delete(Refund).where(Refund.payment_id.in_(payment_ids)))
                await session.execute(delete(Payment).where(Payment.id.in_(payment_ids)))
            if orders:
                await session.execute(delete(Order).where(Order.id.in_([order.id for order in orders])))
            if products:
                await session.execute(delete(Product).where(Product.id.in_([product.id for product in products]), Product.name.startswith(prefix)))
            await session.commit()
