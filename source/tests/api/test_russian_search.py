from urllib.parse import urlencode
from uuid import uuid4

import pytest
from sqlalchemy import delete

from source.db.models.choises.enum import UserRole
from source.db.models.delivery_zone import DeliveryZone
from source.db.models.pickup_point import PickupPoint
from source.db.models.user import User
from source.repositories.delivery_zone import DeliveryZoneRepository
from source.repositories.pickup_point import PickupPointRepository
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
