import asyncio
import csv
import io
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from sqlalchemy import delete

from source.db.models.product import Product
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


async def csv_ids(api, path, token):
    def fetch():
        request = Request(api.rstrip("/") + path, headers={"Authorization": f"Bearer {token}"})
        with urlopen(request, timeout=15) as response:
            assert response.headers.get_content_type() == "text/csv"
            return response.read().decode("utf-8-sig")

    rows = csv.DictReader(io.StringIO(await asyncio.to_thread(fetch)), delimiter=";")
    return [int(row["ID"]) for row in rows]


@pytest.mark.asyncio
async def test_product_export_respects_filters_and_sort_across_pages(address_database, staff_api):
    factory, _ = address_database
    api, admin = staff_api
    marker = uuid4().hex[:15]
    async with factory() as session:
        products = [Product(name=f"CSV {marker} {i}", slug=f"csv-{marker}-{i}",
                            price=price, unit="шт", stock_quantity=quantity)
                    for i, (price, quantity) in enumerate([(50, 0), (45, 8), (35, 1)])]
        session.add_all(products)
        await session.flush()
        ids = [product.id for product in products]
        await session.commit()

    try:
        for suffix, expected in [
            ("&low_stock=true&sort=price_asc", [ids[2], ids[0]]),
            ("&in_stock=true&has_image=false&sort=name_asc", ids[1:]),
            ("&views_period=today&has_views=true&sort=views_desc", []),
        ]:
            params = f"q={marker}{suffix}"
            status, page = await call(api, f"/api/admin/products?{params}", token=admin)
            assert status == 200 and [p["id"] for p in page["items"]] == expected
            assert await csv_ids(api, f"/api/admin/products/export?{params}", admin) == expected
    finally:
        async with factory() as session:
            await session.execute(delete(Product).where(Product.id.in_(ids)))
            await session.commit()
