from decimal import Decimal
from datetime import datetime

from sqlalchemy import select, func
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.db.models.pickup_point import PickupPoint
from source.schemas.pydantic.admin_product import AdminProductStoreResponse, AdminProductStoreUpdateRequest
from source.errors.delivery import PickupPointAdminNotFoundError
from source.services.stock import StockService

from source.config.settings import settings
from source.errors.category import CategoryNotFoundError
from source.errors.auth import AdminAuthAccessDeniedError, InactiveUserError
from source.errors.product import (
    ProductActiveOrderExistsError,
    ProductBarcodeAlreadyExistsError,
    ProductNotFoundError,
    ProductSkuAlreadyExistsError,
    ProductSlugAlreadyExistsError,
    ProductStoreStockRequiredError,
)
from source.schemas.pydantic.admin_product import (
    AdminProductCreateRequest,
    AdminProductDetailResponse,
    AdminProductImageResponse,
    AdminProductListQueryParams,
    AdminProductListResponse,
    AdminProductSeoResponse,
    AdminProductUpdateRequest,
    AdminProductUpdateResponse,
    MessageResponse,
    ProductAvailabilityResponse,
    ProductAvailabilityUpdateRequest,
    ProductStockResponse,
    ProductStockUpdateRequest,
)
from source.services.admin_auth import STAFF_ROLES
from source.services.admin_dashboard_cache import AdminDashboardCacheService
from source.services.redis import RedisService
from source.utils.product import build_stock_display
from source.utils.query_hash import build_query_hash
from source.utils.search import normalize_search_query


class AdminProductService:
    async def get_store_products(self, *, session, user, permission_service, product_repository, product_id):
        self._check_read_permission(user=user, permission_service=permission_service)
        product = await product_repository.get_by_id(session=session, product_id=product_id)
        if product is None or product.is_deleted:
            raise ProductNotFoundError
        customer_price, _, _ = product_repository.branch_prices()
        result = await session.execute(
            select(PickupPoint, ProductStock, customer_price)
            .select_from(PickupPoint)
            .join(Product, Product.id == product_id)
            .outerjoin(ProductStock, (ProductStock.pickup_point_id == PickupPoint.id) & (ProductStock.product_id == Product.id))
            .where(PickupPoint.is_active.is_(True), PickupPoint.is_deleted.is_(False))
            .order_by(PickupPoint.sort_order, PickupPoint.id)
        )
        return [self._store_response(product, point, stock, price) for point, stock, price in result.all()]

    def _store_response(self, product, point, stock, customer_price):
        custom_price = stock is not None and stock.price is not None
        return AdminProductStoreResponse(
            store_id=point.id, store_name=point.name, address=point.address,
            stock_quantity=stock.stock_quantity if stock else Decimal("0"),
            reserved_quantity=stock.reserved_quantity if stock else Decimal("0"),
            price=stock.price if custom_price else product.price,
            old_price=stock.old_price if custom_price else product.old_price,
            uses_base_price=not custom_price,
            customer_price=customer_price,
        )

    async def update_store_product(self, *, session, user, permission_service, product_repository,
                                   product_id, store_id, data, commiter, redis_service,
                                   product_cache_service, cart_cache_service, admin_product_cache_service,
                                   admin_audit_log_repository):
        if {"price", "old_price"} & data.model_fields_set:
            self._check_update_permission(user=user, permission_service=permission_service)
        if "stock_quantity" in data.model_fields_set:
            self._check_stock_update_permission(user=user, permission_service=permission_service)
        products = await product_repository.get_by_ids(session=session, product_ids=[product_id], for_update=True)
        if not products or products[0].is_deleted:
            raise ProductNotFoundError
        product = products[0]
        point = await session.scalar(select(PickupPoint).where(PickupPoint.id == store_id, PickupPoint.is_deleted.is_(False)))
        if point is None:
            raise PickupPointAdminNotFoundError
        stock = await session.scalar(select(ProductStock).where(
            ProductStock.product_id == product_id, ProductStock.pickup_point_id == store_id,
        ).with_for_update())
        if stock is None:
            stock = ProductStock(product_id=product_id, pickup_point_id=store_id,
                                 stock_quantity=Decimal("0"), reserved_quantity=Decimal("0"), low_stock_threshold=product.low_stock_threshold)
            session.add(stock)
        previous = {"stock_quantity": str(stock.stock_quantity), "price": str(stock.price) if stock.price is not None else None,
                    "old_price": str(stock.old_price) if stock.old_price is not None else None}
        if "stock_quantity" in data.model_fields_set:
            StockService().validate_stock_quantity(product=product, stock_quantity=data.stock_quantity)
            stock.stock_quantity = data.stock_quantity
            stock.stock_updated_at = datetime.now(settings.tz)
        if "price" in data.model_fields_set:
            stock.price = data.price
            if data.price is None:
                stock.old_price = None
        if "old_price" in data.model_fields_set:
            stock.old_price = data.old_price
        if {"price", "old_price"} & data.model_fields_set:
            self._validate_old_price(stock.price, stock.old_price)
            stock.price_updated_at = datetime.now(settings.tz)
        await session.flush()
        if "stock_quantity" in data.model_fields_set:
            product.stock_quantity = await session.scalar(
                select(func.coalesce(func.sum(ProductStock.stock_quantity), 0)).where(ProductStock.product_id == product_id)
            )
        await admin_audit_log_repository.create(
            session=session, user_id=user.id, login=getattr(user, "email", None) or str(user.id),
            event="admin_store_product_update", status="success",
            details={"product_id": product_id, "store_id": store_id, "before": previous, "update": data.model_dump(mode="json", exclude_unset=True)},
        )
        prices = await product_repository.get_public_prices(
            session=session, product_ids=[product_id], store_id=store_id,
        )
        response = self._store_response(product, point, stock, prices[product_id][0])
        await commiter.commit()
        await product_cache_service.invalidate_all(redis_service=redis_service)
        await cart_cache_service.invalidate_all(redis_service=redis_service)
        await admin_product_cache_service.invalidate_all(redis_service=redis_service)
        return response

    def _check_read_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:products:read" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    def _check_create_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:products:create" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    def _check_update_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:products:update" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    def _check_delete_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:products:delete" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    def _check_stock_update_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:products:stock:update" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

    @staticmethod
    def _validate_old_price(price: Decimal | None, old_price: Decimal | None) -> None:
        if old_price is not None and (price is None or old_price <= price):
            raise ValueError("Цена до скидки должна быть выше текущей. Если скидки нет, оставьте поле пустым.")

    def _validate_quantities(
        self,
        *,
        product_type: str,
        quantity_step,
        min_quantity,
    ) -> None:
        if product_type == "piece":
            if min_quantity < 1:
                raise ValueError("Минимальное количество для штучных товаров должно быть больше или равно 1")
            if quantity_step != Decimal("1"):
                raise ValueError("Шаг количества для штучных товаров должен быть равен 1")
        if product_type == "weight" and quantity_step not in {
            Decimal("0.1"),
            Decimal("0.5"),
            Decimal("1"),
        }:
            raise ValueError("Шаг количества для весовых товаров должен быть 0.1, 0.5 или 1")

    async def get_products(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        query: AdminProductListQueryParams,
        permission_service,
        product_repository,
        admin_product_cache_service,
    ) -> AdminProductListResponse:
        self._check_read_permission(user=user, permission_service=permission_service)

        normalized_query = query.model_copy(
            update={"q": normalize_search_query(query.q) if query.q is not None else None},
        )
        # Счётчики меняются при каждом открытии товара, независимо от обновлений каталога.
        query_hash = None if query.include_views else build_query_hash(normalized_query.model_dump())
        if query_hash is not None:
            cached_products = await admin_product_cache_service.get_list(
                redis_service=redis_service,
                query_hash=query_hash,
            )
            if cached_products is not None:
                return cached_products

        items = await product_repository.admin_get_list(session=session, query=normalized_query)
        total = await product_repository.admin_count(session=session, query=normalized_query)
        response = AdminProductListResponse.build(
            items=items,
            total=total,
            page=normalized_query.page,
            limit=normalized_query.limit,
        )
        if query_hash is not None:
            await admin_product_cache_service.set_list(
                redis_service=redis_service,
                query_hash=query_hash,
                response=response,
                ttl_seconds=settings.products.admin_list_cache_ttl_seconds,
            )
        return response

    async def create_product(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        data: AdminProductCreateRequest,
        commiter,
        permission_service,
        product_repository,
        category_repository,
        admin_audit_log_repository,
        product_cache_service,
        admin_product_cache_service,
        admin_category_cache_service,
        category_cache_service,
    ) -> AdminProductDetailResponse:
        self._check_create_permission(user=user, permission_service=permission_service)
        self._validate_old_price(data.price, data.old_price)

        await category_repository.lock_tree(session=session)
        slug = data.slug
        suffix = 2
        while await product_repository.get_by_slug(session=session, slug=slug) is not None:
            ending = f"-{suffix}"
            slug = data.slug[:255 - len(ending)].rstrip("-") + ending
            suffix += 1
        if data.sku is not None and await product_repository.get_by_sku(session=session, sku=data.sku) is not None:
            raise ProductSkuAlreadyExistsError
        if data.barcode is not None and await product_repository.get_by_barcode(session=session, barcode=data.barcode) is not None:
            raise ProductBarcodeAlreadyExistsError

        category = await category_repository.get_by_id(session=session, category_id=data.category_id)
        if category is None:
            raise CategoryNotFoundError

        product = await product_repository.create(
            session=session,
            name=data.name,
            slug=slug,
            description=data.description,
            food_info=data.food_info.model_dump(mode="json", exclude_none=True) if data.food_info else None,
            category_id=data.category_id,
            price=data.price,
            old_price=data.old_price,
            unit=data.unit,
            product_type=data.product_type,
            quantity_step=data.quantity_step,
            min_quantity=data.min_quantity,
            stock_quantity=data.stock_quantity,
            low_stock_threshold=data.low_stock_threshold,
            is_halal=data.is_halal,
            is_active=data.is_active,
            is_available=data.is_available,
            article=data.sku,
            barcode=data.barcode,
            meta_title=data.meta_title,
            meta_description=data.meta_description,
            sync_status="manual",
        )
        await admin_audit_log_repository.create(
            session=session,
            user_id=user.id,
            login=getattr(user, "email", None) or getattr(user, "phone", None) or str(user.id),
            event="admin_product_create",
            status="success",
            details={
                "product_id": product.id,
                "name": product.name,
                "slug": product.slug,
                "category_id": product.category_id,
            },
        )
        await commiter.commit()

        await product_cache_service.invalidate_all(redis_service=redis_service)
        await admin_product_cache_service.invalidate_all(redis_service=redis_service)
        await admin_category_cache_service.invalidate_all(redis_service=redis_service)
        await category_cache_service.invalidate_all(redis_service=redis_service)

        return AdminProductDetailResponse(
            id=product.id,
            name=product.name,
            slug=product.slug,
            description=product.description,
            food_info=getattr(product, "food_info", None),
            category_id=product.category_id,
            price=product.price,
            old_price=product.old_price,
            unit=product.unit,
            product_type=product.product_type,
            quantity_step=product.quantity_step,
            min_quantity=product.min_quantity,
            has_store_stock=False,
            stock_quantity=product.stock_quantity,
            low_stock_threshold=product.low_stock_threshold,
            is_halal=getattr(product, "is_halal", False),
            is_active=product.is_active,
            is_available=product.is_available,
            sku=product.article,
            barcode=product.barcode,
            external_1c_id=product.external_1c_id,
            sync_status=product.sync_status,
            images=[],
            seo=AdminProductSeoResponse(
                meta_title=product.meta_title,
                meta_description=product.meta_description,
            ),
        )

    async def get_product_detail(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        product_id: int,
        permission_service,
        product_repository,
        product_image_repository,
        discount_repository,
        admin_product_cache_service,
    ) -> AdminProductDetailResponse:
        self._check_read_permission(user=user, permission_service=permission_service)

        cached_product = await admin_product_cache_service.get_detail(
            redis_service=redis_service,
            product_id=product_id,
        )
        if cached_product is not None and cached_product.has_store_stock is not None and all(
            image.product_id is not None and image.is_main is not None
            for image in cached_product.images
        ):
            return cached_product

        row = await product_repository.admin_get_by_id(session=session, product_id=product_id)
        if row is None:
            raise ProductNotFoundError
        product, _category = row

        images = await product_image_repository.get_active_models_by_product_id(session=session, product_id=product.id)
        await discount_repository.get_by_product_id(session=session, product_id=product.id)
        response = AdminProductDetailResponse(
            id=product.id,
            name=product.name,
            slug=product.slug,
            description=product.description,
            food_info=getattr(product, "food_info", None),
            category_id=product.category_id,
            price=product.price,
            old_price=product.old_price,
            unit=product.unit,
            product_type=product.product_type,
            quantity_step=product.quantity_step,
            min_quantity=product.min_quantity,
            has_store_stock=await product_repository.has_store_stock(session=session, product_id=product.id),
            stock_quantity=product.stock_quantity,
            low_stock_threshold=product.low_stock_threshold,
            is_halal=getattr(product, "is_halal", False),
            is_active=product.is_active,
            is_available=product.is_available,
            sku=product.article,
            barcode=product.barcode,
            external_1c_id=product.external_1c_id,
            sync_status=product.sync_status,
            images=[
                AdminProductImageResponse(
                    id=image.id,
                    product_id=image.product_id,
                    file_id=image.file_id,
                    url=image.url,
                    sort_order=image.sort_order,
                    is_main=image.is_main,
                    created_at=image.created_date,
                )
                for image in images
            ],
            seo=AdminProductSeoResponse(
                meta_title=product.meta_title,
                meta_description=product.meta_description,
            ),
        )
        await admin_product_cache_service.set_detail(
            redis_service=redis_service,
            product_id=product.id,
            response=response,
            ttl_seconds=settings.products.admin_detail_cache_ttl_seconds,
        )
        return response

    async def update_product(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        product_id: int,
        data: AdminProductUpdateRequest,
        commiter,
        permission_service,
        product_repository,
        category_repository,
        admin_audit_log_repository,
        product_cache_service,
        admin_product_cache_service,
        admin_category_cache_service,
    ) -> AdminProductUpdateResponse:
        self._check_update_permission(user=user, permission_service=permission_service)

        update_fields = data.model_dump(exclude_unset=True, exclude={"seo"})
        if data.food_info is not None:
            update_fields["food_info"] = data.food_info.model_dump(mode="json", exclude_none=True)
        if not update_fields:
            raise ValueError("Не передано ни одного поля для обновления")

        if "stock_quantity" in update_fields:
            self._check_stock_update_permission(user=user, permission_service=permission_service)

        changes_price = bool({"price", "old_price"} & update_fields.keys())
        row = await product_repository.admin_get_by_id(
            session=session, product_id=product_id, for_update=changes_price or "stock_quantity" in update_fields,
        )
        if row is None:
            raise ProductNotFoundError
        product, _category = row
        if "stock_quantity" in update_fields and await product_repository.has_store_stock(session=session, product_id=product_id):
            raise ProductStoreStockRequiredError
        if changes_price:
            self._validate_old_price(update_fields.get("price", product.price), update_fields.get("old_price", product.old_price))
        old_slug = product.slug

        if "slug" in update_fields and update_fields["slug"] != product.slug:
            existing_product = await product_repository.get_by_slug(session=session, slug=update_fields["slug"])
            if existing_product is not None and existing_product.id != product.id:
                raise ProductSlugAlreadyExistsError
        if "sku" in update_fields and update_fields["sku"] is not None and update_fields["sku"] != product.article:
            existing_product = await product_repository.get_by_sku(session=session, sku=update_fields["sku"])
            if existing_product is not None and existing_product.id != product.id:
                raise ProductSkuAlreadyExistsError
        if "barcode" in update_fields and update_fields["barcode"] is not None and update_fields["barcode"] != product.barcode:
            existing_product = await product_repository.get_by_barcode(session=session, barcode=update_fields["barcode"])
            if existing_product is not None and existing_product.id != product.id:
                raise ProductBarcodeAlreadyExistsError
        if "category_id" in update_fields:
            await category_repository.lock_tree(session=session)
            category = await category_repository.get_by_id(session=session, category_id=update_fields["category_id"])
            if category is None:
                raise CategoryNotFoundError

        next_product_type = update_fields.get("product_type", product.product_type)
        next_quantity_step = update_fields.get("quantity_step", product.quantity_step)
        next_min_quantity = update_fields.get("min_quantity", product.min_quantity)
        self._validate_quantities(
            product_type=next_product_type,
            quantity_step=next_quantity_step,
            min_quantity=next_min_quantity,
        )

        next_is_halal = update_fields.get("is_halal", getattr(product, "is_halal", False))
        next_name = update_fields.get("name", product.name)
        next_desc = update_fields.get("description", product.description)
        if next_is_halal:
            from source.schemas.pydantic.admin_product import PORK_FORBIDDEN_KEYWORDS
            text_to_check = f"{next_name} {next_desc or ''}".lower()
            if any(kw in text_to_check for kw in PORK_FORBIDDEN_KEYWORDS):
                raise ValueError("Свинина и продукция свиного происхождения категорически не могут быть маркированы Халяль!")

        repository_data = {
            ("article" if field == "sku" else field): value
            for field, value in update_fields.items()
        }
        before = {
            field: getattr(product, field)
            for field in repository_data
        }
        updated_product = await product_repository.update(
            session=session,
            product=product,
            data=repository_data,
        )
        changes = {
            field: {
                "old": str(before[field]) if before[field] is not None else None,
                "new": str(getattr(updated_product, field)) if getattr(updated_product, field) is not None else None,
            }
            for field in repository_data
            if before[field] != getattr(updated_product, field)
        }
        await admin_audit_log_repository.create(
            session=session,
            user_id=user.id,
            login=getattr(user, "email", None) or getattr(user, "phone", None) or str(user.id),
            event="admin_product_update",
            status="success",
            details={
                "product_id": updated_product.id,
                "changes": changes,
            },
        )
        await commiter.commit()

        await admin_product_cache_service.invalidate_product(
            redis_service=redis_service,
            product_id=updated_product.id,
        )
        await admin_category_cache_service.invalidate_all(redis_service=redis_service)
        await product_cache_service.invalidate_product(
            redis_service=redis_service,
            product_id=updated_product.id,
            slug=old_slug,
        )
        if updated_product.slug != old_slug:
            await product_cache_service.invalidate_product(
                redis_service=redis_service,
                product_id=updated_product.id,
                slug=updated_product.slug,
            )

        return AdminProductUpdateResponse(
            id=updated_product.id,
            name=updated_product.name,
            slug=updated_product.slug,
            price=updated_product.price,
            is_active=updated_product.is_active,
            is_available=updated_product.is_available,
            updated_at=updated_product.updated_date,
        )

    async def delete_product(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        product_id: int,
        commiter,
        permission_service,
        product_repository,
        order_item_repository,
        admin_audit_log_repository,
        product_cache_service,
        admin_product_cache_service,
        admin_category_cache_service,
    ) -> MessageResponse:
        self._check_delete_permission(user=user, permission_service=permission_service)

        row = await product_repository.admin_get_by_id(session=session, product_id=product_id)
        if row is None:
            raise ProductNotFoundError
        product, _category = row

        has_active_order = await order_item_repository.exists_active_order_by_product_id(
            session=session,
            product_id=product.id,
        )
        if has_active_order:
            raise ProductActiveOrderExistsError

        deleted_product = await product_repository.soft_delete(
            session=session,
            product=product,
            deleted_at=datetime.now(settings.tz),
            deleted_by=user.id,
        )
        await admin_audit_log_repository.create(
            session=session,
            user_id=user.id,
            login=getattr(user, "email", None) or getattr(user, "phone", None) or str(user.id),
            event="admin_product_delete",
            status="success",
            details={
                "product_id": deleted_product.id,
                "name": deleted_product.name,
                "slug": deleted_product.slug,
            },
        )
        await commiter.commit()

        await product_cache_service.invalidate_product(
            redis_service=redis_service,
            product_id=deleted_product.id,
            slug=deleted_product.slug,
        )
        await admin_product_cache_service.invalidate_all(redis_service=redis_service)
        await admin_category_cache_service.invalidate_all(redis_service=redis_service)

        return MessageResponse(message="Товар удалён")

    async def update_availability(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        product_id: int,
        data: ProductAvailabilityUpdateRequest,
        commiter,
        permission_service,
        product_repository,
        product_availability_log_repository,
        admin_audit_log_repository,
        product_cache_service,
        admin_product_cache_service,
    ) -> ProductAvailabilityResponse:
        self._check_update_permission(user=user, permission_service=permission_service)

        row = await product_repository.admin_get_by_id(session=session, product_id=product_id)
        if row is None:
            raise ProductNotFoundError
        product, _category = row

        old_is_available = product.is_available
        updated_product = await product_repository.update_availability(
            session=session,
            product=product,
            is_available=data.is_available,
        )
        await product_availability_log_repository.create(
            session=session,
            product_id=updated_product.id,
            user_id=user.id,
            is_available=updated_product.is_available,
            reason=data.reason,
            status="success",
        )
        await admin_audit_log_repository.create(
            session=session,
            user_id=user.id,
            login=getattr(user, "email", None) or getattr(user, "phone", None) or str(user.id),
            event="admin_product_availability_update",
            status="success",
            details={
                "product_id": updated_product.id,
                "old_is_available": old_is_available,
                "new_is_available": updated_product.is_available,
                "reason": data.reason,
            },
        )
        await commiter.commit()

        await product_cache_service.invalidate_product(
            redis_service=redis_service,
            product_id=updated_product.id,
            slug=updated_product.slug,
        )
        await admin_product_cache_service.invalidate_product(
            redis_service=redis_service,
            product_id=updated_product.id,
        )
        await redis_service.delete_by_pattern("cart:*")

        return ProductAvailabilityResponse(
            id=updated_product.id,
            is_available=updated_product.is_available,
            reason=data.reason,
            updated_at=updated_product.updated_date,
        )

    async def update_stock(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        product_id: int,
        data: ProductStockUpdateRequest,
        commiter,
        permission_service,
        product_repository,
        stock_service,
        stock_movement_service,
        stock_movement_repository,
        admin_audit_log_repository,
        product_cache_service,
        admin_product_cache_service,
    ) -> ProductStockResponse:
        self._check_stock_update_permission(user=user, permission_service=permission_service)

        row = await product_repository.admin_get_by_id(session=session, product_id=product_id, for_update=True)
        if row is None:
            raise ProductNotFoundError
        product, _category = row

        if await product_repository.has_store_stock(session=session, product_id=product_id):
            raise ProductStoreStockRequiredError

        previous_stock_quantity = product.stock_quantity
        stock_service.validate_stock_quantity(product=product, stock_quantity=data.stock_quantity)
        new_stock_quantity = stock_service.calculate_new_stock(
            current_stock=product.stock_quantity,
            quantity=data.stock_quantity,
            operation=data.operation,
        )
        stock_service.validate_stock_quantity(product=product, stock_quantity=new_stock_quantity)
        low_stock_threshold = data.low_stock_threshold if data.low_stock_threshold is not None else product.low_stock_threshold
        is_available = False if new_stock_quantity <= 0 else product.is_available

        updated_product = await product_repository.update_stock(
            session=session,
            product=product,
            stock_quantity=new_stock_quantity,
            low_stock_threshold=low_stock_threshold,
            is_available=is_available,
        )
        await stock_movement_service.create_log(
            session=session,
            stock_movement_repository=stock_movement_repository,
            product_id=updated_product.id,
            user_id=user.id,
            operation=data.operation,
            quantity=data.stock_quantity,
            previous_stock_quantity=previous_stock_quantity,
            new_stock_quantity=updated_product.stock_quantity,
            low_stock_threshold=updated_product.low_stock_threshold,
            reason=data.reason,
        )
        await admin_audit_log_repository.create(
            session=session,
            user_id=user.id,
            login=getattr(user, "email", None) or getattr(user, "phone", None) or str(user.id),
            event="admin_product_stock_update",
            status="success",
            details={
                "product_id": updated_product.id,
                "operation": data.operation,
                "quantity": str(data.stock_quantity),
                "previous_stock_quantity": str(previous_stock_quantity),
                "new_stock_quantity": str(updated_product.stock_quantity),
                "low_stock_threshold": str(updated_product.low_stock_threshold),
                "reason": data.reason,
            },
        )
        await commiter.commit()

        await product_cache_service.invalidate_product(
            redis_service=redis_service,
            product_id=updated_product.id,
            slug=updated_product.slug,
        )
        await admin_product_cache_service.invalidate_product(
            redis_service=redis_service,
            product_id=updated_product.id,
        )
        await AdminDashboardCacheService().invalidate_low_stock(redis_service=redis_service)
        await redis_service.delete_by_pattern("cart:*")

        return ProductStockResponse(
            id=updated_product.id,
            stock_quantity=updated_product.stock_quantity,
            low_stock_threshold=updated_product.low_stock_threshold,
            is_available=updated_product.is_available,
            stock_display=build_stock_display(
                is_available=updated_product.is_available,
                stock_quantity=updated_product.stock_quantity,
                unit=updated_product.unit,
            ),
            updated_at=updated_product.updated_date,
        )
