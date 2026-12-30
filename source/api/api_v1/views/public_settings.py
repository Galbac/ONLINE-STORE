from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, status
from sqlalchemy.ext.asyncio import AsyncSession

from source.config.settings import settings
from source.services import tbank
from source.repositories.promo_code import PromoCodeRepository
from source.repositories.settings import SettingsRepository
from source.repositories.delivery_settings import DeliverySettingsRepository
from source.schemas.pydantic.public_settings import PublicStoreSettingsResponse
from source.schemas.pydantic.settings import mobile_home_settings, customer_auth_settings, DayScheduleItem
from source.utils.schedule import calculate_schedule_status, format_schedule_summary, normalize_schedule

router = APIRouter(tags=["settings"])


@router.get("/settings", response_model=PublicStoreSettingsResponse, status_code=status.HTTP_200_OK)
@inject
async def get_public_store_settings(
    session: FromDishka[AsyncSession] = None,
    settings_repository: FromDishka[SettingsRepository] = None,
    delivery_settings_repository: FromDishka[DeliverySettingsRepository] = None,
) -> PublicStoreSettingsResponse:
    store_settings, _ = await settings_repository.get_or_create_default(session=session)
    delivery_settings = None
    if delivery_settings_repository is not None:
        delivery_settings, _ = await delivery_settings_repository.get_or_create_default(session=session)
    raw_schedule = getattr(store_settings, "schedule", None)
    normalized_sched = normalize_schedule(raw_schedule)
    maintenance = getattr(store_settings, "maintenance_mode", False)
    is_open_now, current_status_text = calculate_schedule_status(
        normalized_sched,
        maintenance_mode=maintenance,
    )
    schedule_items = [
        DayScheduleItem(
            day=item["day"],
            day_name=item["day_name"],
            is_day_off=item["is_day_off"],
            open_time=item.get("open_time"),
            close_time=item.get("close_time"),
        )
        for item in normalized_sched
    ]
    working_hours = format_schedule_summary(normalized_sched) if raw_schedule else (getattr(store_settings, "working_hours", None) or format_schedule_summary(normalized_sched))

    if not (raw_schedule or store_settings.working_hours):
        working_hours, schedule_items, is_open_now = None, [], False
        if not maintenance:
            current_status_text = None

    auth = customer_auth_settings(store_settings)
    home = mobile_home_settings(store_settings)
    if not (settings.delivery_pickup_points.brouter_url and home.store_map_enabled and home.nearby_stores_enabled):
        home.store_routes_enabled = False
    online = store_settings.online_payment_enabled is None or bool(store_settings.online_payment_enabled)
    if (getattr(store_settings, "payment_provider", None) or settings.payments.provider) == "tbank":
        store_id = (getattr(session, "info", None) or {}).get("store_id")
        online = online and (tbank.available_for_store(store_id) if store_id else tbank.ready())
    return PublicStoreSettingsResponse(
        phone_verification_method=getattr(store_settings, "phone_verification_method", None) or "sms",
        mobile_home=home,
        customer_auth=auth,
        registration_verification_methods=auth.website.registration,
        shop_name=store_settings.shop_name,
        legal_name=store_settings.legal_name,
        inn=store_settings.inn,
        ogrn=store_settings.ogrn,
        phone=store_settings.phone,
        whatsapp_phone=getattr(store_settings, "whatsapp_phone", None),
        email=store_settings.email,
        address=store_settings.address,
        working_hours=working_hours,
        schedule=schedule_items,
        is_open_now=is_open_now,
        current_status_text=current_status_text,
        default_city=delivery_settings.default_city if delivery_settings else None,
        min_order_amount=(
            delivery_settings.min_order_amount
            if delivery_settings and (delivery_settings.delivery_enabled or delivery_settings.pickup_enabled)
            else None
        ),
        online_payment_enabled=online,
        pay_on_delivery_enabled=bool(store_settings.pay_on_delivery_enabled) if store_settings.pay_on_delivery_enabled is not None else True,
        maintenance_mode=bool(store_settings.maintenance_mode) if store_settings.maintenance_mode is not None else False,
        promo_codes_enabled=store_settings.promo_codes_enabled is not False and await PromoCodeRepository().has_current(session=session),
        app_coupons_enabled=store_settings.promo_codes_enabled is not False,
        referral_program_enabled=bool(store_settings.referral_program_enabled) if store_settings.referral_program_enabled is not None else True,
        loyalty_program_enabled=bool(store_settings.loyalty_program_enabled) if store_settings.loyalty_program_enabled is not None else True,
    )
