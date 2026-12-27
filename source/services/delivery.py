from datetime import datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import AsyncSession

from source.config.settings import settings
from source.db.models.address import Address
from source.db.models.delivery_settings import DeliverySettings
from source.db.models.delivery_zone import DeliveryZone
from source.errors.delivery import (
    DeliveryAddressAccessDeniedError,
    DeliveryAddressNotFoundError,
    DeliveryDateInPastError,
    DeliveryDisabledError,
    DeliveryMinOrderAmountError,
    PickupDisabledError,
    PickupPointInactiveError,
    PickupPointNotFoundError,
)
from source.repositories.address import AddressRepository
from source.repositories.delivery_settings import DeliverySettingsRepository
from source.repositories.delivery_time_slot import DeliveryTimeSlotRepository
from source.repositories.delivery_zone import DeliveryZoneRepository
from source.repositories.order import OrderRepository
from source.repositories.pickup_point import PickupPointRepository
from source.schemas.pydantic.delivery import (
    DeliveryCalculateRequest,
    DeliveryCalculateResponse,
    DeliveryOptionItemResponse,
    DeliveryOptionsResponse,
    DeliveryTimeSlotResponse,
    DeliveryTimeSlotsQueryParams,
    DeliveryTimeSlotsResponse,
    DeliveryZoneShortResponse,
    PickupPointDetailResponse,
    PickupPointListQueryParams,
    PickupPointListResponse,
    PickupPointResponse,
)
from source.services.delivery_cache import DeliveryCacheService
from source.services.redis import RedisService
from source.utils.delivery import normalize_address, normalize_amount, validate_future_date
from source.utils.query_hash import build_query_hash


class DeliveryService:
    def calculate_delivery_price(
        self,
        *,
        delivery_type: str,
        order_amount: Decimal | None = None,
        delivery_settings: DeliverySettings | None = None,
    ) -> Decimal:
        if delivery_type != "delivery":
            return Decimal("0")
        free_from = getattr(delivery_settings, "free_from_amount", None) or Decimal("3000.00")
        if order_amount is not None and free_from is not None and order_amount >= free_from:
            return Decimal("0")
        if delivery_settings and getattr(delivery_settings, "base_price", None) is not None:
            return delivery_settings.base_price
        return Decimal("250.00")

    async def calculate(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        delivery_cache_service: DeliveryCacheService,
        delivery_settings_repository: DeliverySettingsRepository,
        delivery_zone_service: "DeliveryZoneService",
        delivery_zone_repository: DeliveryZoneRepository,
        address_repository: AddressRepository,
        user_id: int | None,
        data: DeliveryCalculateRequest,
        pickup_point_repository=None,
    ) -> DeliveryCalculateResponse:
        if data.delivery_type == "pickup":
            delivery_settings = await delivery_settings_repository.get_settings(session=session) or self._default_settings()
            if not delivery_settings.pickup_enabled:
                raise DeliveryDisabledError
            point = await (pickup_point_repository or PickupPointRepository()).get_by_id(
                session=session, pickup_point_id=data.pickup_point_id,
            )
            if point is None or point.is_deleted:
                raise PickupPointNotFoundError
            if not point.is_active:
                raise PickupPointInactiveError
            if Decimal("0") < data.order_amount < delivery_settings.min_order_amount:
                raise DeliveryMinOrderAmountError(min_amount=delivery_settings.min_order_amount, current_amount=data.order_amount)
            return DeliveryCalculateResponse(available=True, delivery_price=Decimal("0"),
                                             min_order_amount=delivery_settings.min_order_amount,
                                             message="Самовывоз из выбранного магазина")

        calculation_version = await delivery_cache_service.get_version(redis_service=redis_service)
        address = await self._resolve_address(
            session=session,
            address_repository=address_repository,
            user_id=user_id,
            data=data,
        )
        delivery_settings = await delivery_settings_repository.get_settings(session=session)
        if delivery_settings is None:
            delivery_settings = self._default_settings()
        if not delivery_settings.delivery_enabled:
            raise DeliveryDisabledError
        if Decimal("0") < data.order_amount < delivery_settings.min_order_amount:
            raise DeliveryMinOrderAmountError(min_amount=delivery_settings.min_order_amount, current_amount=data.order_amount)
        query_hash = build_query_hash(
            {
                **address,
                "order_amount": normalize_amount(data.order_amount),
            },
        )
        cached_response = await delivery_cache_service.get_calculation(
            redis_service=redis_service,
            query_hash=query_hash,
            version=calculation_version,
        )
        if cached_response is not None:
            return cached_response

        zone = await delivery_zone_service.find_zone_by_address(
            session=session,
            city=address["city"],
            street=address["street"],
            house=address["house"],
            delivery_zone_repository=delivery_zone_repository,
        )
        if zone is None:
            response = DeliveryCalculateResponse(
                available=False,
                delivery_price=None,
                message="К сожалению, по данному адресу доставка не осуществляется. Доступен только самовывоз",
            )
        else:
            response = self._build_calculate_response(
                delivery_settings=delivery_settings,
                zone=zone,
                order_amount=data.order_amount,
            )

        await delivery_cache_service.set_calculation(
            redis_service=redis_service,
            query_hash=query_hash,
            response=response,
            ttl_seconds=settings.delivery_calculate.cache_ttl_seconds,
            version=calculation_version,
        )
        return response

    async def get_options(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        delivery_cache_service: DeliveryCacheService,
        delivery_settings_repository: DeliverySettingsRepository,
        pickup_point_repository: PickupPointRepository,
        delivery_time_slot_repository: DeliveryTimeSlotRepository,
    ) -> DeliveryOptionsResponse:
        options_version = await delivery_cache_service.get_version(redis_service=redis_service)
        cached_options = await delivery_cache_service.get_options(redis_service=redis_service, version=options_version)
        if cached_options is not None:
            return cached_options

        delivery_settings = await delivery_settings_repository.get_settings(session=session)
        if delivery_settings is None:
            delivery_settings = self._default_settings()
        has_pickup_points = await pickup_point_repository.has_active_points(session=session)
        timed_methods = (
            await delivery_time_slot_repository.get_configured_types(session=session)
            if delivery_settings.has_time_slots else set()
        )

        response = self._build_options_response(
            delivery_settings=delivery_settings,
            has_pickup_points=has_pickup_points,
            timed_methods=timed_methods,
        )
        await delivery_cache_service.set_options(
            redis_service=redis_service,
            response=response,
            ttl_seconds=settings.delivery_options.cache_ttl_seconds,
            version=options_version,
        )
        return response

    async def get_pickup_points(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        delivery_cache_service: DeliveryCacheService,
        pickup_point_repository: PickupPointRepository,
        query: PickupPointListQueryParams,
    ) -> PickupPointListResponse:
        query_hash = build_query_hash(query.model_dump())
        cached_pickup_points = await delivery_cache_service.get_pickup_points(
            redis_service=redis_service,
            query_hash=query_hash,
        )
        if cached_pickup_points is not None:
            return cached_pickup_points

        pickup_points = await pickup_point_repository.get_list(session=session, query=query)
        total = await pickup_point_repository.count(session=session, query=query)
        response = PickupPointListResponse(
            items=[
                self._build_pickup_point_response(pickup_point=pickup_point)
                for pickup_point in pickup_points
            ],
            total=total,
            limit=query.limit,
            offset=query.offset,
        )
        await delivery_cache_service.set_pickup_points(
            redis_service=redis_service,
            query_hash=query_hash,
            response=response,
            ttl_seconds=settings.delivery_pickup_points.list_cache_ttl_seconds,
        )
        return response

    async def get_pickup_point_by_id(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        delivery_cache_service: DeliveryCacheService,
        pickup_point_repository: PickupPointRepository,
        point_id: int,
    ) -> PickupPointDetailResponse:
        cached_pickup_point = await delivery_cache_service.get_pickup_point(
            redis_service=redis_service,
            point_id=point_id,
        )
        if cached_pickup_point is not None:
            return cached_pickup_point

        pickup_point = await pickup_point_repository.get_by_id(session=session, pickup_point_id=point_id)
        if pickup_point is None:
            raise PickupPointNotFoundError
        if not pickup_point.is_active:
            raise PickupPointInactiveError

        response = self._build_pickup_point_detail_response(pickup_point=pickup_point)
        await delivery_cache_service.set_pickup_point(
            redis_service=redis_service,
            point_id=point_id,
            response=response,
            ttl_seconds=settings.delivery_pickup_points.detail_cache_ttl_seconds,
        )
        return response

    def _build_options_response(
        self,
        *,
        delivery_settings: DeliverySettings | SimpleNamespace,
        has_pickup_points: bool,
        timed_methods: set[str],
    ) -> DeliveryOptionsResponse:
        return DeliveryOptionsResponse(
            delivery=DeliveryOptionItemResponse(
                enabled=delivery_settings.delivery_enabled,
                title=delivery_settings.delivery_title,
                description=delivery_settings.delivery_description,
                min_order_amount=delivery_settings.min_order_amount,
                base_price=delivery_settings.base_price,
                free_from_amount=delivery_settings.free_from_amount,
                has_time_slots="delivery" in timed_methods,
            ),
            pickup=DeliveryOptionItemResponse(
                enabled=delivery_settings.pickup_enabled,
                title=delivery_settings.pickup_title,
                description=delivery_settings.pickup_description,
                min_order_amount=delivery_settings.min_order_amount,
                price=delivery_settings.pickup_price,
                has_pickup_points=has_pickup_points,
                has_time_slots="pickup" in timed_methods,
            ),
        )

    def _build_calculate_response(
        self,
        *,
        delivery_settings: DeliverySettings | SimpleNamespace,
        zone: DeliveryZone,
        order_amount: Decimal,
    ) -> DeliveryCalculateResponse:
        min_order_amount = max(
            delivery_settings.min_order_amount,
            getattr(zone, "min_order_amount", None) or Decimal("0"),
        )
        if Decimal("0") < order_amount < min_order_amount:
            raise DeliveryMinOrderAmountError(min_amount=min_order_amount, current_amount=order_amount)
        zone_free_from_amount = getattr(zone, "free_delivery_from", None)
        free_from_amount = zone_free_from_amount if zone_free_from_amount is not None else delivery_settings.free_from_amount
        amount_left_for_free_delivery = None
        delivery_price = zone.price if zone.price is not None else delivery_settings.base_price
        if free_from_amount is not None:
            amount_left_for_free_delivery = max(free_from_amount - order_amount, Decimal("0"))
            if order_amount >= free_from_amount:
                delivery_price = Decimal("0")

        return DeliveryCalculateResponse(
            available=True,
            delivery_price=delivery_price,
            free_delivery_from=free_from_amount,
            amount_left_for_free_delivery=amount_left_for_free_delivery,
            min_order_amount=min_order_amount,
            zone=DeliveryZoneShortResponse(
                id=zone.id,
                name=zone.name,
            ),
            message="Доставка доступна",
        )

    def _build_pickup_point_response(self, *, pickup_point) -> PickupPointResponse:
        return PickupPointResponse(
            id=pickup_point.id,
            name=pickup_point.name,
            city=pickup_point.city,
            address=pickup_point.address,
            working_hours=pickup_point.working_hours,
            schedule=getattr(pickup_point, "schedule", None),
            phone=pickup_point.phone,
            is_active=pickup_point.is_active,
            is_warehouse=pickup_point.is_warehouse,
            latitude=pickup_point.latitude,
            longitude=pickup_point.longitude,
        )

    def _build_pickup_point_detail_response(self, *, pickup_point) -> PickupPointDetailResponse:
        return PickupPointDetailResponse(
            **self._build_pickup_point_response(pickup_point=pickup_point).model_dump(),
            description=pickup_point.description,
        )

    async def _resolve_address(
        self,
        *,
        session: AsyncSession,
        address_repository: AddressRepository,
        user_id: int | None,
        data: DeliveryCalculateRequest,
    ) -> dict[str, str | None]:
        if data.address_id is None:
            return normalize_address(
                city=data.city or "",
                street=data.street or "",
                house=data.house or "",
                apartment=data.apartment,
            )

        if user_id is None:
            raise DeliveryAddressAccessDeniedError

        address = await address_repository.get_by_id(session=session, address_id=data.address_id)
        if address is None or address.is_deleted:
            raise DeliveryAddressNotFoundError
        if address.user_id != user_id:
            raise DeliveryAddressAccessDeniedError

        return self._normalize_model_address(address=address)

    def _normalize_model_address(self, *, address: Address) -> dict[str, str | None]:
        return normalize_address(
            city=address.city,
            street=address.street,
            house=address.house,
            apartment=address.apartment,
        )

    def _default_settings(self) -> SimpleNamespace:
        return SimpleNamespace(
            delivery_enabled=True,
            delivery_title="Доставка",
            delivery_description="Доставка по городу",
            min_order_amount=Decimal("1000.00"),
            base_price=Decimal("199.00"),
            free_from_amount=Decimal("3000.00"),
            has_time_slots=True,
            pickup_enabled=True,
            pickup_title="Самовывоз",
            pickup_description="Можно забрать заказ из магазина",
            pickup_price=Decimal("0"),
        )


class DeliveryZoneService:
    async def find_zone_by_address(
        self,
        *,
        session: AsyncSession,
        city: str,
        street: str,
        house: str,
        delivery_zone_repository: DeliveryZoneRepository,
    ) -> DeliveryZone | None:
        return await delivery_zone_repository.find_by_city(session=session, city=city)


class DeliveryTimeSlotService:
    async def get_available_slots(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        delivery_cache_service: DeliveryCacheService,
        delivery_settings_repository: DeliverySettingsRepository,
        delivery_time_slot_repository: DeliveryTimeSlotRepository,
        pickup_point_repository: PickupPointRepository,
        order_repository: OrderRepository,
        query: DeliveryTimeSlotsQueryParams,
    ) -> DeliveryTimeSlotsResponse:
        try:
            validate_future_date(query.date)
        except ValueError as error:
            raise DeliveryDateInPastError from error

        delivery_settings = await delivery_settings_repository.get_settings(session=session)
        if delivery_settings is None:
            delivery_settings = DeliveryService()._default_settings()
        if query.delivery_type == "delivery" and not delivery_settings.delivery_enabled:
            raise DeliveryDisabledError
        if query.delivery_type == "pickup" and not delivery_settings.pickup_enabled:
            raise PickupDisabledError
        if query.delivery_type == "pickup" and query.pickup_point_id is not None:
            pickup_point = await pickup_point_repository.get_active_by_id(
                session=session,
                pickup_point_id=query.pickup_point_id,
            )
            if pickup_point is None:
                raise PickupPointNotFoundError

        if not delivery_settings.has_time_slots:
            return DeliveryTimeSlotsResponse(
                date=query.date,
                delivery_type=query.delivery_type,
                items=[],
            )

        lead = getattr(delivery_settings, "slot_lead_minutes", 45)
        query_hash = build_query_hash({**query.model_dump(), "slot_lead_minutes": lead})
        cached_time_slots = await delivery_cache_service.get_time_slots(
            redis_service=redis_service,
            query_hash=query_hash,
        )
        if cached_time_slots is not None:
            # За время жизни кеша может наступить крайний срок приёма заказа.
            cached_time_slots.items = [
                slot for slot in cached_time_slots.items
                if self._slot_time_available(
                    date_=query.date, start_time=time.fromisoformat(slot.start_time),
                    end_time=time.fromisoformat(slot.end_time), lead_minutes=lead,
                )
            ]
            return cached_time_slots

        slots = await delivery_time_slot_repository.get_by_day(
            session=session,
            date_=query.date,
            delivery_type=query.delivery_type,
            pickup_point_id=query.pickup_point_id,
        )
        counts = await order_repository.counts_by_time_slot(
            session=session, delivery_date=query.date, slot_ids=[slot.id for slot in slots],
            delivery_type=query.delivery_type, pickup_point_id=query.pickup_point_id,
        )
        response = DeliveryTimeSlotsResponse(
            date=query.date,
            delivery_type=query.delivery_type,
            items=[
                slot_response
                for slot in slots
                if (slot_response := self._build_slot_response(
                    orders_count=counts.get(slot.id, 0),
                    slot=slot,
                    query=query,
                    lead_minutes=lead,
                )) is not None
            ],
        )
        await delivery_cache_service.set_time_slots(
            redis_service=redis_service,
            query_hash=query_hash,
            response=response,
            ttl_seconds=settings.delivery_time_slots.cache_ttl_seconds,
        )
        return response

    async def check_slot_capacity(
        self,
        *,
        session: AsyncSession,
        order_repository: OrderRepository,
        delivery_date,
        delivery_type: str,
        delivery_time_slot_id: int,
        orders_limit: int,
        pickup_point_id: int | None = None,
    ) -> bool:
        orders_count = await order_repository.count_orders_by_time_slot(
            session=session,
            delivery_date=delivery_date,
            delivery_time_slot_id=delivery_time_slot_id,
            delivery_type=delivery_type,
            pickup_point_id=pickup_point_id,
        )
        return orders_count < orders_limit

    def _build_slot_response(
        self,
        *,
        orders_count: int,
        slot,
        query: DeliveryTimeSlotsQueryParams,
        lead_minutes: int,
    ) -> DeliveryTimeSlotResponse | None:
        if not self.is_slot_available_on_date(slot=slot, date_=query.date, lead_minutes=lead_minutes):
            return None
        available = orders_count < slot.orders_limit
        return DeliveryTimeSlotResponse(
            id=slot.id,
            booking_closes_at=self._booking_deadline(query.date, slot.start_time, lead_minutes),
            start_time=slot.start_time.strftime("%H:%M"),
            end_time=slot.end_time.strftime("%H:%M"),
            label=slot.label or f"{slot.start_time.strftime('%H:%M')}–{slot.end_time.strftime('%H:%M')}",
            available=available,
            orders_limit=slot.orders_limit,
            orders_count=orders_count,
            reason=None if available else "Интервал заполнен",
        )

    def is_slot_available_on_date(self, *, slot, date_, lead_minutes: int = 45) -> bool:
        return (
            slot.is_active
            and str(date_.weekday()) in slot.weekdays.split(",")
            and self._slot_time_available(
                date_=date_, end_time=slot.end_time, start_time=slot.start_time,
                lead_minutes=lead_minutes,
            )
        )

    @staticmethod
    def _booking_deadline(date_, start_time: time, lead_minutes: int) -> datetime:
        return datetime.combine(date_, start_time, tzinfo=settings.tz) - timedelta(minutes=lead_minutes)

    def _slot_time_available(self, *, date_, end_time, start_time=None, lead_minutes: int = 45) -> bool:
        now = datetime.now(settings.tz)
        check_time = start_time if start_time is not None else end_time
        ends_at = datetime.combine(date_, end_time, tzinfo=settings.tz)
        return self._booking_deadline(date_, check_time, lead_minutes) > now and ends_at > now
