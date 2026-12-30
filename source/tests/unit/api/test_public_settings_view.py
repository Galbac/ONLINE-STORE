from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.api.api_v1.views.public_settings import get_public_store_settings
from source.db.models.store_settings import StoreSettings
from source.schemas.pydantic.public_settings import PublicStoreSettingsResponse


def unwrap(fn):
    return getattr(fn, "__dishka_orig_func__", fn)


@pytest.mark.asyncio
async def test_get_public_store_settings_success() -> None:
    session = AsyncMock()
    settings_repo = AsyncMock()

    store_settings = StoreSettings(
        shop_name="Супермаркет Победа",
        legal_name="ИП Победа",
        inn="054701234567",
        ogrn="326050000123456",
        phone="+7 (928) 519-14-85",
        whatsapp_phone="+79898787808",
        email="info@pobeda.local",
        address="ул. Победы, 87А",
        working_hours="Круглосуточно",
        online_payment_enabled=True,
        pay_on_delivery_enabled=True,
        maintenance_mode=False,
        promo_codes_enabled=True,
        referral_program_enabled=True,
        loyalty_program_enabled=True,
        privacy_policy_url="/privacy",
        user_agreement_url="/offer",
        personal_data_consent_url="/personal-data-consent",
    )
    settings_repo.get_or_create_default.return_value = (store_settings, False)

    response = await unwrap(get_public_store_settings)(
        session=session,
        settings_repository=settings_repo,
    )

    assert isinstance(response, PublicStoreSettingsResponse)
    assert response.app_coupons_enabled is True
    assert response.shop_name == "Супермаркет Победа"
    assert response.legal_name == "ИП Победа"
    assert response.privacy_policy_url == "/privacy"
    assert response.user_agreement_url == "/offer"
    assert response.personal_data_consent_url == "/personal-data-consent"
    assert response.online_payment_enabled is True
    assert response.maintenance_mode is False
    assert response.default_city is None
    assert response.min_order_amount is None
    assert response.whatsapp_phone == "+79898787808"


@pytest.mark.asyncio
@pytest.mark.parametrize("pickup, delivery", [(True, False), (False, True), (True, True), (False, False)])
async def test_get_public_store_settings_with_delivery_settings(pickup, delivery) -> None:
    session = AsyncMock()
    settings_repo = AsyncMock()
    delivery_settings_repo = AsyncMock()

    store_settings = StoreSettings(
        shop_name="Супермаркет Победа",
    )
    settings_repo.get_or_create_default.return_value = (store_settings, False)
    delivery_settings_repo.get_or_create_default.return_value = (
        SimpleNamespace(
            default_city="Махачкала", min_order_amount=Decimal("1000.95"),
            pickup_enabled=pickup, delivery_enabled=delivery,
        ),
        False,
    )

    response = await unwrap(get_public_store_settings)(
        session=session,
        settings_repository=settings_repo,
        delivery_settings_repository=delivery_settings_repo,
    )

    assert response.default_city == "Махачкала"
    assert response.min_order_amount == (Decimal("1000.95") if pickup or delivery else None)


@pytest.mark.asyncio
async def test_get_public_store_settings_ignores_custom_legal_urls() -> None:
    session = AsyncMock()
    settings_repo = AsyncMock()

    store_settings = StoreSettings(
        shop_name="Победа",
        online_payment_enabled=True,
        pay_on_delivery_enabled=True,
        maintenance_mode=False,
        promo_codes_enabled=True,
        referral_program_enabled=True,
        loyalty_program_enabled=True,
        privacy_policy_url="https://legal.example.com/privacy",
        user_agreement_url="https://legal.example.com/terms",
        personal_data_consent_url="https://legal.example.com/consent",
    )
    settings_repo.get_or_create_default.return_value = (store_settings, False)

    response = await unwrap(get_public_store_settings)(
        session=session,
        settings_repository=settings_repo,
    )

    assert response.privacy_policy_url == "/privacy"
    assert response.user_agreement_url == "/offer"
    assert response.personal_data_consent_url == "/personal-data-consent"


@pytest.mark.asyncio
async def test_public_schedule_is_available_without_pickup_points() -> None:
    session = AsyncMock()
    session.scalar.return_value = False
    settings_repo = AsyncMock()

    custom_schedule = [
        {"day": 1, "day_name": "Понедельник", "is_day_off": False, "open_time": "08:00", "close_time": "22:00"},
        {"day": 2, "day_name": "Вторник", "is_day_off": False, "open_time": "08:00", "close_time": "22:00"},
        {"day": 3, "day_name": "Среда", "is_day_off": False, "open_time": "08:00", "close_time": "22:00"},
        {"day": 4, "day_name": "Четверг", "is_day_off": False, "open_time": "08:00", "close_time": "22:00"},
        {"day": 5, "day_name": "Пятница", "is_day_off": False, "open_time": "08:00", "close_time": "22:00"},
        {"day": 6, "day_name": "Суббота", "is_day_off": False, "open_time": "09:00", "close_time": "20:00"},
        {"day": 7, "day_name": "Воскресенье", "is_day_off": True, "open_time": None, "close_time": None},
    ]

    store_settings = StoreSettings(
        shop_name="Победа",
        schedule=custom_schedule,
        maintenance_mode=False,
    )
    settings_repo.get_or_create_default.return_value = (store_settings, False)

    response = await unwrap(get_public_store_settings)(
        session=session,
        settings_repository=settings_repo,
    )

    assert response.working_hours == "Пн–Пт 08:00–22:00, Сб 09:00–20:00, Вс выходной"
    assert response.schedule is not None
    assert len(response.schedule) == 7
    assert response.schedule[0].day == 1
    assert response.schedule[6].day == 7
    assert response.schedule[6].is_day_off is True
    assert isinstance(response.is_open_now, bool)
    assert response.current_status_text is not None


@pytest.mark.asyncio
async def test_unconfigured_hours_and_missing_promotions_are_hidden():
    session, repo = AsyncMock(), AsyncMock()
    session.scalar.return_value = False
    repo.get_or_create_default.return_value = (StoreSettings(
        shop_name="Магазин", promo_codes_enabled=True,
    ), False)
    response = await unwrap(get_public_store_settings)(session=session, settings_repository=repo)
    assert response.working_hours is None
    assert response.schedule == []
    assert response.current_status_text is None
    assert not response.is_open_now
    assert not response.promo_codes_enabled


@pytest.mark.asyncio
async def test_public_settings_return_saved_mobile_layout():
    store = StoreSettings(shop_name="Победа", promo_codes_enabled=False, mobile_home={
        "app_store_url": "https://apps.apple.com/app/id123",
        "google_play_url": "https://play.google.com/store/apps/details?id=ru.pobeda.pobeda",
        "show_banner": False, "sections": ["catalog", "account"], "story_seconds": 20,
    })
    repo = AsyncMock()
    repo.get_or_create_default.return_value = (store, False)
    result = await unwrap(get_public_store_settings)(session=AsyncMock(), settings_repository=repo)
    assert result.mobile_home.sections == ["catalog", "account"]
    assert result.mobile_home.story_seconds == 20
    assert result.mobile_home.app_store_url == store.mobile_home["app_store_url"]
    assert result.mobile_home.google_play_url == store.mobile_home["google_play_url"]
    assert not result.mobile_home.show_banner


@pytest.mark.asyncio
async def test_phone_access_is_reflected_in_both_registration_settings():
    settings_repo = AsyncMock()
    base = dict(registration=["email"], recovery=["email"], required_fields=["name"])
    store = StoreSettings(
        shop_name="Победа",
        registration_verification_methods=["email"],
        customer_auth={
            "website": {**base, "login": ["email", "call"]},
            "app": {**base, "login": ["sms", "email"]},
        },
    )
    settings_repo.get_or_create_default.return_value = (store, False)
    response = await unwrap(get_public_store_settings)(session=AsyncMock(), settings_repository=settings_repo)
    assert response.customer_auth.website.registration == ["email", "call"]
    assert response.registration_verification_methods == ["email", "call"]
    assert response.customer_auth.app.registration == ["email", "sms"]
    assert response.customer_auth.app.recovery == ["email"]


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", [None, "store_map_enabled", "nearby_stores_enabled", "store_routes_enabled", "server"])
async def test_routes_require_map_nearby_and_brouter(monkeypatch, disabled):
    from source.config.settings import settings

    monkeypatch.setattr(settings.delivery_pickup_points, "brouter_url", "" if disabled == "server" else "http://localhost")
    flags = {name: name != disabled for name in ("store_map_enabled", "nearby_stores_enabled", "store_routes_enabled")}
    repo = AsyncMock()
    repo.get_or_create_default.return_value = StoreSettings(shop_name="Победа", mobile_home=flags), False
    response = await unwrap(get_public_store_settings)(session=AsyncMock(), settings_repository=repo)
    assert response.mobile_home.store_routes_enabled is (disabled is None)
