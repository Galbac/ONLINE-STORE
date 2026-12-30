from decimal import Decimal
from urllib.parse import urlencode
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from source.db.models.category import Category
from source.db.models.discount import Discount
from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_image import ProductImage
from source.db.models.product_stock import ProductStock
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest_asyncio.fixture
async def catalog(address_database, staff_api):
    factory, _ = address_database
    api, _ = staff_api
    marker = "audit" + uuid4().hex[:12]
    async with factory() as session:
        store = await session.scalar(select(PickupPoint.id).where(
            PickupPoint.is_active.is_(True), PickupPoint.is_deleted.is_(False),
        ).order_by(PickupPoint.id).limit(1))
        assert store is not None
        category = Category(name=marker, slug=marker)
        session.add(category)
        await session.flush()
        products = [
            Product(name=f"{marker} {index}", slug=f"{marker}-{index}", category_id=category.id,
                    article=article, price=210, old_price=250, unit="шт", stock_quantity=7, is_available=index != 1)
            for index, article in enumerate([str(uuid4().int), marker + "-²", marker + "-other"])
        ]
        products[0].unit = "кг"
        products[0].product_type = "weight"
        products[0].quantity_step = products[0].min_quantity = Decimal("0.1")
        products[0].stock_quantity = Decimal("2.5")
        session.add_all(products)
        await session.flush()
        for product in products[:2]:
            session.add(ProductStock(product_id=product.id, pickup_point_id=store,
                                     price=95, old_price=120, stock_quantity=product.stock_quantity))
        await session.commit()

    async def get(path="", **params):
        status, response = await call(api, "/api/products" + path + "?" + urlencode({"store_id": store, **params}))
        assert status == 200, (path, status, response)
        return response

    try:
        yield get, category, products, store
    finally:
        async with factory() as session:
            ids = [product.id for product in products]
            await session.execute(delete(ProductStock).where(ProductStock.product_id.in_(ids)))
            await session.execute(delete(Product).where(Product.id.in_(ids)))
            await session.execute(delete(Category).where(Category.id == category.id))
            await session.commit()


@pytest.mark.asyncio
async def test_active_offer_changes_cached_store_prices_and_filters(catalog, staff_api, address_database):
    get, category, products, store = catalog
    api, admin = staff_api
    factory, _ = address_database
    product = products[0]
    paths = [
        ("", {"category_id": category.id, "in_stock": True}),
        ("/search", {"q": product.name}),
        ("/new", {"category_id": category.id, "in_stock": True}),
    ]

    stores_url = f"/api/admin/products/{product.id}/stores"

    async def verify(price):
        status, stores = await call(api, stores_url, token=admin)
        assert status == 200
        store_row = next(row for row in stores if row["store_id"] == store)
        assert Decimal(store_row["price"]) == 95
        assert Decimal(store_row["customer_price"]) == price
        for path, query in paths:
            row = next(item for item in (await get(path, **query))["items"] if item["id"] == product.id)
            assert (Decimal(row["price"]), Decimal(row["old_price"])) == (price, 120)
        assert Decimal((await get("/facets", category_id=category.id))["min_price"]) == price
        assert (await get(category_id=category.id, max_price=80, in_stock=True))["total"] == int(price <= 80)
        for path in (f"/{product.id}", f"/slug/{product.slug}"):
            detail = await get(path)
            assert Decimal(detail["price"]) == price
            branch = next(item for item in detail["stores_stock"] if item["store_id"] == store)
            assert Decimal(branch["price"]) == price

    await verify(95)
    path = "/api/admin/discounts"
    ids = []
    try:
        for target, targets, kind, value, expected in [
            ("category", {"category_ids": [category.id]}, "percent", 35, 78),
            ("product", {"product_ids": [products[1].id, product.id]}, "fixed_price", 70, 70),
        ]:
            status, created = await call(api, path, "POST", {
                "name": category.slug + target, "type": target, **targets,
                "discount_type": kind, "discount_value": value,
            }, admin)
            assert status == 201, created
            ids.append(created["id"])
            await verify(expected)
            if target == "category":
                for changes, base, final in [
                    ({"price": None}, 210, Decimal("162.50")),
                    ({"price": 65, "old_price": 120}, 65, 65),
                    ({"price": 95, "old_price": 120}, 95, expected),
                ]:
                    status, result = await call(api, f"{stores_url}/{store}", "PATCH", changes, admin)
                    assert status == 200
                    assert Decimal(result["price"]) == base
                    assert Decimal(result["customer_price"]) == final
                    assert Decimal((await get(f"/{product.id}"))["price"]) == final
        for campaign, price in zip(reversed(ids), (78, 95)):
            status, response = await call(api, f"{path}/{campaign}", "DELETE", token=admin)
            assert status == 200, response
            await verify(price)
    finally:
        async with factory() as session:
            await session.execute(delete(Discount).where(Discount.id.in_(ids)))
            await session.commit()


@pytest.mark.asyncio
async def test_numeric_article_is_not_limited_to_a_database_id(catalog):
    get, category, products, _ = catalog
    product = products[0]
    for path, params, key in [
        ("", {"article": product.article}, "items"),
        ("/search", {"q": product.article}, "items"),
        ("/search", {"q": category.name, "article": product.article}, "items"),
        ("/search/suggestions", {"q": product.article}, "products"),
    ]:
        assert [row["id"] for row in (await get(path, **params))[key]] == [product.id]
    assert [row["id"] for row in (await get("/search", q=category.name + "-²"))["items"]] == [products[1].id]
    for query in ("22²", "9" * 100):
        assert (await get("/search", q=query))["items"] == []
    assert (await get("/search", q=f"арт. {product.id}"))["items"][0]["id"] == product.id


@pytest.mark.asyncio
async def test_store_category_includes_stocked_descendants_before_pagination(catalog, staff_api, address_database):
    get, leaf, _, store = catalog
    factory, _ = address_database
    api, _ = staff_api
    async with factory() as session:
        root = Category(name="Root" + leaf.name, slug=leaf.slug + "-root")
        session.add(root)
        await session.flush()
        parent = Category(name="Branch" + leaf.name, slug=leaf.slug + "-branch", parent_id=root.id)
        empty = Category(name="A" + leaf.name, slug=leaf.slug + "-empty", parent_id=root.id)
        session.add_all([parent, empty])
        await session.flush()
        await session.execute(update(Category).where(Category.id == leaf.id).values(parent_id=parent.id))
        await session.commit()

    async def categories(path="", **params):
        status, response = await call(api, "/api/categories" + path + "?" + urlencode({"store_id": store, **params}))
        assert status == 200, response
        return response

    try:
        assert (await get(category_id=root.id, in_stock=True))["total"] == 1
        page = await categories(parent_id=root.id, limit=1)
        assert page["total"] == 1
        assert [(row["id"], row["products_count"]) for row in page["items"]] == [(parent.id, 1)]
        assert (await categories(parent_id=root.id, include_empty=True))["total"] == 2
        assert (await categories(f"/{root.id}"))["products_count"] == 1
        assert (await categories(f"/slug/{parent.slug}"))["products_count"] == 1
        tree = await categories("/tree", root_id=root.id, max_depth=1)
        assert tree["items"][0]["products_count"] == 1
        suggestions = await get("/search/suggestions", q=root.name)
        assert [c["id"] for c in suggestions["categories"]] == [root.id]
    finally:
        async with factory() as session:
            await session.execute(update(Category).where(Category.id == leaf.id).values(parent_id=None))
            await session.execute(delete(Category).where(Category.id.in_([root.id, parent.id, empty.id])))
            await session.commit()


@pytest.mark.asyncio
async def test_search_suggestions_match_store_assortment_and_prices(catalog):
    get, category, products, _ = catalog
    suggestions = (await get("/search/suggestions", q=category.name))["products"]
    search = (await get("/search", q=category.name))["items"]
    expected = {p.id: Decimal(95) for p in products[:2]}
    assert {row["id"]: Decimal(row["price"]) for row in search} == expected
    assert {row["id"]: Decimal(row["price"]) for row in suggestions} == expected


@pytest.mark.asyncio
async def test_cyrillic_search_preserves_literal_percent_and_underscore(catalog, staff_api, address_database):
    get, category, products, _ = catalog
    factory, _ = address_database
    api, admin = staff_api
    async with factory() as session:
        first = await session.get(Product, products[0].id)
        other = await session.get(Product, products[1].id)
        first.name = f"Ёжик_% {category.slug}"
        other.name = f"ЁжикАБ {category.slug}"
        await session.commit()

    term = f"ёЖИК_% {category.slug}"
    results = await get("/search", q=term)
    suggestions = await get("/search/suggestions", q=term.upper())
    status, listing = await call(api, "/api/admin/products?" + urlencode({"q": term}), token=admin)
    assert status == 200
    for items in (results["items"], suggestions["products"], listing["items"]):
        assert [row["id"] for row in items] == [first.id]


@pytest.mark.asyncio
async def test_store_filters_honor_manual_unavailability_even_with_stock(catalog):
    get, category, products, store = catalog
    available, paused, _ = products
    for path in ["", "/search", "/new", "/discounted", "/popular"]:
        params = {"q": category.name} if path == "/search" else {}
        data = await get(path, category_id=category.id, in_stock=True, **params)
        assert [row["id"] for row in data["items"]] == [available.id], path
        if path in ("", "/search"):
            data = await get(path, category_id=category.id, in_stock=False, **params)
            assert [row["id"] for row in data["items"]] == [paused.id]
    assert (await get("/facets", category_id=category.id))["total_count"] == 1
    assert (await get(f"/{available.id}/recommendations"))["items"] == []
    assert (await get(f"/{available.id}/similar"))["items"] == []
    detail = await get(f"/{paused.id}")
    assert detail["is_available"] is False
    assert next(row for row in detail["stores_stock"] if row["store_id"] == store)["is_available"] is False


@pytest.mark.asyncio
async def test_low_stock_unit_agrees_across_catalog_search_and_details(catalog, staff_api):
    get, category, products, _ = catalog
    expected = "Осталось 2.5 кг"
    _, default_catalog = await call(staff_api[0], f"/api/products?category_id={category.id}&in_stock=true")
    assert next(item for item in default_catalog["items"] if item["id"] == products[0].id)["stock_display"] == expected
    assert (await get(category_id=category.id, in_stock=True))["items"][0]["stock_display"] == expected
    assert (await get("/search", q=products[0].article))["items"][0]["stock_display"] == expected
    assert (await get(f"/{products[0].id}"))["stock_display"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"price": 98}, {"stock_quantity": 6}])
async def test_store_edits_do_not_reenable_manually_paused_products(catalog, staff_api, changes):
    get, _, products, store = catalog
    api, admin = staff_api
    paused = products[1]
    status, updated = await call(api, f"/api/admin/products/{paused.id}/stores/{store}", "PATCH", changes, admin)
    assert status == 200, updated
    assert Decimal(updated["price"]) == changes.get("price", 95)
    assert Decimal(updated["stock_quantity"]) == changes.get("stock_quantity", 7)
    detail = await get(f"/{paused.id}")
    assert detail["is_available"] is False
    assert (await get("/search", q=paused.name, in_stock=True))["items"] == []


@pytest.mark.asyncio
async def test_search_filters_count_descendants_and_use_full_store_price_range(catalog, address_database):
    get, category, products, store = catalog
    factory, _ = address_database
    async with factory() as session:
        child = Category(name=category.name + " child", slug=category.slug + "-child", parent_id=category.id)
        session.add(child)
        await session.flush()
        item = Product(name=category.name + " child", slug=category.slug + "-item",
                       category_id=child.id, unit="шт", price=1000, stock_quantity=7)
        session.add(item)
        products.append(item)
        await session.flush()
        session.add(ProductStock(product_id=item.id, pickup_point_id=store, stock_quantity=3, price=550))
        await session.commit()
    try:
        params = dict(q=category.name, in_stock=True, limit=1, sort="price_asc")
        for page, expected in [(1, products[0]), (2, item)]:
            data = await get("/search", **params, page=page)
            assert data["total"] == 2 and data["items"][0]["id"] == expected.id
            assert data["category_counts"] == {str(category.id): 2, str(child.id): 1}
            assert Decimal(data["price_upper_bound"]) == 550
        cheaper = await get("/search", **params, max_price="100.00")
        assert cheaper["total"] == 1 and cheaper["category_counts"] == {str(category.id): 1}
        assert Decimal(cheaper["price_upper_bound"]) == 550
        subtree = await get("/search", **params, category_id=child.id)
        assert subtree["total"] == 1 and subtree["items"][0]["id"] == item.id
        assert subtree["category_counts"] == {str(category.id): 2, str(child.id): 1}
    finally:
        async with factory() as session:
            await session.execute(delete(ProductStock).where(ProductStock.product_id == item.id))
            await session.execute(delete(Product).where(Product.id == item.id))
            await session.execute(delete(Category).where(Category.id == child.id))
            await session.commit()


@pytest.mark.asyncio
async def test_store_related_items_are_filtered_before_the_limit(catalog, address_database):
    get, category, products, store = catalog
    factory, _ = address_database
    async with factory() as session:
        for index in range(5):
            product = Product(name=f"{category.name} related {index}", slug=f"{category.slug}-rel-{index}",
                              category_id=category.id, unit="шт", price=100, stock_quantity=7, popularity=10-index)
            session.add(product)
            products.append(product)
        await session.flush()
        session.add(ProductStock(product_id=products[-1].id, pickup_point_id=store, stock_quantity=2, price=90))
        await session.commit()
    detail = await get(f"/{products[0].id}", with_similar=True)
    assert [(item["id"], Decimal(item["price"])) for item in detail["similar"]] == [(products[-1].id, 90)]


@pytest.mark.asyncio
@pytest.mark.parametrize("sort", ["name_asc", "name_desc"])
async def test_search_name_sort_matches_catalog_across_pages(catalog, sort):
    get, category, products, _ = catalog
    expected = sorted([item.name for item in products[:2]], reverse=sort == "name_desc")
    for page, name in enumerate(expected, 1):
        result = await get("/search", q=category.name, sort=sort, limit=1, page=page)
        assert [item["name"] for item in result["items"]] == [name]


@pytest.mark.asyncio
async def test_food_label_survives_admin_edit_and_public_cache(catalog, staff_api):
    get, _, products, _ = catalog
    api, admin = staff_api
    item = products[0]
    endpoint = f"/api/admin/products/{item.id}"
    assert (await get(f"/{item.id}")).get("food_info") is None
    label = {"basis": "100 мл", "kcal": "47", "fat": "0", "protein": "3.2", "ingredients": "Молоко"}
    for payload in ({"food_info": label}, {"description": "Свежее молоко"}):
        status, response = await call(api, endpoint, "PATCH", payload, admin)
        assert status == 200, response
        detail = await get(f"/{item.id}")
        assert {k: detail["food_info"][k] for k in label} == label
    status, admin_detail = await call(api, endpoint, token=admin)
    assert status == 200 and admin_detail["food_info"]["fat"] == "0"
    for invalid in ({"protein": -1}, {"fat": 101}, {"carbs": "0.001"}, {"basis": "кг"}, {"brand": " "}):
        status, _ = await call(api, endpoint, "PATCH", {"food_info": invalid}, admin)
        assert status in (400, 422)
    assert (await get(f"/{item.id}"))["food_info"]["protein"] == "3.2"
    status, _ = await call(api, endpoint, "PATCH", {"food_info": None}, admin)
    assert status == 200
    assert (await get(f"/{item.id}")).get("food_info") is None


@pytest.mark.asyncio
async def test_exact_barcode_preserves_zero_and_respects_store(catalog, address_database, staff_api):
    get, _, products, store = catalog
    factory, _ = address_database
    code = "00" + str(uuid4().int)[:11]
    async with factory() as session:
        for index, suffix in enumerate(("", "1", "2")):
            row = await session.get(Product, products[index].id)
            row.barcode = code + suffix
        await session.commit()
    assert [i["id"] for i in (await get(barcode=code))["items"]] == [products[0].id]
    assert (await get(barcode=code[1:]))["total"] == 0
    assert (await get(barcode=code + "2"))["total"] == 0
    for invalid in ("", "123", "12345A", "1" * 33):
        status, _ = await call(staff_api[0], "/api/products?" + urlencode({"store_id": store, "barcode": invalid}))
        assert status == 400


@pytest.mark.asyncio
async def test_store_label_filters_and_facets_follow_admin_updates(catalog, staff_api):
    get, category, products, _ = catalog
    api, admin = staff_api
    endpoint = f"/api/admin/products/{products[0].id}"
    brand = "Марка" + uuid4().hex[:6]
    assert (await get("/facets", category_id=category.id))["brands"] == []
    for confirmed in (True, False, None):
        info = {"brand": brand, "gluten_free": confirmed}
        status, response = await call(api, endpoint, "PATCH", {"food_info": info}, admin)
        assert status == 200, response
        facets = await get("/facets", category_id=category.id)
        assert facets["brands"] == [brand]
        assert facets["has_gluten_free"] is (confirmed is True)
        for path, query in [("", {}), ("/search", {"q": category.name})]:
            assert (await get(path, brand=brand, **query))["total"] == 1
            assert (await get(path, brand=brand[:-1], **query))["total"] == 0
            for flag in (True, False):
                data = await get(path, category_id=category.id, gluten_free=flag, **query)
                assert data["total"] == int(confirmed is flag)
    assert (await get("/search", q=brand))["items"][0]["id"] == products[0].id


@pytest.mark.asyncio
async def test_discount_facets_match_store_listing_and_have_separate_cache(catalog, address_database):
    get, category, products, store = catalog
    factory, _ = address_database
    async with factory() as session:
        session.add(ProductStock(product_id=products[2].id, pickup_point_id=store,
                                 price=1490, old_price=None, stock_quantity=2))
        await session.commit()

    general = await get("/facets", category_id=category.id)
    assert Decimal(general["max_price"]) == 1490
    sale = await get("/facets", category_id=category.id, has_discount=True)
    listing = await get(category_id=category.id, has_discount=True, in_stock=True)
    assert sale["total_count"] == listing["total"] == 1
    assert Decimal(sale["min_price"]) == Decimal(sale["max_price"]) == Decimal(listing["items"][0]["price"]) == 95
    assert await get("/facets", category_id=category.id) == general


@pytest.mark.asyncio
async def test_search_facets_match_results_without_leaking_catalog_prices(catalog, address_database):
    get, category, products, store = catalog
    factory, _ = address_database
    async with factory() as session:
        session.add(ProductStock(product_id=products[2].id, pickup_point_id=store,
                                 price=549, old_price=None, stock_quantity=2))
        await session.commit()

    general = await get("/facets", category_id=category.id)
    assert Decimal(general["min_price"]) == 95
    query = {"q": products[2].name, "category_id": category.id}
    listing = await get("/search", **query, in_stock=True)
    bounds = await get("/facets", **query)
    assert bounds["total_count"] == listing["total"] == 1
    assert Decimal(bounds["min_price"]) == Decimal(bounds["max_price"]) == Decimal(listing["items"][0]["price"]) == 549
    assert await get("/facets", category_id=category.id, q="  " + products[2].name.upper() + " ") == bounds
    assert (await get("/facets", **query, has_discount=True))["total_count"] == 0
    assert (await get("/facets", category_id=category.id, q=products[0].article))["total_count"] == 1
    assert await get("/facets", category_id=category.id) == general


@pytest.mark.asyncio
async def test_price_range_only_excludes_unavailable_products_when_requested(catalog, address_database):
    get, category, products, store = catalog
    factory, _ = address_database
    async with factory() as session:
        unavailable = await session.scalar(select(ProductStock).where(
            ProductStock.product_id == products[1].id, ProductStock.pickup_point_id == store,
        ))
        unavailable.price = Decimal("290")
        unavailable.old_price = None
        await session.commit()

    for params in ({"q": category.name}, {}):
        params["category_id"] = category.id
        full = await get("/facets", **params, include_unavailable=True)
        in_stock = await get("/facets", **params)
        assert full["total_count"] == 2
        assert Decimal(full["max_price"]) == 290
        assert in_stock["total_count"] == 1
        assert Decimal(in_stock["max_price"]) == 95
        assert await get("/facets", **params, include_unavailable=True) == full


@pytest.mark.asyncio
async def test_search_discount_filter_scopes_rows_counts_and_price_bound(catalog, address_database):
    get, category, products, store = catalog
    factory, _ = address_database
    async with factory() as session:
        session.add(ProductStock(product_id=products[2].id, pickup_point_id=store,
                                 price=549, old_price=None, stock_quantity=2))
        await session.commit()

    query = {"q": category.name, "in_stock": True}
    assert (await get("/search", **query))["total"] == 2
    for discounted, product, price in [(True, products[0], 95), (False, products[2], 549)]:
        listing = await get("/search", **query, has_discount=discounted)
        assert [item["id"] for item in listing["items"]] == [product.id]
        assert listing["total"] == listing["category_counts"][str(category.id)] == 1
        assert Decimal(listing["price_upper_bound"]) == price


@pytest.mark.asyncio
async def test_product_cards_include_all_visible_photos_in_display_order(catalog, address_database):
    get, category, products, _ = catalog
    factory, _ = address_database
    product_id = products[0].id
    async with factory() as session:
        for name, position in [("side", 2), ("back", 1), ("hidden", 0), ("front", 3)]:
            session.add(ProductImage(product_id=product_id, url=f"/media/{name}.jpg", sort_order=position,
                                     is_main=name == "front", is_deleted=name == "hidden"))
        await session.commit()
    try:
        for path in ["", "/discounted", "/new", "/popular"]:
            data = await get(path, category_id=category.id, in_stock=True)
            item = next(row for row in data["items"] if row["id"] == product_id)
            assert item["gallery_urls"] == ["/media/front.jpg", "/media/back.jpg", "/media/side.jpg"], path
    finally:
        async with factory() as session:
            await session.execute(delete(ProductImage).where(ProductImage.product_id == product_id))
            await session.commit()
