import json

from source.config.settings import settings
from source.errors.auth import AdminAuthAccessDeniedError, InactiveUserError
from source.errors.settings import AdminSettingsChangedError, EmptyAdminSettingsUpdateError
from source.schemas.pydantic.settings import mobile_home_settings, CustomerAuthSettings, customer_auth_settings, AdminSettingsResponse, AdminSettingsUpdateRequest, DayScheduleItem
from source.services.admin_auth import STAFF_ROLES
from source.services import tbank
from source.services.delivery_cache import DeliveryCacheService
from source.services.redis import RedisService
from source.utils.delivery import validate_free_delivery_threshold
from source.utils.schedule import calculate_schedule_status, format_schedule_summary, normalize_schedule


class AdminSettingsService:
    def _check_read_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted or user.is_blocked:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:settings:read" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    def _check_update_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted or user.is_blocked:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:settings:update" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    async def get_settings(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        commiter,
        permission_service,
        settings_repository,
        delivery_settings_repository,
        settings_cache_service,
        delivery_cache_service: DeliveryCacheService,
    ) -> AdminSettingsResponse:
        self._check_read_permission(user=user, permission_service=permission_service)

        cached_settings = await settings_cache_service.get_admin_settings(redis_service=redis_service)
        if cached_settings is not None:
            cached_settings.tbank_configured = tbank.ready()
            cached_settings.tbank_mode = settings.payments.tbank_mode
            cached_settings.tbank_capture_mode = settings.payments.tbank_capture_mode
            cached_settings.robokassa_test_forced = settings.payments.robokassa_is_test
            if cached_settings.schedule:
                cached_settings.is_open_now, cached_settings.current_status_text = calculate_schedule_status(
                    [day.model_dump() for day in cached_settings.schedule],
                    maintenance_mode=cached_settings.maintenance_mode,
                )
            return cached_settings

        store_settings, store_created = await settings_repository.get_or_create_default(session=session)
        delivery_settings, delivery_created = await delivery_settings_repository.get_or_create_default(session=session)
        if store_created or delivery_created:
            await commiter.commit()
        if delivery_created:
            await delivery_cache_service.invalidate_options(redis_service=redis_service)
            await delivery_cache_service.invalidate_calculate(redis_service=redis_service)

        response = self._build_response(
            store_settings=store_settings,
            delivery_settings=delivery_settings,
        )
        await settings_cache_service.set_admin_settings(
            redis_service=redis_service,
            response=response,
            ttl_seconds=settings.admin_settings.cache_ttl_seconds,
        )
        return response

    async def update_settings(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        data: AdminSettingsUpdateRequest,
        commiter,
        permission_service,
        settings_repository,
        delivery_settings_repository,
        settings_cache_service,
        delivery_cache_service: DeliveryCacheService,
        cart_cache_service,
        audit_log_service,
        admin_audit_log_repository,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> AdminSettingsResponse:
        self._check_update_permission(user=user, permission_service=permission_service)

        update_fields = data.model_dump(exclude_unset=True, exclude={"expected_updated_at"})
        if not update_fields:
            raise EmptyAdminSettingsUpdateError

        store_settings, _store_created = await settings_repository.get_or_create_default(session=session)
        delivery_settings, _delivery_created = await delivery_settings_repository.get_or_create_default(session=session)

        if data.expected_updated_at is not None:
            # The settings form combines two records. Read both again under lock before merging edits.
            await session.refresh(store_settings, with_for_update=True)
            await session.refresh(delivery_settings, with_for_update=True)
            if data.expected_updated_at != self._updated_at(store_settings, delivery_settings):
                await settings_cache_service.invalidate_admin_settings(redis_service=redis_service)
                raise AdminSettingsChangedError

        if "mobile_home" in update_fields:
            current_home = mobile_home_settings(store_settings).model_dump()
            update_fields["mobile_home"] = current_home | update_fields["mobile_home"]

        if "customer_auth" in update_fields:
            update_fields["registration_verification_methods"] = data.customer_auth.website.registration
        elif "registration_verification_methods" in update_fields and getattr(store_settings, "customer_auth", None):
            policy = customer_auth_settings(store_settings)
            policy.website.registration = data.registration_verification_methods
            policy = CustomerAuthSettings.model_validate(policy.model_dump())
            update_fields["customer_auth"] = policy.model_dump()
            update_fields["registration_verification_methods"] = policy.website.registration

        if "min_order_amount" in update_fields:
            validate_free_delivery_threshold(update_fields["min_order_amount"], delivery_settings.free_from_amount)

        store_fields = {
            "mobile_home", "promo_codes_enabled", "loyalty_program_enabled",
            "customer_auth", "legal_name", "inn", "ogrn", "phone_verification_method", "registration_verification_methods",
            "shop_name",
            "phone",
            "whatsapp_phone",
            "email",
            "address",
            "working_hours",
            "schedule",
            "online_payment_enabled",
            "pay_on_delivery_enabled",
            "maintenance_mode",
            "payment_provider",
            "robokassa_merchant_login",
            "robokassa_password_1",
            "robokassa_password_2",
            "robokassa_is_test",
            "yookassa_shop_id",
            "yookassa_secret_key",
        }
        delivery_fields = {
            "default_city",
            "currency",
            "delivery_enabled",
            "pickup_enabled",
            "min_order_amount",
        }

        if "schedule" in update_fields and update_fields["schedule"] is not None:
            raw_sched = [
                item.model_dump() if hasattr(item, "model_dump") else item
                for item in update_fields["schedule"]
            ]
            normalized = normalize_schedule(raw_sched)
            update_fields["schedule"] = normalized
            update_fields["working_hours"] = format_schedule_summary(normalized)

        store_update = {field: value for field, value in update_fields.items() if field in store_fields}
        delivery_update = {field: value for field, value in update_fields.items() if field in delivery_fields}

        before = {
            field: getattr(store_settings, field, None)
            for field in store_update
        } | {
            field: getattr(delivery_settings, field, None)
            for field in delivery_update
        }

        if store_update:
            store_settings = await settings_repository.update(
                session=session,
                store_settings=store_settings,
                data=store_update,
            )
        if delivery_update:
            delivery_settings = await delivery_settings_repository.update(
                session=session,
                delivery_settings=delivery_settings,
                data=delivery_update,
            )

        changes = {}
        for field in update_fields:
            source = store_settings if field in store_fields else delivery_settings
            current_value = getattr(source, field, None)
            prev_value = before.get(field)
            if prev_value != current_value:
                if field in {"robokassa_password_1", "robokassa_password_2", "yookassa_secret_key"}:
                    changes[field] = {"old": bool(prev_value), "new": bool(current_value)}
                    continue
                changes[field] = {
                    "old": json.dumps(prev_value, ensure_ascii=False) if isinstance(prev_value, (dict, list)) else (str(prev_value) if prev_value is not None else None),
                    "new": json.dumps(current_value, ensure_ascii=False) if isinstance(current_value, (dict, list)) else (str(current_value) if current_value is not None else None),
                }

        await audit_log_service.log_action(
            session=session,
            audit_log_repository=admin_audit_log_repository,
            user_id=user.id,
            login=getattr(user, "email", None) or getattr(user, "phone", None) or str(user.id),
            event="admin_settings_update",
            status="success",
            ip_address=ip_address,
            user_agent=user_agent,
            details={
                "actor_id": user.id,
                "changes": changes,
            },
        )
        await commiter.commit()

        await settings_cache_service.invalidate_admin_settings(redis_service=redis_service)
        await settings_cache_service.invalidate_public_settings(redis_service=redis_service)
        await delivery_cache_service.invalidate_options(redis_service=redis_service)
        await delivery_cache_service.invalidate_calculate(redis_service=redis_service)
        await delivery_cache_service.invalidate_time_slots(redis_service=redis_service)
        await redis_service.delete("admin:delivery:settings")
        await cart_cache_service.invalidate_all_summaries(redis_service=redis_service)

        return self._build_response(
            store_settings=store_settings,
            delivery_settings=delivery_settings,
        )

    @staticmethod
    def _updated_at(store_settings, delivery_settings):
        updated_at_values = [
            value
            for value in (
                getattr(store_settings, "updated_date", None),
                getattr(delivery_settings, "updated_date", None),
            )
            if value is not None
        ]
        return max(updated_at_values, default=None)

    def _build_response(self, *, store_settings, delivery_settings) -> AdminSettingsResponse:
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

        auth = customer_auth_settings(store_settings)
        return AdminSettingsResponse(
            mobile_home=mobile_home_settings(store_settings),
            promo_codes_enabled=getattr(store_settings, "promo_codes_enabled", True) is not False,
            loyalty_program_enabled=getattr(store_settings, "loyalty_program_enabled", True) is not False,
            legal_name=getattr(store_settings, "legal_name", None),
            inn=getattr(store_settings, "inn", None),
            ogrn=getattr(store_settings, "ogrn", None),
            phone_verification_method=getattr(store_settings, "phone_verification_method", None) or "sms",
            customer_auth=auth,
            registration_verification_methods=auth.website.registration,
            shop_name=store_settings.shop_name,
            phone=store_settings.phone,
            whatsapp_phone=getattr(store_settings, "whatsapp_phone", None),
            email=store_settings.email,
            address=store_settings.address,
            working_hours=working_hours,
            schedule=schedule_items,
            is_open_now=is_open_now,
            current_status_text=current_status_text,
            default_city=delivery_settings.default_city,
            currency=delivery_settings.currency,
            delivery_enabled=delivery_settings.delivery_enabled,
            pickup_enabled=delivery_settings.pickup_enabled,
            online_payment_enabled=store_settings.online_payment_enabled,
            pay_on_delivery_enabled=store_settings.pay_on_delivery_enabled,
            min_order_amount=delivery_settings.min_order_amount,
            maintenance_mode=store_settings.maintenance_mode,
            tbank_configured=tbank.ready(),
            tbank_mode=settings.payments.tbank_mode,
            tbank_capture_mode=settings.payments.tbank_capture_mode,
            payment_provider=getattr(store_settings, "payment_provider", "yookassa") or "yookassa",
            robokassa_merchant_login=getattr(store_settings, "robokassa_merchant_login", None),
            robokassa_password_1_configured=bool(getattr(store_settings, "robokassa_password_1", None)),
            robokassa_password_2_configured=bool(getattr(store_settings, "robokassa_password_2", None)),
            robokassa_is_test=bool(getattr(store_settings, "robokassa_is_test", False)),
            robokassa_test_forced=settings.payments.robokassa_is_test,
            yookassa_shop_id=getattr(store_settings, "yookassa_shop_id", None),
            yookassa_secret_key_configured=bool(getattr(store_settings, "yookassa_secret_key", None)),
            updated_at=self._updated_at(store_settings, delivery_settings),
        )
