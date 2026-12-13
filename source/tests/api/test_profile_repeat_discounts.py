from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from source.db.models.cart import Cart
from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.db.models.promo_code import PromoCode
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
async def test_profile_repeat_uses_current_cart_discounts(address_database, staff_api, replace):
    factory, user_id = address_database
    api, _ = staff_api
    marker = uuid4().hex[:12]
    async with factory() as session:
        owner = await session.get(User, user_id)
        store = await session.scalar(select(PickupPoint.id).where(
            PickupPoint.is_active.is_(True), PickupPoint.is_deleted.is_(False),
        ).order_by(PickupPoint.id).limit(1))
        assert store is not None
        token = AuthService().create_access_token(user_id=user_id, role=owner.role)
        promo = PromoCode(code=marker.upper(), discount_type="fixed_amount", discount_value=10, is_active=True)
        product = Product(name=marker, slug=marker, price=210, unit="шт", stock_quantity=4)
        order = Order(
            user_id=user_id, order_number="REPEAT-" + marker, status="completed", payment_method="on_delivery",
            payment_status="paid", delivery_type="pickup", pickup_point_id=store, fulfilling_store_id=store,
            customer_name=owner.name, customer_phone=owner.phone, subtotal=300, final_price=300, items_count=1,
        )
        session.add_all([promo, product, order])
        await session.flush()
        session.add(ProductStock(product_id=product.id, pickup_point_id=store, price=Decimal("89.90"), stock_quantity=4))
        session.add(OrderItem(
            order_id=order.id, product_id=product.id, product_name=marker, product_slug=marker,
            quantity=3, unit="шт", product_type="piece", price=100, total_price=300, final_price=300,
        ))
        await session.commit()

    try:
        query = f"?store_id={store}"
        status, _ = await call(api, "/api/cart/items" + query, "POST", {"product_id": product.id, "quantity": 2}, token)
        assert status == 201
        status, _ = await call(api, "/api/cart/apply-promo-code" + query, "POST", {"code": promo.code}, token)
        assert status == 200
        status, response = await call(api, f"/api/profile/orders/{order.id}/repeat" + query, "POST",
                                      {"replace_cart": replace}, token)
        assert status == 200
        status, current = await call(api, "/api/cart" + query, token=token)
        assert status == 200
        expected = Decimal("269.70" if replace else "349.60")
        assert Decimal(response["cart"]["final_price"]) == Decimal(current["final_price"]) == expected
        assert Decimal(response["cart"]["discount_amount"]) == (0 if replace else 10)
        assert bool(current["promo_code"]) is not replace
        if not replace:
            assert Decimal(response["warnings"][0]["requested_quantity"]) == 3
            assert Decimal(response["warnings"][0]["added_quantity"]) == 2
    finally:
        async with factory() as session:
            await session.execute(delete(Cart).where(Cart.user_id == user_id))
            await session.execute(delete(Order).where(Order.id == order.id))
            await session.execute(delete(ProductStock).where(ProductStock.product_id == product.id))
            await session.execute(delete(Product).where(Product.id == product.id))
            await session.execute(delete(PromoCode).where(PromoCode.id == promo.id))
            await session.commit()
