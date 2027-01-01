from datetime import datetime, timedelta
from urllib.parse import urlencode
from uuid import uuid4

import pytest
from sqlalchemy import delete

from source.api.api_v1.views.products import get_search_suggestions
from source.config.settings import settings
from source.db.models.category import Category
from source.db.models.choises.enum import UserRole
from source.db.models.delivery_zone import DeliveryZone
from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.db.models.user import User
from source.repositories.category import CategoryRepository
from source.repositories.delivery_zone import DeliveryZoneRepository
from source.repositories.pickup_point import PickupPointRepository
from source.repositories.product import ProductRepository
from source.schemas.pydantic.admin_product import AdminProductListQueryParams
from source.schemas.pydantic.product import ProductListQueryParams, ProductSearchQueryParams
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
@pytest.mark.parametrize("role,resource", [(UserRole.CUSTOMER, "users"), (UserRole.PICKER, "staff")])
async def test_admin_search_matches_cyrillic_name(address_database, staff_api, role, resource):
    factory, user_id = address_database
    api, token = staff_api
    name = f"Стажёр {uuid4().hex[:12]}"
    async with factory() as session:
        user = await session.get(User, user_id)
        user.name = name
        user.role = role
        await session.commit()

    status, data = await call(api, f"/api/admin/{resource}?" + urlencode({"q": name.upper()}), token=token)
    assert status == 200
    assert data["total"] == 1
    assert [(row["id"], row["name"]) for row in data["items"]] == [(user_id, name)]


@pytest.mark.asyncio
async def test_city_selection_and_duplicate_checks_ignore_case(address_database, staff_api):
    factory, _ = address_database
    api, token = staff_api
    city = f"Озёрск {uuid4().hex[:12]}"
    zone = DeliveryZone(city=city, name="Север")
    point = PickupPoint(city=city, address="Улица Лесная", name="Северный")
    async with factory() as session:
        session.add_all([zone, point])
        await session.commit()
    try:
        for resource, item in [
            ("delivery/pickup-points", point),
            ("admin/delivery/pickup-points", point),
            ("admin/delivery/zones", zone),
        ]:
            status, data = await call(
                api, f"/api/{resource}?" + urlencode({"city": city.upper()}),
                token=token if resource.startswith("admin/") else None,
            )
            assert status == 200
            assert [row["id"] for row in data["items"]] == [item.id]
        async with factory() as session:
            repo = DeliveryZoneRepository()
            match = await repo.find_by_city(session=session, city="г. " + city.upper())
            existing = await repo.get_by_name_and_city(session=session, city=city.lower(), name="СЕВЕР")
            pickup = await PickupPointRepository().get_by_city_and_address(
                session=session, city=city.lower(), address="улица лесная",
            )
            assert match.id == existing.id == zone.id
            assert pickup.id == point.id
    finally:
        async with factory() as session:
            await session.execute(delete(DeliveryZone).where(DeliveryZone.id == zone.id))
            await session.execute(delete(PickupPoint).where(PickupPoint.id == point.id))
            await session.commit()


@pytest.mark.asyncio
async def test_delivery_tariff_requires_a_whole_city_and_handles_city_abbreviations(address_database):
    factory, _ = address_database
    async with factory() as session:
        place = f"{uuid4().hex[:8]} Озёрск"
        city = DeliveryZone(name="Город", city=place)
        suburb = DeliveryZone(name="Пригород", city=f"пос. {place}ое")
        town = DeliveryZone(name="Центр", city=f"Городец {place}")
        session.add_all([city, suburb, town])
        await session.flush()

        async def quote(value):
            return await DeliveryZoneRepository().find_by_city(session=session, city=value)

        assert await quote(f"{place}ская") is None
        assert await quote(f"Другой {place}") is None
        assert await quote(f"Г. {place.upper()}") == city
        assert await quote(f"город  {place.replace('ё', 'е')}") == city
        assert await quote(f"{place} г.") == city
        assert await quote(f"{place}ое") == suburb
        assert await quote(f"посёлок {place}ое") == suburb
        assert await quote(f"Городец {place}") == town
        assert await quote(f"ородец {place}") is None


@pytest.mark.asyncio
async def test_delivery_tariff_is_visible_even_outside_the_filtered_admin_page(address_database, staff_api):
    factory, _ = address_database
    api, token = staff_api
    city = f"Грозный {uuid4().hex[:9]}"
    disabled = DeliveryZone(city=city, name="Закрыта", is_active=False)
    deleted = DeliveryZone(city=city, name="Удалена", is_deleted=True)
    main = DeliveryZone(city=city, name="Основная", sort_order=10)
    second = DeliveryZone(city=f"г. {city.upper()}", name="Запасная", sort_order=1)
    zones = [disabled, deleted, main, second]
    async with factory() as session:
        session.add_all(zones)
        await session.commit()
    try:
        status, data = await call(
            api,
            "/api/admin/delivery/zones?" + urlencode({"city": second.city, "q": "Запасная"}),
            token=token,
        )
        assert status == 200
        assert [item["id"] for item in data["items"]] == [second.id]
        assert data["items"][0]["tariff_zone_id"] == main.id
        assert data["items"][0]["tariff_zone_name"] == main.name
        async with factory() as session:
            repo = DeliveryZoneRepository()
            match = await repo.find_by_city(session=session, city=city)
            assert match.id == main.id
            match.is_active = False
            await session.flush()
            assert (await repo.find_by_city(session=session, city=city)).id == second.id
    finally:
        async with factory() as session:
            await session.execute(delete(DeliveryZone).where(DeliveryZone.id.in_([z.id for z in zones])))
            await session.commit()


@pytest.mark.asyncio
async def test_admin_product_search_includes_catalog_matches_and_keeps_admin_filters(address_database):
    factory, _ = address_database
    async with factory() as session:
        category = Category(name="Напитки", slug=uuid4().hex)
        session.add(category)
        await session.flush()

        def add(name, **fields):
            product = Product(
                name=name, category_id=category.id, slug=uuid4().hex, price=90, unit="шт", **fields,
            )
            session.add(product)
            return product

        juice = add(
            "Сок яблочный", article="MKH-0042", barcode="4601234567890", external_1c_id="one-c-42",
            food_info={"brand": "Садовый"}, search_keywords="нектар", description="Прямой отжим",
        )
        hidden = add("Яблоки Гала", is_active=False)
        add("Яблочное пюре", is_deleted=True)
        await session.flush()
        repo = ProductRepository()

        async def search(q, **filters):
            query = AdminProductListQueryParams(q=q, category_id=category.id, sort="name_asc", **filters)
            rows = await repo.admin_get_list(session=session, query=query)
            return [row.id for row in rows], await repo.admin_count(session=session, query=query)

        assert await search("ябла", limit=1) == ([juice.id], 2)
        assert await search("ябла", page=2, limit=1) == ([hidden.id], 2)
        assert await search("ябла", is_active=False) == ([hidden.id], 1)
        for q in [
            "ябла", "СОК ЯБЛА", "яблочынй", "z,kjxysq", "yablochnyy", "нектар", "Садовый",
            "напитки", "отжим", "арт. MKH-0042", "4601234567890", "one-c-42", str(juice.id),
        ]:
            assert await search(q, is_active=True) == ([juice.id], 1), q
        assert await search("ябл.*") == ([], 0)


@pytest.mark.asyncio
async def test_catalog_typos_respect_store_discount_and_new_products(address_database):
    factory, _ = address_database
    async with factory() as session:
        category = Category(name="Овощи и фрукты", slug=uuid4().hex)
        store, other = PickupPoint(name="Север"), PickupPoint(name="Юг")
        session.add_all([category, store, other])
        await session.flush()
        session.info["store_id"] = store.id

        async def add(name, point, price, old_price=None, days=0, category_id=category.id):
            product = Product(
                name=name, category_id=category_id, slug=uuid4().hex, price=price, unit="кг",
                stock_quantity=5, created_date=datetime.now(settings.tz) - timedelta(days=days),
            )
            session.add(product)
            await session.flush()
            session.add(ProductStock(
                pickup_point_id=point.id, product_id=product.id, stock_quantity=5, price=price, old_price=old_price,
            ))
            return product.id

        sale = await add("Яблоки Гала", store, 80, 100, days=settings.products.new_default_days + 1)
        recent = await add("Яблоки Голден", store, 130)
        await add("Яблоки Гала", other, 50, 70)
        await session.flush()

        categories = await CategoryRepository().search_by_name(session=session, query="ОВАЩИ")
        assert [row.id for row in categories] == [category.id]
        repo = ProductRepository()

        async def search(q, **filters):
            query = ProductSearchQueryParams(q=q, store_id=store.id, sort="price_asc", **filters)
            return [row.id for row in await repo.search_active(session=session, query=query)]

        for q in ["оващи", "ябла", "яблки", "яблокии", "ялбоки", "ялбоко", "яблоко"]:
            assert await search(q) == [sale, recent]
        assert await search("ялбако") == []
        assert await search("ялбоки гала") == [sale]
        assert await search("ябл.*") == []
        assert await search("ялбоки", new_only=True, has_discount=True) == []
        for filters, expected, price in [({"new_only": True}, recent, 130), ({"has_discount": True}, sale, 80)]:
            assert await search("ялбоки", **filters) == [expected]
            query = ProductListQueryParams(store_id=store.id, sort="price_asc", **filters)
            assert [row.id for row in await repo.get_active_list(session=session, query=query)] == [expected]
            params = ProductSearchQueryParams(q="ялбоки", store_id=store.id, **filters)
            assert await repo.get_search_summary(session=session, query=params) == (1, {category.id: 1}, price)
            for q in [None, "ялбоки"]:
                facets = await repo.get_facets(session=session, store_id=store.id, q=q, **filters)
                assert (facets.total_count, facets.min_price, facets.max_price) == (1, price, price)

        meat = Category(name="Колбасы и сосиски", slug=uuid4().hex)
        session.add(meat)
        await session.flush()
        sausage = await add("Колбаса копчёная", store, 220, category_id=meat.id)
        await session.flush()
        for q in ["калбаса", "сосикса"]:
            assert await search(q) == [sausage]
        for q, products, categories in [
            ("калбаса", {sausage}, {meat.id}),
            ("ялбоко", {sale, recent}, set()),
        ]:
            suggestions = await get_search_suggestions.__dishka_orig_func__(
                q=q, session=session, product_repository=repo, category_repository=CategoryRepository(),
            )
            assert {p.id for p in suggestions.products} == products
            assert {c.id for c in suggestions.categories} == categories

        dairy = Category(name="Молочные продукты и яйца", slug=uuid4().hex)
        session.add(dairy)
        await session.flush()
        milk = await add("Молоко 3,2%", store, 90, category_id=dairy.id)
        yogurt = await add("Йогурт греческий 150 г", store, 85, category_id=dairy.id)
        await add("Йогурт питьевой 150 г", store, 75, category_id=dairy.id)
        await add("Шоколад молочный", store, 100, category_id=category.id)
        await add("Ветчина из индейки", store, 100, category_id=meat.id)
        await session.flush()
        for q in ["молко", "vjkjrj", "moloko", "мoлoкo", "молко 3.2%", "молко 3,2"]:
            assert await search(q) == [milk], q
        for q in ["йогурт греч", "греческий йогрт", "yogurt grecheskiy", "йогрт 150 греч"]:
            assert await search(q) == [yogurt], q
        assert await search("молко 3,5") == []
        assert await search("йогрт 15") == []
        assert await search("z,kjrj") == [sale, recent]
        assert await search("ялбоко га", has_discount=True) == [sale]
        assert await search("яблоки го", new_only=True) == [recent]
        carrot = await add("Морковь мытая", store, 30)
        (await session.get(Product, carrot)).popularity = 100
        await session.flush()
        ranked = await repo.search_active(
            session=session, query=ProductSearchQueryParams(q="молко", store_id=store.id),
        )
        assert ranked[0].id == milk
        for q in ["калбаса", "калб", "колбаса", "rjk,fcf", "kolbasa"]:
            suggestions = await get_search_suggestions.__dishka_orig_func__(
                q=q, session=session, product_repository=repo, category_repository=CategoryRepository(),
            )
            assert suggestions.products[0].id == sausage, q
