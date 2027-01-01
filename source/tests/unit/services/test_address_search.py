import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from source.schemas.pydantic.address_search import (
    ProviderRoute, SearchCheck, SearchPreferences, SearchQuery, Suggestion,
)
from source.services import address_search as search
from source.services.address_providers import address_query, dadata_rows, photon_rows, select_rows, yandex_rows


def test_local_address_search_cannot_be_sent_for_provider_diagnostics():
    assert SearchQuery(query="Победы", local_only=True).local_only
    assert not SearchCheck(query="Победы", local_only=False).local_only
    for provider in (None, "photon"):
        with pytest.raises(ValidationError, match="локальн"):
            SearchCheck(query="Победы", local_only=True, provider=provider)


def test_routes_and_validation():
    assert ProviderRoute().chain() == ["photon", "dadata", "yandex"]
    assert ProviderRoute(automatic=False).chain() == ["photon"]
    for route in ({"first": "photon"}, {"second": "dadata"}, {"first": None}, {"primary": "unknown"}):
        with pytest.raises(ValidationError):
            ProviderRoute(**route)
    for request in ({"query": " а "}, {"query": "город", "apartment": "11"}, {"query": "город", "provider": "photon"}):
        with pytest.raises(ValidationError):
            SearchQuery(**request)


@pytest.mark.parametrize("text", [
    "Кизляр, улица Победы, дом 87А.",
    "Кизляр, улица Победы, д. № 87 A,",
    " Кизляр,  улица Победы87А. ",
    "Кизляр, улица Победы, 087А, кв. 5",
])
def test_full_address_with_house_suffix(text):
    assert address_query(SearchCheck(query=text).query) == "Кизляр, улица Победы 87А"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["photon", "dadata", "yandex"])
async def test_address_check_uses_house_search_for_pasted_address(provider):
    client = MagicMock()
    response = MagicMock()
    response.json = AsyncMock(return_value={
        "features": [], "suggestions": [], "response": {"GeoObjectCollection": {"featureMember": []}},
    })
    client.get.return_value.__aenter__.return_value = response
    client.post.return_value.__aenter__.return_value = response
    query = SearchCheck(query="Кизляр, улица Победы, дом 87А.")
    await search.lookup(client, provider, query)
    expected = "Кизляр, улица Победы 87А"
    if provider == "dadata":
        body = client.post.call_args.kwargs["json"]
        assert body["query"] == expected and body["to_bound"]["value"] == "house"
    else:
        params = client.get.call_args.kwargs["params"]
        if provider == "photon":
            assert params["q"] == expected and params["layer"] == "house"
        else:
            assert params["geocode"] == expected
    correct = Suggestion(city="Кизляр", street="улица Победы", house="87А", latitude=43.8, longitude=46.7)
    other = correct.model_copy(update={"house": "87"})
    assert select_rows(iter([other, correct]), query) == [correct]


def test_photon_city_house_letter_and_coordinates():
    query = SearchQuery(city="г. Кизляр", query="ул. Победы, д. 87а")
    def feature(city, house):
        return {"properties": {"city": city, "street": "улица Победы", "countrycode": "RU", "housenumber": house},
                "geometry": {"coordinates": [46.73, 43.84]}}
    data = {"features": [feature("Махачкала", "87А"), feature("Кизляр", "87"), feature("Кизляр", None),
                         feature("Кизляр", "87А"), feature("Кизляр", "87А")]}
    rows = select_rows(photon_rows(data, False), query)
    assert [row.model_dump() for row in rows] == [
        Suggestion(city="Кизляр", street="улица Победы", house="87А", longitude=46.73, latitude=43.84).model_dump()
    ]


def test_city_search_only_and_cap():
    data = {"features": [{"properties": {"name": f"Город {i}", "type": "city", "countrycode": "RU"}}
                         for i in range(15)]}
    rows = select_rows(photon_rows(data, True), SearchQuery(kind="city", query="Город"))
    assert len(rows) == 12
    assert all(r.street == "" and r.latitude is None for r in rows)


def test_city_exact_match_precedes_limit_and_repeated_names():
    names = ["Кизлярский сельсовет", "Кизлярское сельское поселение", "Кизнер", "Килер",
             "Кизел", "Кизилюрт", *(f"Город {i}" for i in range(6))]
    query = SearchQuery(kind="city", query="г. кизляр")
    rows = select_rows((Suggestion(city=name) for name in [*names, "Кизляр", "КИЗЛЯР"]), query)
    assert [row.city for row in rows] == ["Кизляр", *names[:11]]


def test_street_suggestions_still_limited_to_five():
    rows = (Suggestion(city="Кизляр", street=f"Улица {i}") for i in range(8))
    assert len(select_rows(rows, SearchQuery(query="Улица"))) == 5


@pytest.mark.parametrize("query", ["Ленина 1", "Махачкала, пл. Ленина, д. 1", "Лени 1"])
def test_house_search_rejects_same_number_on_unrelated_street(query):
    correct = Suggestion(city="Махачкала", street="площадь Ленина", house="1", latitude=42.98, longitude=47.5)
    other = Suggestion(city="Махачкала", street="пр-кт Расула Гамзатова", house="1")
    request = SearchQuery(city="Махачкала", query=query)
    assert select_rows(iter([other, correct]), request) == [correct]
    assert not select_rows(iter([other]), request)


def test_partial_street_never_selects_an_arbitrary_house():
    street = Suggestion(city="Кизляр", street="ул Победы")
    house = Suggestion(city="Кизляр", street="ул Победы", house="1")
    request = SearchQuery(city="Кизляр", query="Побед")
    assert select_rows(iter([house, street]), request) == [street]


def test_dadata_preserves_building_and_omits_approximate_coordinates():
    data = {"suggestions": [{"data": {"city": "Кизляр", "street_with_type": "ул Победы", "house": "87",
                                       "block": "2", "qc_geo": "2", "geo_lat": "43.8", "geo_lon": "46.7"}}]}
    assert list(dadata_rows(data, False)) == [Suggestion(city="Кизляр", street="ул Победы", house="87", building="2",
                                                    map_center=(43.8, 46.7))]


def test_yandex_components():
    meta = {"precision": "exact", "Address": {"country_code": "RU", "Components": [
        {"kind": "locality", "name": "Махачкала"}, {"kind": "street", "name": "площадь Ленина"},
        {"kind": "house", "name": "1"}]}}
    geo = {"metaDataProperty": {"GeocoderMetaData": meta}, "Point": {"pos": "47.5 42.98"}}
    data = {"response": {"GeoObjectCollection": {"featureMember": [{"GeoObject": geo}]}}}
    assert list(yandex_rows(data, False)) == [
        Suggestion(city="Махачкала", street="площадь Ленина", house="1", latitude=42.98, longitude=47.5)]


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", ["slow", "empty", "timeout", "error"])
async def test_reserve_and_statistics(monkeypatch, behavior):
    calls = []
    cancelled = asyncio.Event()

    async def lookup(client, provider, query, candidates):
        calls.append(provider)
        if provider == "photon":
            if behavior == "slow":
                try:
                    await asyncio.sleep(3)
                finally:
                    cancelled.set()
            if behavior == "error":
                raise ValueError
            if behavior == "timeout":
                raise TimeoutError
            return []
        return [Suggestion(city="Кизляр", street="Победы", house="87А")]

    count = AsyncMock()
    monkeypatch.setattr(search, "count", count)
    monkeypatch.setattr(search, "HEDGE_SECONDS", 0.01)
    monkeypatch.setattr(search, "configured", lambda provider: True)
    monkeypatch.setattr(search, "lookup", lookup)
    prefs = SearchPreferences(admin=ProviderRoute(automatic=False))
    query = SearchQuery(query="Победы")
    result = await asyncio.wait_for(search.search(query, "website", prefs, None), timeout=1)
    assert result.provider == "dadata"
    assert calls == ["photon", "dadata"]
    assert cancelled.is_set() == (behavior == "slow")
    assert count.await_args.args[1]["website:hit:1"] == 1
    assert count.await_args.args[1]["website:misses"] == 0
    expected = behavior
    assert count.await_args.args[1][f"website:reason:{expected}"] == 1
    if behavior == "empty":
        assert not (await search.search(query, "admin", prefs, None)).items
        assert calls[-1] == "photon"
        assert count.await_args.args[1]["admin:misses"] == 1


@pytest.mark.asyncio
async def test_unconfigured_provider_skipped(monkeypatch):
    monkeypatch.setattr(search, "count", AsyncMock())
    monkeypatch.setattr(search, "configured", lambda provider: provider == "yandex")
    lookup = AsyncMock(return_value=[Suggestion(city="Кизляр")])
    monkeypatch.setattr(search, "lookup", lookup)
    query = SearchQuery(query="Киз", kind="city")
    assert (await search.search(query, "admin", SearchPreferences(), None)).provider == "yandex"
    lookup.assert_awaited_once()
    redis = AsyncMock()
    result = await search.check(SearchCheck(query="Кизляр", provider="dadata"), redis)
    assert result[0].status == "unconfigured"
    lookup.assert_awaited_once()


def test_building_number_is_distinct_from_house():
    data = {"features": [
        {"properties": {"city": "Кизляр", "street": "ул Победы", "countrycode": "RU", "housenumber": number},
         "geometry": {"coordinates": [46.73, 43.84]}} for number in ("2", "87", "87к1", "87к2")
    ]}
    query = SearchQuery(city="Кизляр", query="ул. Победы, 87, корп. 2")
    rows = select_rows(photon_rows(data, False), query)
    assert [(row.house, row.building) for row in rows] == [("87", "2")]


@pytest.mark.asyncio
async def test_statistics_include_manual_provider_requests_but_no_extra_searches():
    redis = MagicMock()
    pipeline = MagicMock()
    redis.pipeline.return_value.__aenter__.return_value = pipeline
    pipeline.execute = AsyncMock(return_value=[
        {b"website:searches": b"1", b"website:ms": b"900", b"website:hit:1": b"1",
         b"website:attempt:0": b"1", b"website:attempt:1": b"1", b"photon": b"1", b"dadata": b"1"},
        {b"website:searches": b"1", b"website:ms": b"100", b"website:misses": b"1",
         b"website:attempt:0": b"1", b"photon": b"2"},
        None, None, None,
    ])
    report = await search.overview(SearchPreferences(), 2, redis)
    usage = report.channels["website"]
    assert (usage.searches, usage.average_ms, usage.misses) == (2, 500, 1)
    assert usage.hits == [0, 1, 0] and usage.attempts == [2, 1, 0]
    assert report.providers["photon"].requests == 3
    assert [day.requests["photon"] for day in report.daily] == [1, 2]
    assert report.channels["admin"].searches == 0


@pytest.mark.asyncio
async def test_history_independent_of_channel_period_and_quota(monkeypatch):
    redis = MagicMock()
    pipeline = MagicMock()
    redis.pipeline.return_value.__aenter__.return_value = pipeline
    pipeline.execute = AsyncMock(return_value=[
        {"website:searches": 1, "website:reason:slow": 1, "dadata": 2,
         "quota:time": 1782813600, "quota:used": 9, "quota:remaining": 0},
        {"website:searches": 6, "dadata": 12},
        {}, None, None, None,
    ])
    monkeypatch.setattr(search, "configured", lambda p: True)
    monkeypatch.setattr(search.settings.address_search, "dadata_secret", "testing")
    report = await search.overview(SearchPreferences(), 1, redis, history_days=2)
    assert report.channels["website"].searches == 1
    assert report.channels["website"].reasons == {"slow": 1}
    assert report.providers["dadata"].requests == 2
    assert report.quota_status == "ok"
    assert report.daily[0].dadata_remaining == 0
    assert report.daily[0].dadata_used == 9
    assert report.daily[1].requests["dadata"] == 12
    assert report.daily[2].requests == {}


@pytest.mark.parametrize("query,city", [
    ("Исмаилова 79 Махачкала", ""), ("Махачкала, улица Исмаилова 79", ""),
    ("Исмаилова 79", "Махачкала"), ("Исмаилова 79, г. Махачкала", "Махачкала"),
])
def test_surname_house_search(query, city):
    row = Suggestion(city="Махачкала", street="ул Абдулхакима Исмаилова", house="79", latitude=42.97, longitude=47.47)
    wrong = [row.model_copy(update=change) for change in [
        {"city": "Герменчик"}, {"house": "79А"}, {"building": "1"}, {"house": "78"},
        {"street": "Малая Исмаилова"}, {"street": "2-я Исмаилова"}, {"street": "ул Абдулхакима Исмаилова-2"},
    ]]
    assert select_rows(iter(wrong + [row]), SearchQuery(query=query, city=city)) == [row]


@pytest.mark.parametrize("query,city", [
    ("Исмаилова 79", ""), ("Д. Исмаилова 79", "Махачкала"), ("проезд Исмаилова 79", "Махачкала"),
])
def test_surname_must_not_override_the_city_initials_or_type(query, city):
    row = Suggestion(city="Махачкала", street="ул Абдулхакима Исмаилова", house="79")
    assert not select_rows(iter([row]), SearchQuery(query=query, city=city))


@pytest.mark.asyncio
async def test_admin_explains_map_hint_and_wrong_house(monkeypatch):
    data = {"city": "Махачкала", "settlement": "Альбурикент", "street": "Липовая", "house": "45",
            "qc_geo": "3", "geo_lat": "42.97", "geo_lon": "47.46"}
    response = MagicMock()
    response.json = AsyncMock(return_value={"suggestions": [
        {"value": "Махачкала, пгт Альбурикент, Липовая, 45", "data": data},
        {"value": "Липовая, 47", "data": dict(data, house="47")},
        {"value": "Другой город", "data": dict(data, city="Омск")},
    ]})
    client = MagicMock()
    client.post.return_value.__aenter__.return_value = response
    monkeypatch.setattr(search, "count", AsyncMock())
    monkeypatch.setattr(search, "configured", lambda _: True)
    result = await search.run_provider(client, "dadata", SearchCheck(query="Махачкала Липовая 45"), None)
    assert result.status == "hint"
    item, = result.items
    assert (item.city, item.parent_city, item.house) == ("Альбурикент", "Махачкала", "45")
    assert item.requires_confirmation and item.map_center == (42.97, 47.46)
    assert item.latitude is item.longitude is None
    assert [row.decision for row in result.candidates] == ["hint", "rejected", "rejected"]
    assert "номер дома" in result.candidates[1].reason and "47" in result.candidates[1].title
    assert "source_title" not in item.model_dump()
    assert set(result.candidates[0].model_dump()) == {"title", "decision", "reason"}
    rejected = await search.run_provider(client, "dadata", SearchCheck(query="Липовая 49", city="Махачкала"), None)
    assert rejected.status == "filtered" and not rejected.items


@pytest.mark.asyncio
@pytest.mark.parametrize("has_exact", [True, False])
async def test_map_hint_keeps_reserve_available(monkeypatch, has_exact):
    hint = Suggestion(city="Альбурикент", street="Липовая", house="45", requires_confirmation=True)
    exact = Suggestion(city="Махачкала", street="Липовая", house="45", latitude=42.97, longitude=47.46)
    lookup = AsyncMock(side_effect=[[hint], [exact] if has_exact else [], []])
    monkeypatch.setattr(search, "count", AsyncMock())
    monkeypatch.setattr(search, "configured", lambda _: True)
    monkeypatch.setattr(search, "lookup", lookup)
    result = await search.search(SearchQuery(query="Липовая 45", city="Махачкала"), "admin", SearchPreferences(), None)
    assert result.items == ([exact] if has_exact else [hint])
    assert lookup.await_count == 3


@pytest.mark.asyncio
async def test_address_point_is_paired_and_cleared_when_moving():
    from source.db.models.address import Address
    from source.repositories.address import AddressRepository
    from source.schemas.pydantic.profile import AddressUpdateRequest

    for invalid in (dict(latitude=40), dict(longitude=None), dict(latitude=92, longitude=42)):
        with pytest.raises(ValidationError):
            AddressUpdateRequest(**invalid)
    address = Address(city="Махачкала", street="Липовая", house="45", latitude=42.97, longitude=47.46)
    repo = AddressRepository()
    repo._build_address_response = lambda row: row
    session = AsyncMock()
    session.add = MagicMock()
    for data, expected in [(dict(apartment="2"), (42.97, 47.46)), (dict(house="47"), (None, None)),
                           (dict(latitude=43, longitude=48), (43, 48))]:
        await repo.update(session=session, address=address, data=AddressUpdateRequest(**data))
        assert (address.latitude, address.longitude) == expected


@pytest.mark.asyncio
async def test_reverse_address_selects_nearest_house_and_rejects_distant_results(monkeypatch):
    from source.schemas.pydantic.address_search import ReversePoint
    from source.services.address_providers import reverse_lookup

    with pytest.raises(ValidationError):
        ReversePoint(latitude=91, longitude=47)
    point = ReversePoint(latitude=42.97, longitude=47.46)
    client = MagicMock()
    response = client.get.return_value.__aenter__.return_value
    response.raise_for_status = MagicMock()

    def feature(number, lat, country="RU"):
        return {"properties": {"countrycode": country, "city": "Махачкала",
                               "street": "Липовая", "housenumber": number},
                "geometry": {"coordinates": [47.46, lat]}}
    response.json = AsyncMock(return_value={"features": [
        feature("34", 42.9704), feature("27/7", 42.9701), feature("12", 42.97, "XX"), feature("", 42.97),
    ]})
    houses = await reverse_lookup(client, "photon", point)
    assert [house.house for house in houses] == ["27/7"]
    assert client.get.call_args.kwargs["params"]["lon"] == 47.46
    response.json.return_value = {"features": [feature("34", 42.98)]}
    assert await reverse_lookup(client, "photon", point) == []

    monkeypatch.setattr(search, "configured", lambda provider: True)
    monkeypatch.setattr(search, "count", AsyncMock())
    lookup = AsyncMock(side_effect=[TimeoutError(), houses])
    monkeypatch.setattr(search, "reverse_lookup", lookup)
    result = await search.search(point, "website", SearchPreferences(), MagicMock())
    assert result.provider == "dadata" and result.items == houses
    assert lookup.await_count == 2
