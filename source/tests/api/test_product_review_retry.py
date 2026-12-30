import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update

from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.product import Product
from source.db.models.product_review import ProductReview
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
async def test_parallel_review_retries_keep_one_rating_and_respect_moderation(address_database, staff_api):
    factory, user_id = address_database
    api, admin = staff_api
    marker = uuid4().hex[:12]
    async with factory() as session:
        owner = await session.get(User, user_id)
        token = AuthService().create_access_token(user_id=user_id, role=owner.role)
        product = Product(
            name=marker, slug=marker, price=100, unit="шт", stock_quantity=4,
            article="AA-" + marker, preview_image_url="/media/peach.jpg",
        )
        order = Order(
            user_id=user_id, order_number="REVIEW-" + marker, status="delivered", payment_method="on_delivery",
            payment_status="paid", delivery_type="pickup", customer_name=owner.name, customer_phone=owner.phone,
            subtotal=100, final_price=100, items_count=1,
        )
        session.add_all([product, order])
        await session.flush()
        session.add(OrderItem(
            order_id=order.id, product_id=product.id, product_name=marker, product_slug=marker,
            quantity=1, unit="шт", product_type="piece", price=100, total_price=100, final_price=100,
        ))
        await session.commit()

    path = f"/api/products/{product.id}/reviews"
    body = {"rating": 4, "text": "Спелые персики", "pros": "Сладкие"}
    try:
        first, second = await asyncio.gather(
            call(api, path, "POST", body, token),
            call(api, path, "POST", {**body, "text": " Спелые персики "}, token),
        )
        assert first[0] == second[0] == 201
        assert first[1]["id"] == second[1]["id"]
        status, public = await call(api, path)
        assert status == 200 and public["total"] == 1 and public["average_rating"] == 4
        assert "product_article" not in public["items"][0]
        query = "/api/admin/reviews?q=aa-" + marker
        status, result = await call(api, query, token=admin)
        assert status == 200 and result["total"] == result["pages"] == 1
        assert result["items"][0]["product_name"] == marker
        assert result["items"][0]["product_article"] == "AA-" + marker
        assert result["items"][0]["product_image_url"] == product.preview_image_url
        _, denied = await call(api, query + "&is_approved=false", token=admin)
        assert denied["items"] == [] and denied["total"] == 0
        _, empty = await call(api, query + "x", token=admin)
        assert empty["items"] == [] and empty["total"] == 0
        item_path = "/api/admin/reviews?review_id=" + str(first[1]["id"])
        assert (await call(api, item_path, token=token))[0] == 403
        assert (await call(api, item_path, token=admin))[1]["items"] == result["items"]
        assert (await call(api, item_path + "0", token=admin))[1]["items"] == []

        async with factory() as session:
            await session.execute(update(ProductReview).where(
                ProductReview.id == first[1]["id"],
            ).values(is_approved=False))
            await session.commit()

        status, hidden = await call(api, path, "POST", body, token)
        assert status == 201 and hidden["id"] == first[1]["id"] and not hidden["is_approved"]
        assert (await call(api, path))[1]["total"] == 0
        status, changed = await call(api, path, "POST", {**body, "pros": "Сочные"}, token)
        assert status == 201 and changed["id"] != first[1]["id"]
        async with factory() as session:
            rows = await session.scalars(select(ProductReview.id).where(ProductReview.product_id == product.id))
            assert len(rows.all()) == 2
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.id == order.id))
            await session.execute(delete(Product).where(Product.id == product.id))
            await session.commit()
