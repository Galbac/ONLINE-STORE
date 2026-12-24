import json
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from source.config.settings import settings
from source.db.models.choises.enum import UserRole
from source.errors.auth import AdminAuthAccessDeniedError
from source.errors.settings import EmptyAdminSettingsUpdateError
from source.schemas.pydantic.settings import AdminSettingsResponse, AdminSettingsUpdateRequest, DayScheduleUpdateItem
from source.services.admin_auth import AuditLogService, PermissionService
from source.services.admin_settings import AdminSettingsService
from source.services.delivery_cache import DeliveryCacheService
from source.services.settings_cache import SettingsCacheService


class FakeRedisService:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.deleted: list[str] = []

    async def get(self, key: str):
        return self.values.get(key)

    async def set(self, key: str, value: str, *, ttl_seconds: int | None = None) -> None:
        self.values[key] = value
        if ttl_seconds is not None:
            self.ttls[key] = ttl_seconds

    async def delete(self, key: str) -> None:
        self.deleted.append(key)
        self.values.pop(key, None)

    async def delete_by_pattern(self, pattern: str) -> None:
        self.deleted.append(pattern)


class FakeCommiter:
    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


class FakeSettingsRepository:
    def __init__(self, store_settings=None) -> None:
        self.store_settings = store_settings
        self.created_default = False
        self.get_or_create_calls = 0
        self.updated = []

    async def get_or_create_default(self, *, session):
        self.get_or_create_calls += 1
        if self.store_settings is not None:
            return self.store_settings, False
        self.created_default = True
        self.store_settings = build_store_settings()
        return self.store_settings, True

    async def update(self, *, session, store_settings, data: dict):
        self.updated.append(data)
        for field, value in data.items():
            setattr(store_settings, field, value)
        store_settings.updated_date = datetime(2026, 5, 12, 11, 0, 0)
        return store_settings


class FakeDeliverySettingsRepository:
    def __init__(self, delivery_settings=None) -> None:
        self.delivery_settings = delivery_settings
        self.created_default = False
        self.get_or_create_calls = 0
        self.updated = []

    async def get_or_create_default(self, *, session):
        self.get_or_create_calls += 1
        if self.delivery_settings is not None:
            return self.delivery_settings, False
        self.created_default = True
        self.delivery_settings = build_delivery_settings()
        return self.delivery_settings, True

    async def update(self, *, session, delivery_settings, data: dict):
        self.updated.append(data)
        for field, value in data.items():
            setattr(delivery_settings, field, value)
        delivery_settings.updated_date = datetime(2026, 5, 12, 11, 0, 0)
        return delivery_settings


class FakeCartCacheService:
    async def invalidate_all_summaries(self, *, redis_service) -> None:
        await redis_service.delete_by_pattern("cart:summary:*")


class FakeAuditLogRepository:
    def __init__(self) -> None:
        self.logs = []

    async def create(self, *, session, **data):
        self.logs.append(data)
        return SimpleNamespace(**data)


def build_user(*, role=UserRole.ADMIN):
    return SimpleNamespace(
        id=1,
        role=role,
        is_active=True,
        is_deleted=False,
        is_blocked=False,
    )


def build_store_settings():
    return SimpleNamespace(
        shop_name="Супермаркет",
        phone="+79990000000",
        email="info@example.com",
        address="Москва, ул. Тверская, 10",
        working_hours="Пн-Вс 09:00-22:00",
        online_payment_enabled=True,
        pay_on_delivery_enabled=True,
        maintenance_mode=False,
        smtp_password="secret",
        telegram_bot_token="secret",
        payment_secret_key="secret",
        updated_date=datetime(2026, 5, 12, 10, 0, 0),
    )


def build_delivery_settings():
    return SimpleNamespace(
        default_city="Москва",
        currency="RUB",
        delivery_enabled=True,
        pickup_enabled=True,
        min_order_amount=Decimal("1000.00"),
        updated_date=datetime(2026, 5, 12, 9, 0, 0),
    )


async def get_settings(
    *,
    redis_service=None,
    role=UserRole.ADMIN,
    settings_repository=None,
    delivery_settings_repository=None,
    commiter=None,
):
    redis_service = redis_service or FakeRedisService()
    commiter = commiter or FakeCommiter()
    settings_repository = settings_repository or FakeSettingsRepository(build_store_settings())
    delivery_settings_repository = delivery_settings_repository or FakeDeliverySettingsRepository(build_delivery_settings())
    response = await AdminSettingsService().get_settings(
        session=None,
        redis_service=redis_service,
        user=build_user(role=role),
        commiter=commiter,
        permission_service=PermissionService(),
        settings_repository=settings_repository,
        delivery_settings_repository=delivery_settings_repository,
        settings_cache_service=SettingsCacheService(),
        delivery_cache_service=DeliveryCacheService(),
    )
    return SimpleNamespace(
        response=response,
        redis_service=redis_service,
        settings_repository=settings_repository,
        delivery_settings_repository=delivery_settings_repository,
        commiter=commiter,
    )


async def update_settings(
    *,
    data: AdminSettingsUpdateRequest | None = None,
    redis_service=None,
    role=UserRole.ADMIN,
    settings_repository=None,
    delivery_settings_repository=None,
    commiter=None,
    audit_log_repository=None,
):
    redis_service = redis_service or FakeRedisService()
    commiter = commiter or FakeCommiter()
    settings_repository = settings_repository or FakeSettingsRepository(build_store_settings())
    delivery_settings_repository = delivery_settings_repository or FakeDeliverySettingsRepository(build_delivery_settings())
    audit_log_repository = audit_log_repository or FakeAuditLogRepository()
    response = await AdminSettingsService().update_settings(
        session=None,
        redis_service=redis_service,
        user=build_user(role=role),
        data=data or AdminSettingsUpdateRequest(shop_name=" Новый магазин "),
        commiter=commiter,
        permission_service=PermissionService(),
        settings_repository=settings_repository,
        delivery_settings_repository=delivery_settings_repository,
        settings_cache_service=SettingsCacheService(),
        delivery_cache_service=DeliveryCacheService(),
        cart_cache_service=FakeCartCacheService(),
        audit_log_service=AuditLogService(),
        admin_audit_log_repository=audit_log_repository,
        ip_address="127.0.0.1",
        user_agent="pytest",
    )
    return SimpleNamespace(
        response=response,
        redis_service=redis_service,
        settings_repository=settings_repository,
        delivery_settings_repository=delivery_settings_repository,
        commiter=commiter,
        audit_log_repository=audit_log_repository,
    )


@pytest.mark.asyncio
async def test_admin_settings_from_postgres_success() -> None:
    result = await get_settings()

    assert result.response.shop_name == "Супермаркет"
    assert result.response.phone == "+79990000000"
    assert result.response.email == "info@example.com"
    assert result.response.address == "Москва, ул. Тверская, 10"
    assert result.response.working_hours == "Пн-Вс 09:00-22:00"
    assert result.response.default_city == "Москва"
    assert result.response.currency == "RUB"
    assert result.response.delivery_enabled is True
    assert result.response.pickup_enabled is True
    assert result.response.online_payment_enabled is True
    assert result.response.pay_on_delivery_enabled is True
    assert result.response.min_order_amount == Decimal("1000.00")
    assert result.response.maintenance_mode is False
    assert result.response.updated_at == datetime(2026, 5, 12, 10, 0, 0)
    assert result.redis_service.ttls["admin:settings"] == settings.admin_settings.cache_ttl_seconds


@pytest.mark.asyncio
async def test_admin_settings_from_redis_cache() -> None:
    redis_service = FakeRedisService()
    cached_response = AdminSettingsResponse(
        shop_name="Из кеша",
        phone="+79990000001",
        email="cache@example.com",
        address="Москва",
        working_hours="24/7",
        default_city="Казань",
        currency="RUB",
        delivery_enabled=False,
        pickup_enabled=True,
        online_payment_enabled=False,
        pay_on_delivery_enabled=True,
        min_order_amount=Decimal("500.00"),
        maintenance_mode=True,
        updated_at=datetime(2026, 5, 12, 10, 0, 0),
    )
    redis_service.values["admin:settings"] = cached_response.model_dump_json()
    settings_repository = FakeSettingsRepository(build_store_settings())

    result = await get_settings(redis_service=redis_service, settings_repository=settings_repository)

    assert result.response == cached_response
    assert settings_repository.get_or_create_calls == 0


@pytest.mark.asyncio
async def test_admin_settings_default_values_when_missing() -> None:
    commiter = FakeCommiter()
    result = await get_settings(
        settings_repository=FakeSettingsRepository(None),
        delivery_settings_repository=FakeDeliverySettingsRepository(None),
        commiter=commiter,
    )

    assert result.response.shop_name == "Супермаркет"
    assert result.response.default_city == "Москва"
    assert result.settings_repository.created_default is True
    assert result.delivery_settings_repository.created_default is True
    assert commiter.committed is True


@pytest.mark.asyncio
async def test_admin_settings_without_permission_error() -> None:
    with pytest.raises(AdminAuthAccessDeniedError):
        await get_settings(role=UserRole.MANAGER)


@pytest.mark.asyncio
async def test_admin_settings_does_not_return_secrets() -> None:
    result = await get_settings()

    dumped = result.response.model_dump()

    assert "smtp_password" not in dumped
    assert "telegram_bot_token" not in dumped
    assert "payment_secret_key" not in dumped


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["robokassa_password_1", "robokassa_password_2", "yookassa_secret_key"])
async def test_payment_secrets_are_write_only_and_clear_only_when_requested(field):
    store = build_store_settings()
    setattr(store, field, "previous-fixture-value")
    repository = FakeSettingsRepository(store)
    configured = field + "_configured"

    result = await update_settings(
        settings_repository=repository,
        data=AdminSettingsUpdateRequest(**{field: "replacement-fixture-value"}),
    )
    assert getattr(store, field) == "replacement-fixture-value"
    assert field not in result.response.model_dump()
    assert getattr(result.response, configured) is True
    changes = result.audit_log_repository.logs[0]["details"]["changes"]
    assert changes[field] == {"old": True, "new": True}

    await update_settings(settings_repository=repository, data=AdminSettingsUpdateRequest(shop_name="Другой магазин"))
    assert getattr(store, field) == "replacement-fixture-value"
    loaded = await get_settings(settings_repository=repository)
    assert field not in loaded.response.model_dump()
    assert getattr(loaded.response, configured) is True
    assert "replacement-fixture-value" not in loaded.redis_service.values["admin:settings"]

    cleared = await update_settings(settings_repository=repository, data=AdminSettingsUpdateRequest(**{field: None}))
    assert getattr(store, field) is None
    assert getattr(cleared.response, configured) is False
    assert cleared.audit_log_repository.logs[0]["details"]["changes"][field] == {"old": True, "new": False}


@pytest.mark.asyncio
async def test_payment_mode_reports_server_override_separately_from_saved_choice(monkeypatch):
    monkeypatch.setattr(settings.payments, "robokassa_is_test", True)
    store = build_store_settings()
    store.robokassa_is_test = False
    store.payment_provider = "robokassa"
    repository = FakeSettingsRepository(store)
    result = await get_settings(settings_repository=repository)
    assert result.response.robokassa_test_forced is True
    assert result.response.robokassa_is_test is False
    monkeypatch.setattr(settings.payments, "robokassa_is_test", False)
    cached = await get_settings(redis_service=result.redis_service, settings_repository=repository)
    assert cached.response.robokassa_test_forced is False
    assert repository.get_or_create_calls == 1
    monkeypatch.setattr(settings.payments, "robokassa_is_test", True)
    changed = await update_settings(settings_repository=repository)
    assert changed.response.robokassa_test_forced is True
    assert store.robokassa_is_test is False


@pytest.mark.asyncio
async def test_cached_settings_refresh_status_at_closing_time(monkeypatch):
    from source.utils.schedule import calculate_schedule_status

    now = datetime(2026, 12, 16, 21, 59, tzinfo=settings.tz)
    monkeypatch.setattr(
        "source.services.admin_settings.calculate_schedule_status",
        lambda schedule, **kwargs: calculate_schedule_status(schedule, now=now, **kwargs),
    )
    result = await get_settings()
    assert result.response.is_open_now is True
    now = now.replace(hour=22, minute=0)
    cached = await get_settings(redis_service=result.redis_service)
    assert cached.response.is_open_now is False
    assert cached.response.current_status_text == "Закрыто до завтра"
    assert cached.settings_repository.get_or_create_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["{", b"\xff", '{"shop_name": null}'])
async def test_corrupt_admin_settings_cache_is_rebuilt(broken):
    cache = FakeRedisService()
    cache.values["admin:settings"] = broken
    result = await get_settings(redis_service=cache)
    assert result.response.shop_name == build_store_settings().shop_name
    assert AdminSettingsResponse.model_validate_json(cache.values["admin:settings"]) == result.response


@pytest.mark.asyncio
async def test_old_admin_settings_cache_is_rebuilt_from_persisted_settings():
    first = await get_settings()
    cached = first.response.model_dump(mode="json")
    cached.pop("yookassa_secret_key_configured", None)
    cached["yookassa_secret_key"] = "obsolete-fixture-value"
    first.redis_service.values["admin:settings"] = json.dumps(cached)
    result = await get_settings(redis_service=first.redis_service)
    assert result.response.yookassa_secret_key_configured is False
    assert "obsolete-fixture-value" not in result.redis_service.values["admin:settings"]


@pytest.mark.asyncio
async def test_admin_settings_update_shop_name_success() -> None:
    result = await update_settings(data=AdminSettingsUpdateRequest(shop_name=" Новый магазин "))

    assert result.response.shop_name == "Новый магазин"
    assert result.settings_repository.updated[0] == {"shop_name": "Новый магазин"}
    assert result.commiter.committed is True


@pytest.mark.asyncio
async def test_admin_settings_update_phone_success() -> None:
    result = await update_settings(data=AdminSettingsUpdateRequest(phone=" +79990000002 "))

    assert result.response.phone == "+79990000002"
    assert result.settings_repository.updated[0] == {"phone": "+79990000002"}


@pytest.mark.asyncio
@pytest.mark.parametrize("phone", ["+7 (989) 878-78-08", "79898787808"])
async def test_whatsapp_number_is_saved_separately_from_support_phone(phone):
    result = await update_settings(data=AdminSettingsUpdateRequest(whatsapp_phone=phone))

    assert result.response.whatsapp_phone == "+79898787808"
    assert result.settings_repository.updated[0] == {"whatsapp_phone": "+79898787808"}


@pytest.mark.asyncio
async def test_whatsapp_number_can_be_removed():
    result = await update_settings(data=AdminSettingsUpdateRequest(whatsapp_phone=" "))

    assert result.response.whatsapp_phone is None
    assert result.settings_repository.updated[0] == {"whatsapp_phone": None}


@pytest.mark.parametrize("phone", ["abc", "+7", "https://wa.me/79898787808", "0000000000"])
def test_whatsapp_rejects_invalid_contact(phone):
    with pytest.raises(ValidationError):
        AdminSettingsUpdateRequest(whatsapp_phone=phone)


@pytest.mark.asyncio
async def test_admin_settings_update_email_success() -> None:
    result = await update_settings(data=AdminSettingsUpdateRequest(email=" INFO@EXAMPLE.COM "))

    assert result.response.email == "info@example.com"
    assert result.settings_repository.updated[0] == {"email": "info@example.com"}


@pytest.mark.asyncio
async def test_admin_settings_update_empty_body_error() -> None:
    with pytest.raises(EmptyAdminSettingsUpdateError):
        await update_settings(data=AdminSettingsUpdateRequest())


@pytest.mark.parametrize("field,value", [
    ("currency", None),
    ("currency", "   "),
    ("shop_name", "    "),
    ("min_order_amount", "5.005"),
    ("min_order_amount", "10000000000.00"),
    ("payment_provider", None),
    ("robokassa_is_test", None),
])
def test_admin_settings_rejects_invalid_database_values(field, value):
    with pytest.raises(ValidationError):
        AdminSettingsUpdateRequest(**{field: value})


@pytest.mark.asyncio
async def test_general_settings_preserve_delivery_threshold_on_invalid_minimum():
    delivery = build_delivery_settings()
    delivery.free_from_amount = Decimal("3000.00")
    repository = FakeDeliverySettingsRepository(delivery)
    store = FakeSettingsRepository(build_store_settings())
    with pytest.raises(ValueError, match="бесплатной доставки"):
        await update_settings(
            data=AdminSettingsUpdateRequest(shop_name="Изменение", min_order_amount=Decimal("3000.01")),
            delivery_settings_repository=repository,
            settings_repository=store,
        )
    assert not store.updated
    assert delivery.min_order_amount == Decimal("1000.00")
    result = await update_settings(
        data=AdminSettingsUpdateRequest(min_order_amount=Decimal("3000.00")),
        delivery_settings_repository=repository,
    )
    assert result.response.min_order_amount == Decimal("3000.00")


def test_admin_settings_update_invalid_email_error() -> None:
    with pytest.raises(ValidationError):
        AdminSettingsUpdateRequest(email="bad-email")


def test_admin_settings_update_invalid_phone_error() -> None:
    with pytest.raises(ValidationError, match="Неверный формат телефона"):
        AdminSettingsUpdateRequest(phone="phone")


def test_admin_settings_update_negative_min_order_amount_error() -> None:
    with pytest.raises(ValidationError, match="min_order_amount"):
        AdminSettingsUpdateRequest(min_order_amount=Decimal("-1.00"))


@pytest.mark.asyncio
async def test_admin_settings_update_without_permission_error() -> None:
    with pytest.raises(AdminAuthAccessDeniedError):
        await update_settings(role=UserRole.MANAGER)


@pytest.mark.asyncio
async def test_admin_settings_update_invalidates_cache() -> None:
    result = await update_settings()

    assert "admin:settings" in result.redis_service.deleted
    assert "public:settings" in result.redis_service.deleted
    assert "delivery:options" in result.redis_service.deleted
    assert "admin:delivery:settings" in result.redis_service.deleted
    assert "delivery:calculate:*" in result.redis_service.deleted
    assert "delivery:time_slots:*" in result.redis_service.deleted
    assert "cart:summary:*" in result.redis_service.deleted


@pytest.mark.asyncio
async def test_admin_settings_update_audit_log_created() -> None:
    result = await update_settings(data=AdminSettingsUpdateRequest(shop_name="Новый магазин"))

    assert result.audit_log_repository.logs[0]["event"] == "admin_settings_update"
    assert result.audit_log_repository.logs[0]["user_id"] == 1
    assert result.audit_log_repository.logs[0]["ip_address"] == "127.0.0.1"
    assert result.audit_log_repository.logs[0]["user_agent"] == "pytest"
    assert result.audit_log_repository.logs[0]["details"]["actor_id"] == 1
    assert result.audit_log_repository.logs[0]["details"]["changes"]["shop_name"] == {
        "old": "Супермаркет",
        "new": "Новый магазин",
    }


@pytest.mark.asyncio
async def test_admin_settings_update_schedule_success() -> None:
    schedule_update = [
        DayScheduleUpdateItem(day=1, is_day_off=False, open_time="09:00", close_time="21:00"),
        DayScheduleUpdateItem(day=2, is_day_off=False, open_time="09:00", close_time="21:00"),
        DayScheduleUpdateItem(day=3, is_day_off=False, open_time="09:00", close_time="21:00"),
        DayScheduleUpdateItem(day=4, is_day_off=False, open_time="09:00", close_time="21:00"),
        DayScheduleUpdateItem(day=5, is_day_off=False, open_time="09:00", close_time="21:00"),
        DayScheduleUpdateItem(day=6, is_day_off=False, open_time="10:00", close_time="20:00"),
        DayScheduleUpdateItem(day=7, is_day_off=True),
    ]
    result = await update_settings(data=AdminSettingsUpdateRequest(schedule=schedule_update))

    assert result.response.schedule is not None
    assert len(result.response.schedule) == 7
    assert result.response.schedule[0].day == 1
    assert result.response.schedule[0].open_time == "09:00"
    assert result.response.schedule[0].close_time == "21:00"
    assert result.response.schedule[6].day == 7
    assert result.response.schedule[6].is_day_off is True
    assert "Вс выходной" in result.response.working_hours
    assert "schedule" in result.audit_log_repository.logs[0]["details"]["changes"]


@pytest.mark.asyncio
async def test_admin_settings_get_schedule_default() -> None:
    result = await get_settings()

    assert result.response.schedule is not None
    assert len(result.response.schedule) == 7
    assert result.response.schedule[0].day == 1
    assert result.response.schedule[0].open_time == "08:00"
    assert isinstance(result.response.is_open_now, bool)
    assert result.response.current_status_text is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("methods", [["email"], ["call"], ["sms", "call"], ["email", "sms", "call"]])
async def test_registration_methods_persist_independently_of_profile_verification(methods):
    result = await update_settings(data=AdminSettingsUpdateRequest(registration_verification_methods=methods))
    assert result.response.registration_verification_methods == methods
    assert result.settings_repository.store_settings.registration_verification_methods == methods
    assert result.response.phone_verification_method == "sms"


@pytest.mark.parametrize("methods", [[], ["sms", "sms"], ["other"], None])
def test_registration_requires_at_least_one_distinct_valid_method(methods):
    with pytest.raises(ValueError):
        AdminSettingsUpdateRequest(registration_verification_methods=methods)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["call", "sms"])
async def test_phone_method_is_independent_of_registration(method):
    result = await update_settings(data=AdminSettingsUpdateRequest(phone_verification_method=method))
    assert result.response.phone_verification_method == method
    assert result.settings_repository.store_settings.phone_verification_method == method
    assert result.response.registration_verification_methods == ["email"]


@pytest.mark.asyncio
async def test_loyalty_switch_does_not_change_promo_codes():
    repo = FakeSettingsRepository(build_store_settings())
    paused = await update_settings(settings_repository=repo, data=AdminSettingsUpdateRequest(
        loyalty_program_enabled=False,
    ))
    assert repo.updated[-1] == {"loyalty_program_enabled": False}
    assert not paused.response.loyalty_program_enabled and paused.response.promo_codes_enabled
    saved = await update_settings(settings_repository=repo, data=AdminSettingsUpdateRequest(promo_codes_enabled=False))
    assert not saved.response.loyalty_program_enabled
    enabled = await update_settings(settings_repository=repo, data=AdminSettingsUpdateRequest(loyalty_program_enabled=True))
    assert enabled.response.loyalty_program_enabled and not enabled.response.promo_codes_enabled
    for bad in (None, "false", 1):
        with pytest.raises(ValidationError):
            AdminSettingsUpdateRequest(loyalty_program_enabled=bad)


@pytest.mark.asyncio
async def test_mobile_home_partial_update_preserves_order_and_hidden_sections():
    repo = FakeSettingsRepository(build_store_settings())
    home = {"sections": ["catalog", "collections"], "collection_ids": [11, 9], "show_banner": False}
    home.update(store_map_enabled=True, nearby_stores_enabled=False)
    first = await update_settings(settings_repository=repo, data=AdminSettingsUpdateRequest(
        mobile_home=home, promo_codes_enabled=False,
    ))
    assert not first.response.promo_codes_enabled
    assert first.response.mobile_home.collection_ids == [11, 9]
    second = await update_settings(settings_repository=repo, data=AdminSettingsUpdateRequest(
        mobile_home={"collections_title": " Вкусная неделя ", "story_seconds": 6},
    ))
    saved = second.response.mobile_home.model_dump()
    assert {key: saved[key] for key in home} == home
    assert saved["story_seconds"] == 6 and saved["collections_title"] == "Вкусная неделя"
    assert not second.response.promo_codes_enabled
    assert repo.updated[-1] == {"mobile_home": saved}


@pytest.mark.asyncio
async def test_cart_shelves_have_independent_defaults_and_partial_updates():
    repo = FakeSettingsRepository(build_store_settings())
    first = await update_settings(settings_repository=repo, data=AdminSettingsUpdateRequest(
        mobile_home={"cart_shelf": "off", "empty_cart_shelf_title": "  К завтраку  ",
                     "account_tiles": ["coupons", "favorites"], "support_topics": ["  Чек  ", "Покупка"]},
    ))
    assert first.response.mobile_home.empty_cart_shelf == "discounts"
    second = await update_settings(settings_repository=repo, data=AdminSettingsUpdateRequest(
        mobile_home={"empty_cart_shelf": "popular", "cart_shelf_title": "Готовые блюда"},
    ))
    saved = second.response.mobile_home
    assert saved.cart_shelf == "off" and saved.empty_cart_shelf == "popular"
    assert saved.account_tiles == ["coupons", "favorites"]
    assert saved.support_topics == ["Чек", "Покупка"]
    assert saved.empty_cart_shelf_title == "К завтраку" and saved.cart_shelf_title == "Готовые блюда"
    assert repo.updated[-1]["mobile_home"] == saved.model_dump()


@pytest.mark.parametrize("invalid", [
    {"sections": []}, {"sections": ["popular", "popular"]}, {"sections": ["unknown"]},
    {"cart_shelf": "all"}, {"empty_cart_shelf": False},
    {"support_topics": []}, {"support_topics": ["Чек", " чек "]}, {"support_topics": [" "]},
    {"support_topics": ["А" * 61]}, {"support_topics": [str(i + 10) for i in range(13)]},
    {"account_tiles": ["other"]}, {"account_tiles": ["orders", "orders"]}, {"account_tiles": []},
    {"account_tiles": ["orders", "favorites", "coupons", "loyalty"]},
    {"empty_cart_shelf_title": " "}, {"cart_shelf_title": "я" * 41},
    {"story_seconds": 2}, {"story_seconds": 61}, {"story_seconds": "4"},
    {"collection_ids": [3, 3]}, {"collection_ids": [False]}, {"collection_ids": [0]},
    {"collection_ids": list(range(1, 26))}, {"discounts_title": " "}, {"popular_title": "a" * 41},
    {"show_banner": None}, {"shelf_limit": 0}, {"shelf_limit": 25}, {"extra_field": True},
    {"store_map_enabled": "false"}, {"nearby_stores_enabled": 0},
])
def test_mobile_home_rejects_invalid_layout(invalid):
    with pytest.raises(ValidationError):
        AdminSettingsUpdateRequest(mobile_home=invalid)


@pytest.mark.asyncio
async def test_mobile_store_urls_update_and_clear_independently():
    repo = FakeSettingsRepository(build_store_settings())
    ios = "https://apps.apple.com/ru/app/победа/id123456789?l=ru"
    android = "https://play.google.com/store/apps/details?hl=ru&id=ru.pobeda.pobeda"

    async def patch(**fields):
        result = await update_settings(settings_repository=repo, data=AdminSettingsUpdateRequest(mobile_home=fields))
        return result.response.mobile_home

    first = await patch(app_store_url=f" {ios} ", show_banner=False)
    assert first.app_store_url == ios and first.google_play_url is None
    second = await patch(google_play_url=android)
    assert second.app_store_url == ios and second.google_play_url == android
    cleared = await patch(app_store_url=" ")
    assert cleared.app_store_url is None and cleared.google_play_url == android
    assert not cleared.show_banner
    assert (await patch(google_play_url=None)).google_play_url is None


@pytest.mark.parametrize(("key", "url"), [
    ("app_store_url", "http://apps.apple.com/app/id123"),
    ("app_store_url", "https://apps.apple.com.example.org/app/id123"),
    ("app_store_url", "https://apps.apple.com@other.test/app/id123"),
    ("app_store_url", "https://apps.apple.com/ru/app/name"),
    ("app_store_url", "https://apps.apple.com/ru/app/id123\nX-Header: text"),
    ("google_play_url", "https://apps.apple.com/app/id123"),
    ("google_play_url", "https://play.google.com/store/apps/details"),
    ("google_play_url", "https://play.google.com/store/apps/details?id=a.b&id=c.d"),
    ("google_play_url", "https://play.google.com/redirect?id=a.b"),
    ("google_play_url", "javascript:alert(1)"),
])
def test_mobile_store_links_require_official_listing(key, url):
    with pytest.raises(ValidationError):
        AdminSettingsUpdateRequest(mobile_home={key: url})
