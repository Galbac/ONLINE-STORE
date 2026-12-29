from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from source.config.settings import settings
from source.services.store_catalog import StoreCatalogService
from source.errors.auth import (
    AddressAccessDeniedError,
    AddressActiveOrderExistsError,
    AddressNotFoundError,
    CurrentUserNotFoundError,
    EmptyUserProfileUpdateError,
    InactiveUserError,
    OrderAccessDeniedError,
    OrderItemsNotFoundError,
    OrderNotFoundError,
    RepeatOrderUnavailableError,
    UserAddressesLimitExceededError,
)
from source.repositories.address import AddressRepository
from source.repositories.cart import CartRepository
from source.repositories.cart_item import CartItemRepository
from source.repositories.order import OrderRepository
from source.repositories.order_item import OrderItemRepository
from source.repositories.product import ProductRepository
from source.repositories.user import UserRepository
from source.schemas.pydantic.profile import (
    AddressCreateRequest,
    AddressListQueryParams,
    AddressListResponse,
    AddressResponse,
    AddressUpdateRequest,
    ProfileStatsResponse,
    ProfileOrderListQueryParams,
    ProfileOrderListResponse,
    ProfileSummaryResponse,
    ProfileUserResponse,
    RepeatOrderRequest,
    RepeatOrderResponse,
    RepeatOrderWarningResponse,
)
from source.services.cart import CartService
from source.services.cart_cache import CartCacheService
from source.services.profile_cache import ProfileCacheService
from source.services.redis import RedisService
from source.utils.cart import validate_product_quantity
from source.utils.query_hash import build_query_hash


class ProfileService:
    async def repeat_order(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        profile_cache_service: ProfileCacheService,
        cart_cache_service: CartCacheService,
        cart_service: CartService,
        user_repository: UserRepository,
        order_repository: OrderRepository,
        order_item_repository: OrderItemRepository,
        product_repository: ProductRepository,
        cart_repository: CartRepository,
        cart_item_repository: CartItemRepository,
        user_id: int,
        order_id: int,
        data: RepeatOrderRequest,
    ) -> RepeatOrderResponse:
        user = await user_repository.get_by_id(session=session, user_id=user_id)
        if user is None:
            raise CurrentUserNotFoundError
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        order = await order_repository.get_by_id(session=session, order_id=order_id)
        if order is None:
            raise OrderNotFoundError
        if order.user_id != user.id:
            raise OrderAccessDeniedError

        order_items = await order_item_repository.get_by_order_id(session=session, order_id=order.id)
        if not order_items:
            raise OrderItemsNotFoundError

        cart = await cart_service.get_or_create_cart(
            session=session,
            cart_repository=cart_repository,
            user_id=user.id,
        )
        if data.replace_cart:
            await cart_service.clear_cart(
                session=session,
                cart_item_repository=cart_item_repository,
                cart=cart,
            )
            await cart_repository.clear_promo_code(session=session, cart=cart)

        current_cart_items = await cart_item_repository.get_by_cart_id(session=session, cart_id=cart.id)
        current_cart_quantities = {
            cart_item.product_id: cart_item.quantity
            for cart_item in current_cart_items
        }
        products = await product_repository.get_by_ids(
            session=session, product_ids=[item.product_id for item in order_items],
        )
        products = await StoreCatalogService().scope_products(
            session=session, products=products, store_id=cart.store_id,
        )
        products_by_id = {product.id: product for product in products}
        warnings: list[RepeatOrderWarningResponse] = []
        additions: dict[int, Decimal] = {}
        for order_item in order_items:
            product = products_by_id.get(order_item.product_id)
            product_name = order_item.product_name
            if product is None:
                warnings.append(
                    RepeatOrderWarningResponse(
                        product_id=order_item.product_id,
                        product_name=product_name,
                        reason="Товар больше не найден",
                    ),
                )
                continue

            product_name = product.name
            if not product.is_active or product.is_deleted or not product.is_available:
                warnings.append(
                    RepeatOrderWarningResponse(
                        product_id=product.id,
                        product_name=product_name,
                        reason="Товар сейчас недоступен",
                    ),
                )
                continue

            current_quantity = current_cart_quantities.get(product.id, Decimal("0"))
            target_quantity = validate_product_quantity(
                quantity=current_quantity + order_item.quantity,
                available_quantity=product.stock_quantity,
                quantity_step=product.quantity_step,
                min_quantity=product.min_quantity,
            )
            quantity_to_add = max(Decimal("0"), target_quantity - current_quantity)
            if quantity_to_add <= 0:
                warnings.append(
                    RepeatOrderWarningResponse(
                        product_id=product.id,
                        product_name=product_name,
                        reason="Товара нет в наличии",
                        requested_quantity=order_item.quantity,
                        added_quantity=Decimal("0"),
                    ),
                )
                continue
            if quantity_to_add < order_item.quantity:
                allow_partial = settings.orders.repeat_add_available_partial_quantity
                warnings.append(
                    RepeatOrderWarningResponse(
                        product_id=product.id,
                        product_name=product_name,
                        reason="Недостаточно остатка, добавлено доступное количество" if allow_partial else "Недостаточно остатка",
                        requested_quantity=order_item.quantity,
                        added_quantity=quantity_to_add if allow_partial else Decimal("0"),
                    ),
                )
                if not allow_partial:
                    continue

            additions[product.id] = additions.get(product.id, Decimal("0")) + quantity_to_add
            current_cart_quantities[product.id] = current_quantity + quantity_to_add

        if not additions:
            raise RepeatOrderUnavailableError

        await cart_item_repository.add_many(
            session=session, cart_id=cart.id, current_items=current_cart_items,
            additions=[(products_by_id[key], quantity) for key, quantity in additions.items()],
        )
        cart_response = await cart_service.recalculate_cart(
            session=session,
            cart_item_repository=cart_item_repository,
            cart=cart,
        )
        await cart_cache_service.invalidate_cart(redis_service=redis_service, user_id=user.id)
        await profile_cache_service.delete_summary(redis_service=redis_service, user_id=user.id)
        return RepeatOrderResponse(
            message="Заказ добавлен в корзину",
            cart=cart_response,
            warnings=warnings,
        )

    async def get_user_orders(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        profile_cache_service: ProfileCacheService,
        user_repository: UserRepository,
        order_repository: OrderRepository,
        user_id: int,
        query: ProfileOrderListQueryParams,
    ) -> ProfileOrderListResponse:
        query_hash = build_query_hash(query.model_dump())
        cached_orders = await profile_cache_service.get_orders(
            redis_service=redis_service,
            user_id=user_id,
            query_hash=query_hash,
        )
        if cached_orders is not None:
            return cached_orders

        user = await user_repository.get_by_id(session=session, user_id=user_id)
        if user is None:
            raise CurrentUserNotFoundError
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        items = await order_repository.get_by_user_id(
            session=session,
            user_id=user.id,
            query=query,
        )
        total = await order_repository.count_by_user_id(
            session=session,
            user_id=user.id,
            query=query,
        )
        response = ProfileOrderListResponse(
            items=items,
            status_counts=await order_repository.get_status_counts_by_user_id(session=session, user_id=user.id),
            total=total,
            limit=query.limit,
            offset=query.offset,
        )
        await profile_cache_service.set_orders(
            redis_service=redis_service,
            user_id=user.id,
            query_hash=query_hash,
            response=response,
            ttl_seconds=settings.profile_orders.cache_ttl_seconds,
        )
        return response

    async def get_profile_summary(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        profile_cache_service: ProfileCacheService,
        user_repository: UserRepository,
        address_repository: AddressRepository,
        order_repository: OrderRepository,
        user_id: int,
    ) -> ProfileSummaryResponse:
        cached_summary = await profile_cache_service.get_summary(
            redis_service=redis_service,
            user_id=user_id,
        )
        if cached_summary is not None:
            return cached_summary

        address_version = await redis_service.get(profile_cache_service.address_version_key(user_id))
        user = await user_repository.get_by_id(session=session, user_id=user_id)
        if user is None:
            raise CurrentUserNotFoundError
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        default_address = await address_repository.get_default_by_user_id(
            session=session,
            user_id=user.id,
        )
        addresses_count = await address_repository.count_by_user_id(
            session=session,
            user_id=user.id,
        )
        order_stats = await order_repository.get_user_stats(
            session=session,
            user_id=user.id,
        )
        active_order = await order_repository.get_active_by_user_id(
            session=session,
            user_id=user.id,
        )
        recent_orders = await order_repository.get_recent_by_user_id(
            session=session,
            user_id=user.id,
            limit=5,
        )

        response = ProfileSummaryResponse(
            user=ProfileUserResponse(
                id=user.id,
                name=user.name,
                phone=user.phone,
                email=user.email,
                role=user.role,
                is_active=user.is_active,
                is_verified=bool(user.is_phone_verified),
            ),
            stats=ProfileStatsResponse(
                orders_count=order_stats.all_orders_count,
                addresses_count=addresses_count,
                paid_orders_count=order_stats.paid_orders_count,
                total_spent=order_stats.total_spent,
                average_order_value=order_stats.average_order_value,
            ),
            default_address=default_address,
            active_order=active_order,
            recent_orders=recent_orders,
        )
        await profile_cache_service.set_summary(
            address_version=address_version,
            redis_service=redis_service,
            user_id=user.id,
            response=response,
            ttl_seconds=settings.profile_summary.cache_ttl_seconds,
        )
        return response

    async def delete_address(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        profile_cache_service: ProfileCacheService,
        user_repository: UserRepository,
        address_repository: AddressRepository,
        order_repository: OrderRepository,
        user_id: int,
        address_id: int,
    ) -> None:
        user = await user_repository.get_by_id(session=session, user_id=user_id)
        if user is None:
            raise CurrentUserNotFoundError
        await session.refresh(user, with_for_update=True)
        if not user.is_active or user.is_deleted or user.is_blocked:
            raise InactiveUserError

        address = await address_repository.get_by_id(
            session=session,
            address_id=address_id,
        )
        if address is None:
            raise AddressNotFoundError
        if address.user_id != user.id:
            raise AddressAccessDeniedError
        if address.is_deleted:
            raise AddressNotFoundError

        if await order_repository.has_active_orders_by_address_id(
            session=session,
            address_id=address.id,
        ):
            raise AddressActiveOrderExistsError

        was_default = address.is_default
        await address_repository.soft_delete(session=session, address=address)
        if was_default:
            next_default_address = await address_repository.get_first_active_by_user_id(
                session=session,
                user_id=user.id,
                exclude_address_id=address.id,
            )
            if next_default_address is not None:
                await address_repository.set_default(
                    session=session,
                    address=next_default_address,
                )

        await profile_cache_service.invalidate_addresses(
            redis_service=redis_service,
            user_id=user.id,
        )
        await profile_cache_service.delete_summary(
            redis_service=redis_service,
            user_id=user.id,
        )

    async def update_address(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        profile_cache_service: ProfileCacheService,
        user_repository: UserRepository,
        address_repository: AddressRepository,
        user_id: int,
        address_id: int,
        data: AddressUpdateRequest,
    ) -> AddressResponse:
        update_data = data.model_dump(exclude_unset=True)
        if not update_data:
            raise EmptyUserProfileUpdateError

        user = await user_repository.get_by_id(session=session, user_id=user_id)
        if user is None:
            raise CurrentUserNotFoundError
        await session.refresh(user, with_for_update=True)
        if not user.is_active or user.is_deleted or user.is_blocked:
            raise InactiveUserError

        address = await address_repository.get_by_id(
            session=session,
            address_id=address_id,
        )
        if address is None:
            raise AddressNotFoundError
        if address.user_id != user.id:
            raise AddressAccessDeniedError
        if address.is_deleted:
            raise AddressNotFoundError

        requested_default = update_data.get("is_default")
        if requested_default is True:
            await address_repository.unset_default_by_user_id(
                session=session,
                user_id=user.id,
            )
        elif requested_default is False and address.is_default:
            addresses_count = await address_repository.count_by_user_id(
                session=session,
                user_id=user.id,
                include_deleted=False,
            )
            if addresses_count <= 1:
                data = data.model_copy(update={"is_default": True})

        response = await address_repository.update(
            session=session,
            address=address,
            data=data,
        )
        await profile_cache_service.invalidate_addresses(
            redis_service=redis_service,
            user_id=user.id,
        )
        await profile_cache_service.delete_summary(
            redis_service=redis_service,
            user_id=user.id,
        )
        return response

    async def create_address(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        profile_cache_service: ProfileCacheService,
        user_repository: UserRepository,
        address_repository: AddressRepository,
        user_id: int,
        data: AddressCreateRequest,
    ) -> AddressResponse:
        user = await user_repository.get_by_id(session=session, user_id=user_id)
        if user is None:
            raise CurrentUserNotFoundError
        await session.refresh(user, with_for_update=True)
        if not user.is_active or user.is_deleted or user.is_blocked:
            raise InactiveUserError

        addresses_count = await address_repository.count_by_user_id(
            session=session,
            user_id=user.id,
            include_deleted=False,
        )
        if addresses_count >= settings.profile_addresses.user_addresses_limit:
            raise UserAddressesLimitExceededError

        is_default = data.is_default or addresses_count == 0
        if is_default:
            await address_repository.unset_default_by_user_id(
                session=session,
                user_id=user.id,
            )

        response = await address_repository.create(
            session=session,
            user_id=user.id,
            data=data,
            is_default=is_default,
        )
        await profile_cache_service.invalidate_addresses(
            redis_service=redis_service,
            user_id=user.id,
        )
        await profile_cache_service.delete_summary(
            redis_service=redis_service,
            user_id=user.id,
        )
        return response

    async def get_user_addresses(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        profile_cache_service: ProfileCacheService,
        user_repository: UserRepository,
        address_repository: AddressRepository,
        user_id: int,
        query: AddressListQueryParams,
    ) -> AddressListResponse:
        cached_addresses = await profile_cache_service.get_addresses(
            redis_service=redis_service,
            user_id=user_id,
            include_deleted=query.include_deleted,
            limit=query.limit,
            offset=query.offset,
        )
        if cached_addresses is not None:
            return cached_addresses

        address_version = await redis_service.get(profile_cache_service.address_version_key(user_id))
        user = await user_repository.get_by_id(session=session, user_id=user_id)
        if user is None:
            raise CurrentUserNotFoundError
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        items = await address_repository.get_by_user_id(
            session=session,
            user_id=user.id,
            include_deleted=query.include_deleted,
            limit=query.limit,
            offset=query.offset,
        )
        total = await address_repository.count_by_user_id(
            session=session,
            user_id=user.id,
            include_deleted=query.include_deleted,
        )
        response = AddressListResponse(
            items=items,
            total=total,
            limit=query.limit,
            offset=query.offset,
        )
        await profile_cache_service.set_addresses(
            address_version=address_version,
            redis_service=redis_service,
            user_id=user.id,
            include_deleted=query.include_deleted,
            limit=query.limit,
            offset=query.offset,
            response=response,
            ttl_seconds=settings.profile_addresses.cache_ttl_seconds,
        )
        return response
