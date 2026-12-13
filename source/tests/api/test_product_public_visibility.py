from uuid import uuid4

import pytest
from sqlalchemy import delete

from source.db.models.product import Product
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
@pytest.mark.parametrize("visibility", ["inactive", "deleted"])
async def test_public_product_routes_stop_serving_unpublished_products(address_database, staff_api, visibility):
    factory, _ = address_database
    api, token = staff_api
    async with factory() as session:
        product = Product(name="Catalog visibility", slug="audit-public-" + uuid4().hex,
                          price=100, unit="шт", stock_quantity=0)
        session.add(product)
        await session.commit()
        product_id = product.id
    path = f"/api/products/{product_id}"
    try:
        for suffix in ["/recommendations", "/reviews", "/reviews/eligibility"]:
            status, response = await call(api, path + suffix, token=token)
            assert status == 200, (suffix, response)
        async with factory() as session:
            product = await session.get(Product, product_id)
            if visibility == "inactive":
                product.is_active = False
            else:
                product.is_deleted = True
            await session.commit()
        for suffix, method, body in [
            ("/recommendations", "GET", None),
            ("/reviews", "GET", None),
            ("/reviews/eligibility", "GET", None),
            ("/reviews", "POST", {"rating": 5, "text": "Test review"}),
            ("/subscribe-stock", "POST", {"email": "audit@example.com"}),
        ]:
            status, response = await call(api, path + suffix, method, body, token)
            assert status == 404 and response["detail"] == "Товар не найден", (suffix, status)
    finally:
        async with factory() as session:
            await session.execute(delete(Product).where(Product.id == product_id))
            await session.commit()
