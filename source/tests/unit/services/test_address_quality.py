from base64 import b64decode, b64encode
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from pydantic import ValidationError

from scripts.check_addresses import check_reference_addresses, run
from source.api.api_v1.views.address_search import suggest
from source.repositories.address_review import identity, search_identity
from source.schemas.pydantic.address_search import CheckResult, SearchQuery, Suggestion
from source.schemas.pydantic.profile import AddressUpdateRequest
from source.services.address_providers import select_rows
from source.services.address_quality import compare


def test_release_checks():
    assert run() == 240
    assert check_reference_addresses() == 400


def result(provider, **changes):
    item = Suggestion(city="Махачкала", street="ул Абдулхакима Исмаилова", house="79",
                      latitude=42.972, longitude=47.48).model_copy(update=changes)
    return CheckResult(provider=provider, items=[item], status="ok", elapsed_ms=13)


@pytest.mark.parametrize("query,confirm", [
    ("Исмалова 79", True), ("А. Исмаилова 79", False), ("Bcvfbkjdf 79", False),
    ("Исмаилова79", False), ("Исмаилова 79 кв. 12", False),
])
def test_smart_input(query, confirm):
    exact = result("dadata").items[0]
    wrong = [exact.model_copy(update=diff) for diff in ({"city": "Каспийск"}, {"house": "79А"},
                                                        {"house": "78"}, {"building": "1"})]
    row, = select_rows(iter(wrong + [exact]), SearchQuery(city=exact.city, query=query))
    assert row.house == "79" and row.city == exact.city
    assert row.requires_confirmation == confirm
    assert (row.latitude is None) == confirm


def test_disagreement_including_third_result():
    primary = result("photon")
    close = result("dadata", street="улица Абдулхакима Исмаилова", latitude=42.9725)
    other = result("yandex", latitude=42.9714)
    agreed = compare([primary, close])
    assert len(agreed.items) == 1 and not agreed.items[0].requires_confirmation
    conflict = compare([primary, close, other])
    item, = conflict.items
    assert item.requires_confirmation and "100" in conflict.issue
    assert item.map_center == (42.972, 47.48) and item.longitude is item.latitude is None


def test_ambiguity_is_not_silently_discarded():
    response = compare([result("yandex"), result("dadata", street="ул Мухтара Исмаилова")])
    assert len(response.items) == 2 and all(r.warning for r in response.items)
    assert "Несколько" in response.issue
    assert not compare([]).items


def test_only_building_identity_is_kept():
    fields = search_identity(SearchQuery(city="Кизляр", query="ул. Победы, 12к2, кв. 45"))
    assert fields == identity("Кизляр", "ул. Победы", "12", "2")
    assert fields["key"] == identity("КИЗЛЯР", "улица Победы", "12", "2")["key"]
    assert fields["key"] != identity("Кизляр", "ул. Победы", "12", "2", "3")["key"]
    assert not identity("Кизляр", "Победы кв 3", "12")
    assert not identity("Кизляр", "Победы", "12", "", "код 123")
    assert not search_identity(SearchQuery(query="Телефон 89281234567", city="Кизляр"))


@pytest.mark.asyncio
async def test_verified_lookup_skips_network_and_unknown_entrance_is_not_substituted(monkeypatch):
    session = AsyncMock()
    repository = AsyncMock()
    repository.get.return_value = None
    monkeypatch.setattr("source.services.address_search.count", AsyncMock())
    remote = AsyncMock()
    monkeypatch.setattr("source.services.address_search.search", remote)
    session.scalar.return_value = SimpleNamespace(city="Кизляр", street="Победы", house="12",
                                                 building="", latitude=43, longitude=46)
    query = SearchQuery(city="Кизляр", query="Победы 12", entrance="1", local_only=True)
    assert (await suggest(session, None, repository, query, "website")).local
    session.scalar.return_value = None
    assert not (await suggest(session, None, repository, query, "website")).items
    remote.assert_not_awaited()


def test_private_photo_encoded_and_exif_removed():
    raw = BytesIO()
    image = Image.new("RGB", (1200, 800))
    exif = Image.Exif()
    exif[270] = "EXIF private"
    image.save(raw, "JPEG", exif=exif)
    payload = AddressUpdateRequest(entrance_photo=b64encode(raw.getvalue()).decode())
    photo = Image.open(BytesIO(b64decode(payload.entrance_photo)))
    assert not photo.getexif() and photo.width == 960
    with pytest.raises(ValidationError):
        AddressUpdateRequest(entrance_photo="not a photo")


@pytest.mark.asyncio
async def test_scheduled_control_respects_lock_and_throttles_alerts(monkeypatch):
    from unittest.mock import MagicMock
    from source.services import address_monitor as monitor
    redis = AsyncMock()
    redis.set.side_effect = [False, True, True, True, True, False, False]
    redis.incr.return_value = 2
    factory = MagicMock()
    session = AsyncMock()
    factory.return_value.__aenter__.return_value = session
    cfg = SimpleNamespace(telegram_enabled=True, telegram_admin_chat_id="test")
    monkeypatch.setattr(monitor.NotificationSettingsRepository, "get", AsyncMock(return_value=cfg))
    monkeypatch.setattr(monitor.settings.telegram, "enabled", True)
    send = AsyncMock()
    monkeypatch.setattr(monitor.TelegramNotificationService, "send_message", send)
    probes = AsyncMock(return_value=[CheckResult(status="timeout", provider="yandex", elapsed_ms=3000)])
    monkeypatch.setattr(monitor, "check", probes)
    monkeypatch.setattr(monitor, "refresh_dadata_quota", AsyncMock())
    await monitor.monitor(redis, factory)
    probes.assert_not_awaited()
    await monitor.monitor(redis, factory)
    await monitor.monitor(redis, factory)
    assert probes.await_count == 3
    send.assert_awaited_once()
    assert "yandex" in send.await_args.kwargs["message"]


def test_settlement_is_never_registered_as_a_house_in_the_parent_city():
    from source.repositories.address_review import pasted_keys, review_identity
    hint = result("dadata", city="Альбурикент", parent_city="Махачкала", street="Липовая",
                  house="45", requires_confirmation=True)
    entry = review_identity(SearchQuery(query="Махачкала Липовая 45"), hint)
    assert entry["city"] == "Альбурикент"
    assert entry["key"] in pasted_keys(SearchQuery(query="Альбурикент Липовая 45"))
    assert entry["key"] not in pasted_keys(SearchQuery(query="Махачкала Липовая 45"))


@pytest.mark.parametrize("term", ["Набережная", "ул. Набережная", "Набережная улица"])
def test_waterfront_as_street_name(term):
    row = Suggestion(city="Кизляр", street="Набережная улица", house="2А", latitude=43.8, longitude=46.7)
    query = SearchQuery(city="Кизляр", query=term + " 2А")
    wrong = row.model_copy(update={"street": "набережная Ленина"})
    assert select_rows(iter([wrong, row]), query) == [row]
