import re
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import case, desc, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from source.config.settings import settings
from source.db.models.category import Category
from source.db.models.discount import Discount, DiscountCategory, DiscountProduct
from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.db.models.product_view import ProductView
from source.repositories.category import active_category_paths
from source.repositories.discount import DiscountRepository
from source.schemas.pydantic.admin_product import (
    AdminProductCategoryResponse,
    AdminProductFilters,
    AdminProductListItemResponse,
    AdminProductListQueryParams,
)
from source.schemas.pydantic.product import (
    ProductCategoryShortResponse,
    ProductDetailResponse,
    ProductDiscountedQueryParams,
    ProductFacetsResponse,
    ProductListQueryParams,
    ProductNewQueryParams,
    ProductPopularQueryParams,
    ProductSearchQueryParams,
    ProductSimilarQueryParams,
    ProductSeoResponse,
    ProductShortResponse,
)
from source.schemas.pydantic.admin_dashboard import (
    AdminLowStockProductResponse,
    AdminLowStockQueryParams,
    AdminPopularProductResponse,
)
from source.schemas.pydantic.discount import DiscountProductsQueryParams
from source.utils.product import build_detailed_stock_display, build_stock_display, calculate_discount_percent, public_old_price
from source.utils.search import catalog_matches, search_lower, text_matches, typo_matches


def _search_product_id(value: str) -> int | None:
    if not value.isdecimal():
        return None
    product_id = int(value)
    return product_id if 0 < product_id <= 2**63 - 1 else None


class ProductRepository:
    def _in_stock(self, store_id: int | None):
        if store_id is None:
            return Product.is_available.is_(True) & (Product.stock_quantity > 0)
        return Product.is_available.is_(True) & exists(select(ProductStock.id).where(
            ProductStock.product_id == Product.id,
            ProductStock.pickup_point_id == store_id,
            ProductStock.stock_quantity > 0,
        ))

    def _store_prices(self, store_id: int | None):
        if store_id is None:
            return DiscountRepository.product_price(Product.price, Product.old_price), func.greatest(Product.price, Product.old_price)
        stock_price = select(ProductStock.price).where(
            ProductStock.product_id == Product.id,
            ProductStock.pickup_point_id == store_id,
        ).correlate(Product).scalar_subquery()
        stock_old_price = select(ProductStock.old_price).where(
            ProductStock.product_id == Product.id,
            ProductStock.pickup_point_id == store_id,
        ).correlate(Product).scalar_subquery()
        price = func.coalesce(stock_price, Product.price)
        old_price = case((stock_price.is_not(None), stock_old_price), else_=Product.old_price)
        return DiscountRepository.product_price(price, old_price), func.greatest(price, old_price)

    @staticmethod
    def branch_prices():
        price = func.coalesce(ProductStock.price, Product.price)
        old_price = case((ProductStock.price.is_not(None), ProductStock.old_price), else_=Product.old_price)
        return DiscountRepository.product_price(price, old_price), price, old_price

    async def get_public_prices(self, *, session: AsyncSession, product_ids: list[int], store_id: int | None):
        if store_id is None:
            price, regular, old = DiscountRepository.product_price(Product.price, Product.old_price), Product.price, Product.old_price
        else:
            price, regular, old = self.branch_prices()
        statement = select(
            Product.id, price, regular, old,
            Product.is_active & ~Product.is_deleted & Product.is_available,
        ).where(Product.id.in_(product_ids))
        if store_id is not None:
            statement = statement.outerjoin(ProductStock, (
                (ProductStock.product_id == Product.id) & (ProductStock.pickup_point_id == store_id)
            ))
        result = await session.execute(statement)
        return {
            product_id: (sale, public_old_price(sale, current, previous), available)
            for product_id, sale, current, previous, available in result.all()
        }

    def _store_assortment(self, statement, store_id: int | None):
        if store_id is None:
            return statement
        return statement.where(exists(select(ProductStock.id).where(
            ProductStock.product_id == Product.id,
            ProductStock.pickup_point_id == store_id,
        )))

    @classmethod
    def _admin_statement(cls, *, query: AdminProductFilters):
        statement = (
            select(Product, Category)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(Product.is_deleted.is_(False))
        )
        if query.has_views is not None:
            viewed = exists().where(*cls._view_conditions(query))
            statement = statement.where(viewed if query.has_views else ~viewed)
        if query.has_image is not None:
            image = func.nullif(func.trim(Product.preview_image_url), "")
            statement = statement.where(image.is_not(None) if query.has_image else image.is_(None))
        if query.category_id is not None:
            statement = statement.where(Product.category_id == query.category_id)
        if query.is_active is not None:
            statement = statement.where(Product.is_active.is_(query.is_active))
        if query.is_available is not None:
            statement = statement.where(Product.is_available.is_(query.is_available))
        if query.in_stock is True:
            statement = statement.where(Product.stock_quantity > 0)
        elif query.in_stock is False:
            statement = statement.where(Product.stock_quantity <= 0)
        if query.low_stock is True:
            statement = statement.where(Product.stock_quantity <= Product.low_stock_threshold)
        elif query.low_stock is False:
            statement = statement.where(Product.stock_quantity > Product.low_stock_threshold)
        if query.product_type is not None:
            statement = statement.where(Product.product_type == query.product_type)
        if query.sync_status is not None:
            statement = statement.where(Product.sync_status == query.sync_status)
        if query.q is not None:
            statement = statement.where(
                or_(
                    catalog_matches(Product.name, query.q),
                    text_matches(Product.article, query.q),
                    text_matches(Product.barcode, query.q),
                    text_matches(Product.external_1c_id, query.q),
                ),
            )
        return statement

    @staticmethod
    def _view_conditions(query: AdminProductFilters):
        conditions = [ProductView.product_id == Product.id]
        if query.views_from is not None:
            conditions.append(ProductView.view_date >= query.views_from)
        if query.views_to is not None:
            conditions.append(ProductView.view_date <= query.views_to)
        return conditions

    @staticmethod
    def _apply_admin_sort(statement, *, sort: str):
        match sort:
            case "views_desc":
                return statement.order_by(desc("total_views"), Product.id.desc())
            case "views_asc":
                return statement.order_by("total_views", Product.id.asc())
            case "name_asc":
                return statement.order_by(Product.name.asc(), Product.id.asc())
            case "price_asc":
                return statement.order_by(Product.price.asc(), Product.name.asc())
            case "stock_asc":
                return statement.order_by(Product.stock_quantity.asc(), Product.name.asc())
            case "newest" | _:
                return statement.order_by(desc(Product.created_date), Product.id.desc())

    @classmethod
    def admin_list_statement(cls, *, query: AdminProductFilters):
        statement = cls._admin_statement(query=query)
        if query.include_views:
            total_views = (
                select(func.coalesce(func.sum(ProductView.view_count), 0))
                .where(*cls._view_conditions(query))
                .scalar_subquery()
            )
            statement = statement.add_columns(total_views.label("total_views"))
        return cls._apply_admin_sort(statement, sort=query.sort)

    async def admin_get_list(
        self,
        *,
        session: AsyncSession,
        query: AdminProductListQueryParams,
    ) -> list[AdminProductListItemResponse]:
        statement = self.admin_list_statement(query=query)
        result = await session.execute(statement.limit(query.limit).offset(query.offset))
        return [
            self._build_admin_product_response(
                product=row[0], category=row[1], total_views=row[2] if query.include_views else None,
            )
            for row in result.all()
        ]

    async def admin_count(
        self,
        *,
        session: AsyncSession,
        query: AdminProductListQueryParams,
    ) -> int:
        products_subquery = self._admin_statement(query=query).subquery()
        result = await session.execute(select(func.count()).select_from(products_subquery))
        return int(result.scalar_one())

    async def admin_get_by_id(
        self,
        *,
        session: AsyncSession,
        product_id: int,
        for_update: bool = False,
    ) -> tuple[Product, Category | None] | None:
        statement = (
            select(Product, Category)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(
                Product.id == product_id,
                Product.is_deleted.is_(False),
            )
        )
        if for_update:
            statement = statement.with_for_update(of=Product)
        result = await session.execute(statement)
        return result.one_or_none()

    async def has_store_stock(self, *, session: AsyncSession, product_id: int) -> bool:
        return bool(await session.scalar(select(exists().where(ProductStock.product_id == product_id))))

    def _low_stock_statement(self, *, category_id: int | None = None):
        statement = select(Product).where(
            Product.is_active.is_(True),
            Product.is_deleted.is_(False),
            Product.stock_quantity <= Product.low_stock_threshold,
        )
        if category_id is not None:
            statement = statement.where(Product.category_id == category_id)
        return statement

    async def count_low_stock(self, *, session: AsyncSession, category_id: int | None = None) -> int:
        products_subquery = self._low_stock_statement(category_id=category_id).subquery()
        result = await session.execute(select(func.count()).select_from(products_subquery))
        return int(result.scalar_one())

    async def get_low_stock(
        self,
        *,
        session: AsyncSession,
        query: AdminLowStockQueryParams,
    ) -> list[AdminLowStockProductResponse]:
        result = await session.execute(
            self._low_stock_statement(category_id=query.category_id)
            .order_by(Product.stock_quantity.asc(), Product.name.asc())
            .limit(query.limit)
            .offset(query.offset),
        )
        return [
            AdminLowStockProductResponse(
                id=product.id,
                preview_image_url=product.preview_image_url,
                name=product.name,
                sku=product.article,
                unit=product.unit,
                product_type=product.product_type,
                stock_quantity=product.stock_quantity,
                low_stock_threshold=product.low_stock_threshold,
                is_available=product.is_available,
            )
            for product in result.scalars().all()
        ]

    async def count_total_active(self, *, session: AsyncSession) -> int:
        result = await session.execute(
            select(func.count(Product.id)).where(
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
            ),
        )
        return int(result.scalar_one())

    async def get_dashboard_popular_products(
        self,
        *,
        session: AsyncSession,
        limit: int = 5,
    ) -> list[AdminPopularProductResponse]:
        result = await session.execute(
            select(Product)
            .where(
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
            )
            .order_by(Product.popularity.desc(), Product.name.asc())
            .limit(limit),
        )
        return [
            AdminPopularProductResponse(
                id=product.id,
                name=product.name,
                preview_image_url=product.preview_image_url,
                price=product.price,
                popularity=product.popularity,
            )
            for product in result.scalars().all()
        ]

    async def get_by_external_1c_ids(
        self,
        *,
        session: AsyncSession,
        external_1c_ids: set[str],
    ) -> list[Product]:
        if not external_1c_ids:
            return []
        result = await session.execute(select(Product).where(Product.external_1c_id.in_(external_1c_ids)))
        return list(result.scalars().all())

    async def get_by_slugs(self, *, session: AsyncSession, slugs: set[str]) -> list[Product]:
        if not slugs:
            return []
        result = await session.execute(select(Product).where(Product.slug.in_(slugs)))
        return list(result.scalars().all())

    async def bulk_create(
        self,
        *,
        session: AsyncSession,
        items: list[dict],
    ) -> list[Product]:
        products = [Product(**item) for item in items]
        session.add_all(products)
        await session.flush()
        return products

    async def bulk_update(
        self,
        *,
        session: AsyncSession,
        products: list[Product],
    ) -> list[Product]:
        for product in products:
            session.add(product)
        await session.flush()
        return products

    async def bulk_update_prices(
        self,
        *,
        session: AsyncSession,
        products: list[Product],
    ) -> list[Product]:
        return await self.bulk_update(session=session, products=products)

    async def bulk_update_stocks(
        self,
        *,
        session: AsyncSession,
        products: list[Product],
    ) -> list[Product]:
        return await self.bulk_update(session=session, products=products)

    @staticmethod
    def _recent_product():
        return Product.created_date >= func.now() - timedelta(days=settings.products.new_default_days)

    async def get_facets(
        self,
        *,
        session: AsyncSession,
        category_ids: set[int] | None = None,
        store_id: int | None = None,
        has_discount: bool = False,
        new_only: bool = False,
        q: str | None = None,
        include_unavailable: bool = False,
    ) -> ProductFacetsResponse:
        price, old_price = self._store_prices(store_id)
        columns = (
            func.count(case(((old_price.is_not(None)) & (old_price > price), 1))).label("discount_count"),
            func.count(case((Product.is_halal.is_(True), 1))).label("halal_count"),
            func.count(case((Product.food_info["gluten_free"].as_boolean().is_(True), 1))).label("gluten_free_count"),
            func.coalesce(func.min(price), Decimal("0.00")).label("min_price"),
            func.coalesce(func.max(price), Decimal("0.00")).label("max_price"),
            func.count(Product.id).label("total_count"),
        )
        if q is not None:
            statement = self._search_statement(
                query=ProductSearchQueryParams(
                    q=q,
                    store_id=store_id,
                    in_stock=None if include_unavailable else True,
                    has_discount=True if has_discount else None,
                    new_only=new_only,
                ),
                category_ids=category_ids,
            ).with_only_columns(*columns)
        else:
            statement = select(*columns).where(
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
            )
            if include_unavailable:
                statement = self._store_assortment(statement, store_id)
            else:
                statement = statement.where(self._in_stock(store_id))
            if new_only:
                statement = statement.where(self._recent_product())
            if has_discount:
                statement = statement.where(old_price.is_not(None), old_price > price)
            if category_ids is not None:
                statement = statement.where(Product.category_id.in_(category_ids))

        result = (await session.execute(statement)).one()
        discount_count = int(result.discount_count or 0)
        halal_count = int(result.halal_count or 0)
        total_count = int(result.total_count or 0)
        min_price = Decimal(str(result.min_price or "0.00"))
        max_price = Decimal(str(result.max_price or "0.00"))

        brand = Product.food_info["brand"].as_string()
        brands = await session.scalars(
            statement.with_only_columns(brand).where(brand.is_not(None)).distinct().order_by(brand)
        )
        return ProductFacetsResponse(
            brands=list(brands),
            has_gluten_free=result.gluten_free_count > 0,
            has_discounts=discount_count > 0,
            discount_count=discount_count,
            has_halal=halal_count > 0,
            halal_count=halal_count,
            min_price=min_price,
            max_price=max_price,
            total_count=total_count,
        )

    def _base_statement(self, *, query: ProductListQueryParams, category_ids: set[int] | None):
        price, old_price = self._store_prices(query.store_id)
        statement = (
            select(Product, Category)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
            )
        )
        if category_ids is not None:
            statement = statement.where(Product.category_id.in_(category_ids))
        if query.in_stock is not None:
            available = self._in_stock(query.store_id)
            statement = statement.where(available if query.in_stock else ~available)
        if query.min_price is not None:
            statement = statement.where(price >= query.min_price)
        if query.max_price is not None:
            statement = statement.where(price <= query.max_price)
        if query.new_only:
            statement = statement.where(self._recent_product())
        if query.has_discount is True:
            statement = statement.where(
                old_price.is_not(None),
                old_price > price,
            )
        elif query.has_discount is False:
            statement = statement.where(
                (old_price.is_(None)) | (old_price <= price),
            )
        if query.brand is not None:
            statement = statement.where(Product.food_info["brand"].as_string() == query.brand)
        if query.gluten_free is not None:
            statement = statement.where(Product.food_info["gluten_free"].as_boolean().is_(query.gluten_free))
        if query.product_type is not None:
            statement = statement.where(Product.product_type == query.product_type)
        if query.tag is not None:
            tag_val = query.tag.strip()
            if tag_val.lower() in ("halal", "халяль"):
                statement = statement.where(
                    (Product.is_halal.is_(True))
                    | text_matches(Product.name, tag_val)
                    | text_matches(Product.description, tag_val)
                    | text_matches(Product.search_keywords, tag_val)
                )
            else:
                statement = statement.where(
                    text_matches(Product.name, tag_val)
                    | text_matches(Product.description, tag_val)
                    | text_matches(Product.search_keywords, tag_val)
                )
        if query.barcode is not None:
            statement = statement.where(Product.barcode == query.barcode)
        if query.article is not None:
            article_val = query.article.strip()
            clean_val = re.sub(r"^(арт|art)\.?\s*[:\-]?\s*", "", article_val, flags=re.IGNORECASE).strip()
            article_filters = [text_matches(Product.article, article_val)]
            if clean_val and clean_val != article_val:
                article_filters.append(text_matches(Product.article, clean_val))
            if (product_id := _search_product_id(clean_val)) is not None:
                article_filters.append(Product.id == product_id)
            statement = statement.where(or_(*article_filters))
        return self._store_assortment(statement, query.store_id)

    def _apply_sort(self, statement, *, sort: str | None, store_id: int | None = None):
        price, _ = self._store_prices(store_id)
        match sort:
            case "price_asc":
                return statement.order_by(price.asc(), Product.name.asc())
            case "price_desc":
                return statement.order_by(price.desc(), Product.name.asc())
            case "newest":
                return statement.order_by(desc(Product.created_date), Product.name.asc())
            case "popular":
                return statement.order_by(Product.popularity.desc(), Product.name.asc())
            case "name_desc":
                return statement.order_by(Product.name.desc())
            case "name_asc" | _:
                return statement.order_by(Product.name.asc())

    def _search_statement(self, *, query: ProductSearchQueryParams, category_ids: set[int] | None):
        price, old_price = self._store_prices(query.store_id)
        clean_q = re.sub(r"^(арт|art)\.?\s*[:\-]?\s*", "", query.q, flags=re.IGNORECASE).strip()
        search_conditions = [
            catalog_matches(Category.name, query.q),
            catalog_matches(Product.name, query.q),
            catalog_matches(Product.food_info["brand"].as_string(), query.q),
            catalog_matches(Product.description, query.q),
            text_matches(Product.article, query.q),
            text_matches(Product.barcode, query.q),
            catalog_matches(Product.search_keywords, query.q),
            typo_matches(func.concat_ws(
                " ", Product.name, Category.name, Product.food_info["brand"].as_string(), Product.search_keywords,
            ), query.q),
        ]
        if clean_q and clean_q != query.q:
            search_conditions.append(text_matches(Product.article, clean_q))
        if (product_id := _search_product_id(clean_q)) is not None:
            search_conditions.append(Product.id == product_id)

        statement = (
            select(Product, Category)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
                or_(*search_conditions),
            )
        )
        if category_ids is not None:
            statement = statement.where(Product.category_id.in_(category_ids))
        if query.article is not None:
            article_val = query.article.strip()
            clean_art = re.sub(r"^(арт|art)\.?\s*[:\-]?\s*", "", article_val, flags=re.IGNORECASE).strip()
            art_filters = [text_matches(Product.article, article_val)]
            if clean_art and clean_art != article_val:
                art_filters.append(text_matches(Product.article, clean_art))
            if (product_id := _search_product_id(clean_art)) is not None:
                art_filters.append(Product.id == product_id)
            statement = statement.where(or_(*art_filters))
        if query.in_stock is not None:
            available = self._in_stock(query.store_id)
            statement = statement.where(available if query.in_stock else ~available)
        if query.min_price is not None:
            statement = statement.where(price >= query.min_price)
        if query.max_price is not None:
            statement = statement.where(price <= query.max_price)
        if query.new_only:
            statement = statement.where(self._recent_product())
        if query.has_discount is True:
            statement = statement.where(old_price.is_not(None), old_price > price)
        elif query.has_discount is False:
            statement = statement.where(old_price.is_(None) | (old_price <= price))
        if query.brand is not None:
            statement = statement.where(Product.food_info["brand"].as_string() == query.brand)
        if query.gluten_free is not None:
            statement = statement.where(Product.food_info["gluten_free"].as_boolean().is_(query.gluten_free))
        if query.product_type is not None:
            statement = statement.where(Product.product_type == query.product_type)
        if query.tag is not None:
            tag_val = query.tag.strip()
            if tag_val.lower() in ("halal", "халяль"):
                statement = statement.where(
                    (Product.is_halal.is_(True))
                    | text_matches(Product.name, tag_val)
                    | text_matches(Product.description, tag_val)
                    | text_matches(Product.search_keywords, tag_val)
                )
            else:
                statement = statement.where(
                    text_matches(Product.name, tag_val)
                    | text_matches(Product.description, tag_val)
                    | text_matches(Product.search_keywords, tag_val)
                )
        return self._store_assortment(statement, query.store_id)

    def _apply_search_sort(self, statement, *, query: ProductSearchQueryParams):
        price, old_price = self._store_prices(query.store_id)
        match query.sort:
            case "price_asc":
                return statement.order_by(price.asc(), Product.name.asc())
            case "price_desc":
                return statement.order_by(price.desc(), Product.name.asc())
            case "newest":
                return statement.order_by(desc(Product.created_date), Product.name.asc())
            case "popular":
                return statement.order_by(Product.popularity.desc(), Product.name.asc())
            case "name_asc" | "name_desc":
                return self._apply_sort(statement, sort=query.sort, store_id=query.store_id).order_by(Product.id)
            case "relevance" | _:
                clean_q = re.sub(r"^(арт|art)\.?\s*[:\-]?\s*", "", query.q, flags=re.IGNORECASE).strip()
                relevance_cases = [
                    (Product.article == query.q, 0),
                    (Product.barcode == query.q, 0),
                ]
                if clean_q and clean_q != query.q:
                    relevance_cases.append((Product.article == clean_q, 0))
                if (product_id := _search_product_id(clean_q)) is not None:
                    relevance_cases.append((Product.id == product_id, 0))
                relevance_cases.extend([
                    (search_lower(Product.name) == query.q.lower(), 1),
                    (text_matches(Product.name, query.q, prefix=True), 2),
                    (text_matches(Product.article, query.q, prefix=True), 2),
                    (catalog_matches(Product.name, query.q), 3),
                    (catalog_matches(Product.food_info["brand"].as_string(), query.q), 4),
                    (catalog_matches(Product.search_keywords, query.q), 4),
                    (typo_matches(Product.name, query.q, allow_prefix=False), 5),
                    (typo_matches(Product.name, query.q), 6),
                    (catalog_matches(Category.name, query.q), 7),
                    (catalog_matches(Product.description, query.q), 8),
                ])
                return statement.order_by(
                    case(*relevance_cases, else_=9),
                    Product.popularity.desc(),
                    Product.name.asc(),
                    Product.id,
                )

    def _popular_statement(self, *, query: ProductPopularQueryParams, category_ids: set[int] | None):
        period_start = datetime.now(settings.tz) - timedelta(days=query.period_days)
        sales_statement = (
            select(
                OrderItem.product_id.label("product_id"),
                func.count(func.distinct(OrderItem.order_id)).label("order_count"),
                func.sum(OrderItem.quantity).label("units_sold"),
            )
            .join(Order, Order.id == OrderItem.order_id)
            .where(
                Order.created_date >= period_start,
                Order.status.not_in(("cancelled", "pending_payment")),
            )
        )
        if query.store_id is not None:
            sales_statement = sales_statement.where(
                func.coalesce(Order.fulfilling_store_id, Order.pickup_point_id) == query.store_id,
            )
        sales = sales_statement.group_by(OrderItem.product_id).subquery()
        statement = (
            select(Product, Category)
            .outerjoin(Category, Product.category_id == Category.id)
            .outerjoin(sales, sales.c.product_id == Product.id)
            .where(
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
            )
        )
        if category_ids is not None:
            statement = statement.where(Product.category_id.in_(category_ids))
        if query.in_stock:
            statement = statement.where(self._in_stock(query.store_id))
        return self._store_assortment(statement, query.store_id).order_by(
            func.coalesce(sales.c.order_count, 0).desc(),
            func.coalesce(sales.c.units_sold, 0).desc(),
            Product.name.asc(),
        )

    def _discounted_statement(self, *, query: ProductDiscountedQueryParams, category_ids: set[int] | None):
        price, old_price = self._store_prices(query.store_id)
        statement = (
            select(Product, Category)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
                old_price.is_not(None),
                old_price > price,
            )
        )
        if category_ids is not None:
            statement = statement.where(Product.category_id.in_(category_ids))
        if query.in_stock:
            statement = statement.where(self._in_stock(query.store_id))
        return self._store_assortment(statement, query.store_id)

    def _new_statement(
        self,
        *,
        query: ProductNewQueryParams,
        category_ids: set[int] | None,
        created_from: datetime,
    ):
        statement = (
            select(Product, Category)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
                Product.created_date >= created_from,
            )
        )
        if category_ids is not None:
            statement = statement.where(Product.category_id.in_(category_ids))
        if query.in_stock:
            statement = statement.where(self._in_stock(query.store_id))
        return self._store_assortment(statement, query.store_id)

    def _apply_discounted_sort(self, statement, *, query: ProductDiscountedQueryParams):
        price, old_price = self._store_prices(query.store_id)
        match query.sort:
            case "price_asc":
                return statement.order_by(price.asc(), Product.name.asc())
            case "price_desc":
                return statement.order_by(price.desc(), Product.name.asc())
            case "newest":
                return statement.order_by(desc(Product.created_date), Product.name.asc())
            case "discount_desc" | _:
                return statement.order_by(
                    ((old_price - price) / old_price).desc(),
                    Product.name.asc(),
                )

    async def get_active_list(
        self,
        *,
        session: AsyncSession,
        query: ProductListQueryParams,
        category_ids: set[int] | None = None,
    ) -> list[ProductShortResponse]:
        statement = (
            self._apply_sort(self._base_statement(query=query, category_ids=category_ids), sort=query.sort, store_id=query.store_id)
            .limit(query.limit)
            .offset(query.offset)
        )
        result = await session.execute(statement)
        return [
            self._build_product_response(product=product, category=category)
            for product, category in result.all()
        ]

    async def count_active(
        self,
        *,
        session: AsyncSession,
        query: ProductListQueryParams,
        category_ids: set[int] | None = None,
    ) -> int:
        products_subquery = self._base_statement(query=query, category_ids=category_ids).subquery()
        result = await session.execute(select(func.count()).select_from(products_subquery))
        return int(result.scalar_one())

    async def search_active(
        self,
        *,
        session: AsyncSession,
        query: ProductSearchQueryParams,
        category_ids: set[int] | None = None,
    ) -> list[ProductShortResponse]:
        statement = (
            self._apply_search_sort(self._search_statement(query=query, category_ids=category_ids), query=query)
            .limit(query.limit)
            .offset(query.offset)
        )
        result = await session.execute(statement)
        return [
            self._build_product_response(product=product, category=category)
            for product, category in result.all()
        ]

    async def get_search_summary(
        self,
        *,
        session: AsyncSession,
        query: ProductSearchQueryParams,
        category_ids: set[int] | None = None,
    ) -> tuple[int, dict[int, int], Decimal]:
        # Count every switchable category with the current filters. Keep the price
        # control's range independent of the current page and its own selection.
        price, _ = self._store_prices(query.store_id)
        matches = self._search_statement(
            query=query.model_copy(update={"min_price": None, "max_price": None}),
            category_ids=None,
        ).with_only_columns(Product.category_id, Category.parent_id, price.label("price")).subquery()
        count = func.count()
        if query.min_price is not None:
            count = count.filter(matches.c.price >= query.min_price)
        if query.max_price is not None:
            count = count.filter(matches.c.price <= query.max_price)
        rows = (await session.execute(
            select(matches.c.category_id, matches.c.parent_id, count, func.max(matches.c.price))
            .group_by(matches.c.category_id, matches.c.parent_id),
        )).all()

        parents = {}
        if any(parent_id is not None for _, parent_id, _, _ in rows):
            parents = dict((await session.execute(
                select(Category.id, Category.parent_id).where(
                    Category.parent_id.is_not(None), Category.is_active.is_(True), Category.is_deleted.is_(False),
                ),
            )).all())
        total = 0
        counts: dict[int, int] = {}
        maximum = Decimal("0.00")
        for category_id, _, quantity, high in rows:
            if category_ids is None or category_id in category_ids:
                total += quantity
                maximum = max(maximum, high or Decimal("0.00"))
            seen = set()
            while quantity and category_id is not None and category_id not in seen:
                seen.add(category_id)
                counts[category_id] = counts.get(category_id, 0) + quantity
                category_id = parents.get(category_id)
        return total, counts, maximum

    async def get_popular_active(
        self,
        *,
        session: AsyncSession,
        query: ProductPopularQueryParams,
        category_ids: set[int] | None = None,
    ) -> list[ProductShortResponse]:
        result = await session.execute(
            self._popular_statement(query=query, category_ids=category_ids)
            .limit(query.limit),
        )
        return [
            self._build_product_response(product=product, category=category)
            for product, category in result.all()
        ]

    async def get_discounted_active(
        self,
        *,
        session: AsyncSession,
        query: ProductDiscountedQueryParams,
        category_ids: set[int] | None = None,
    ) -> list[ProductShortResponse]:
        statement = (
            self._apply_discounted_sort(
                self._discounted_statement(query=query, category_ids=category_ids),
                query=query,
            )
            .limit(query.limit)
            .offset(query.offset)
        )
        result = await session.execute(statement)
        return [
            self._build_product_response(product=product, category=category)
            for product, category in result.all()
        ]

    async def count_discounted_active(
        self,
        *,
        session: AsyncSession,
        query: ProductDiscountedQueryParams,
        category_ids: set[int] | None = None,
    ) -> int:
        products_subquery = self._discounted_statement(query=query, category_ids=category_ids).subquery()
        result = await session.execute(select(func.count()).select_from(products_subquery))
        return int(result.scalar_one())

    async def get_discounted_products(
        self,
        *,
        session: AsyncSession,
        query: DiscountProductsQueryParams,
    ) -> list[ProductShortResponse]:
        statement = (
            self._apply_discounted_sort(
                self._discount_products_statement(query=query),
                query=query,
            )
            .limit(query.limit)
            .offset(query.offset)
        )
        result = await session.execute(statement)
        return [
            self._build_product_response(product=product, category=category)
            for product, category in result.all()
        ]

    async def count_discounted_products(
        self,
        *,
        session: AsyncSession,
        query: DiscountProductsQueryParams,
    ) -> int:
        products_subquery = self._discount_products_statement(query=query).subquery()
        result = await session.execute(select(func.count()).select_from(products_subquery))
        return int(result.scalar_one())

    def _discount_products_statement(self, *, query: DiscountProductsQueryParams):
        price, old_price = self._store_prices(query.store_id)
        now = datetime.now(settings.tz)
        active_discount_exists = (
            select(Discount.id)
            .where(
                *DiscountRepository.active_conditions(now),
                or_(
                    Discount.type == "cart",
                    Discount.applicable_product_id == Product.id,
                    Discount.applicable_category_id == Product.category_id,
                    exists().where(
                        DiscountProduct.discount_id == Discount.id,
                        DiscountProduct.product_id == Product.id,
                    ).correlate(Discount, Product),
                    exists().where(
                        DiscountCategory.discount_id == Discount.id,
                        DiscountCategory.category_id == Product.category_id,
                    ).correlate(Discount, Product),
                ),
            )
            .exists()
        )
        statement = (
            select(Product, Category)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
                old_price.is_not(None),
                old_price > price,
                active_discount_exists,
            )
        )
        if query.category_id is not None:
            statement = statement.where(Product.category_id == query.category_id)
        if query.in_stock:
            statement = statement.where(self._in_stock(query.store_id))
        return self._store_assortment(statement, query.store_id)

    async def get_new_active(
        self,
        *,
        session: AsyncSession,
        query: ProductNewQueryParams,
        created_from: datetime,
        category_ids: set[int] | None = None,
    ) -> list[ProductShortResponse]:
        result = await session.execute(
            self._new_statement(query=query, category_ids=category_ids, created_from=created_from)
            .order_by(desc(Product.created_date), Product.name.asc())
            .limit(query.limit),
        )
        return [
            self._build_product_response(product=product, category=category)
            for product, category in result.all()
        ]

    async def get_by_id(
        self,
        *,
        session: AsyncSession,
        product_id: int,
    ) -> Product | None:
        result = await session.execute(select(Product).where(Product.id == product_id))
        return result.scalar_one_or_none()

    async def get_by_slug(
        self,
        *,
        session: AsyncSession,
        slug: str,
    ) -> Product | None:
        result = await session.execute(select(Product).where(Product.slug == slug))
        return result.scalar_one_or_none()

    async def get_by_sku(
        self,
        *,
        session: AsyncSession,
        sku: str,
    ) -> Product | None:
        result = await session.execute(select(Product).where(Product.article == sku))
        return result.scalar_one_or_none()

    async def get_by_barcode(
        self,
        *,
        session: AsyncSession,
        barcode: str,
    ) -> Product | None:
        result = await session.execute(select(Product).where(Product.barcode == barcode))
        return result.scalar_one_or_none()

    async def create(
        self,
        *,
        session: AsyncSession,
        **data,
    ) -> Product:
        product = Product(**data)
        session.add(product)
        await session.flush()
        await session.refresh(product)
        return product

    async def update(
        self,
        *,
        session: AsyncSession,
        product: Product,
        data: dict,
    ) -> Product:
        for field, value in data.items():
            setattr(product, field, value)
        session.add(product)
        await session.flush()
        await session.refresh(product)
        return product

    async def soft_delete(
        self,
        *,
        session: AsyncSession,
        product: Product,
        deleted_at: datetime,
        deleted_by: int,
    ) -> Product:
        product.is_deleted = True
        product.is_active = False
        product.is_available = False
        product.deleted_at = deleted_at
        product.deleted_by = deleted_by
        session.add(product)
        await session.flush()
        await session.refresh(product)
        return product

    async def update_availability(
        self,
        *,
        session: AsyncSession,
        product: Product,
        is_available: bool,
    ) -> Product:
        product.is_available = is_available
        session.add(product)
        await session.flush()
        await session.refresh(product)
        return product

    async def update_stock(
        self,
        *,
        session: AsyncSession,
        product: Product,
        stock_quantity,
        low_stock_threshold,
        is_available: bool,
    ) -> Product:
        product.stock_quantity = stock_quantity
        product.low_stock_threshold = low_stock_threshold
        product.is_available = is_available
        session.add(product)
        await session.flush()
        await session.refresh(product)
        return product

    async def get_by_ids(
        self,
        *,
        session: AsyncSession,
        product_ids: list[int],
        for_update: bool = False,
    ) -> list[Product]:
        if not product_ids:
            return []
        stmt = select(Product).where(Product.id.in_(product_ids)).order_by(Product.id)
        if for_update:
            stmt = stmt.with_for_update()
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def release_stock(self, *, session: AsyncSession, products_by_id: dict[int, Product], order_items: list) -> list[Product]:
        products: list[Product] = []
        for item in order_items:
            product = products_by_id.get(item.product_id)
            if product is None:
                continue
            product.stock_quantity += item.quantity
            session.add(product)
            products.append(product)
        await session.flush()
        return products

    async def get_active_by_id(
        self,
        *,
        session: AsyncSession,
        product_id: int,
    ) -> ProductDetailResponse | None:
        result = await session.execute(
            select(Product, Category)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(
                Product.id == product_id,
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
            ),
        )
        row = result.one_or_none()
        if row is None:
            return None
        product, category = row
        return self._build_product_detail_response(product=product, category=category)

    async def get_active_by_slug(
        self,
        *,
        session: AsyncSession,
        slug: str,
    ) -> ProductDetailResponse | None:
        result = await session.execute(
            select(Product, Category)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(
                Product.slug == slug,
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
            ),
        )
        row = result.one_or_none()
        if row is None:
            return None
        product, category = row
        return self._build_product_detail_response(product=product, category=category)

    async def get_similar_active(
        self,
        *,
        session: AsyncSession,
        product_id: int,
        category_id: int | None,
        store_id: int | None = None,
        limit: int = 4,
    ) -> list[ProductShortResponse]:
        statement = (
            select(Product, Category)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(
                Product.id != product_id,
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
            )
            .order_by(Product.popularity.desc(), Product.name.asc())
            .limit(limit)
        )
        if store_id is not None:
            statement = statement.where(self._in_stock(store_id))
        if category_id is not None:
            statement = statement.where(Product.category_id == category_id)
        result = await session.execute(statement)
        return [
            self._build_product_response(product=product, category=category)
            for product, category in result.all()
        ]

    async def get_similar_by_category(
        self,
        *,
        session: AsyncSession,
        product_id: int,
        category_id: int | None,
        query: ProductSimilarQueryParams,
    ) -> list[ProductShortResponse]:
        statement = (
            select(Product, Category)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(
                Product.id != product_id,
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
            )
            .order_by(Product.popularity.desc(), desc(Product.created_date), Product.name.asc())
            .limit(query.limit)
        )
        if category_id is not None:
            statement = statement.where(Product.category_id == category_id)
        if query.in_stock:
            statement = statement.where(self._in_stock(query.store_id))
        else:
            statement = self._store_assortment(statement, query.store_id)
        result = await session.execute(statement)
        return [
            self._build_product_response(product=product, category=category)
            for product, category in result.all()
        ]

    async def count_active_by_category_id(self, *, session: AsyncSession, category_id: int) -> int:
        paths = active_category_paths(Category.id == category_id)
        statement = select(func.count(Product.id)).where(
            Product.category_id.in_(select(paths.c.category_id)),
            Product.is_active.is_(True), Product.is_deleted.is_(False),
        )
        store_id = session.info.get("store_id")
        statement = statement.where(self._in_stock(store_id))
        result = await session.execute(statement)
        return int(result.scalar_one())

    async def counts_by_category(self, *, session: AsyncSession, category_ids: list[int]) -> dict[int, int]:
        if not category_ids:
            return {}
        result = await session.execute(
            select(Product.category_id, func.count(Product.id)).where(
                Product.category_id.in_(category_ids),
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
            ).group_by(Product.category_id)
        )
        return dict(result.all())

    async def count_by_category_id(
        self,
        *,
        session: AsyncSession,
        category_id: int,
    ) -> int:
        result = await session.execute(
            select(func.count(Product.id)).where(
                Product.category_id == category_id,
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
            ),
        )
        return int(result.scalar_one())

    async def exists_by_category_id(
        self,
        *,
        session: AsyncSession,
        category_id: int,
    ) -> bool:
        result = await session.execute(
            select(Product.id).where(
                Product.category_id == category_id,
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
            ).limit(1),
        )
        return result.scalar_one_or_none() is not None

    async def count_active_grouped_by_category(self, *, session: AsyncSession) -> dict[int, int]:
        result = await session.execute(
            select(Product.category_id, func.count(Product.id))
            .where(
                Product.category_id.is_not(None),
                Product.is_active.is_(True),
                Product.is_deleted.is_(False),
                Product.is_available.is_(True),
                Product.stock_quantity > 0,
            )
            .group_by(Product.category_id),
        )
        return {
            int(category_id): int(products_count)
            for category_id, products_count in result.all()
        }

    def _build_product_response(self, *, product: Product, category: Category | None) -> ProductShortResponse:
        product_category = None
        if category is not None:
            product_category = ProductCategoryShortResponse(
                id=category.id,
                name=category.name,
                slug=category.slug,
            )
        return ProductShortResponse(
            id=product.id,
            name=product.name,
            slug=product.slug,
            article=product.article,
            preview_image_url=product.preview_image_url,
            price=product.price,
            old_price=product.old_price,
            discount_percent=calculate_discount_percent(price=product.price, old_price=product.old_price),
            unit=product.unit,
            product_type=product.product_type,
            min_quantity=product.min_quantity,
            quantity_step=product.quantity_step,
            is_halal=bool(getattr(product, "is_halal", False)),
            is_available=product.is_available and product.stock_quantity > 0,
            stock_display=build_stock_display(
                is_available=product.is_available,
                stock_quantity=product.stock_quantity,
                unit=product.unit,
            ),
            category=product_category,
            created_at=product.created_date,
        )

    def _build_admin_product_response(
        self,
        *,
        product: Product,
        category: Category | None,
        total_views: int | None = None,
    ) -> AdminProductListItemResponse:
        product_category = None
        if category is not None:
            product_category = AdminProductCategoryResponse(
                id=category.id,
                name=category.name,
            )
        return AdminProductListItemResponse(
            id=product.id,
            preview_image_url=product.preview_image_url,
            total_views=total_views,
            name=product.name,
            slug=product.slug,
            sku=product.article,
            barcode=product.barcode,
            category=product_category,
            price=product.price,
            unit=product.unit,
            product_type=product.product_type,
            stock_quantity=product.stock_quantity,
            low_stock_threshold=product.low_stock_threshold,
            is_halal=bool(getattr(product, "is_halal", False)),
            is_active=product.is_active,
            is_available=product.is_available,
            sync_status=product.sync_status,
            external_1c_id=product.external_1c_id,
        )

    def _build_product_detail_response(self, *, product: Product, category: Category | None) -> ProductDetailResponse:
        product_category = None
        if category is not None:
            product_category = ProductCategoryShortResponse(
                id=category.id,
                name=category.name,
                slug=category.slug,
            )
        seo = None
        if product.meta_title is not None or product.meta_description is not None:
            seo = ProductSeoResponse(
                meta_title=product.meta_title,
                meta_description=product.meta_description,
            )
        return ProductDetailResponse(
            id=product.id,
            name=product.name,
            slug=product.slug,
            article=product.article,
            description=product.description,
            food_info=getattr(product, "food_info", None),
            category=product_category,
            price=product.price,
            old_price=product.old_price,
            discount_percent=calculate_discount_percent(price=product.price, old_price=product.old_price),
            unit=product.unit,
            product_type=product.product_type,
            quantity_step=product.quantity_step,
            min_quantity=product.min_quantity,
            is_halal=bool(getattr(product, "is_halal", False)),
            is_available=product.is_available and product.stock_quantity > 0,
            stock_quantity=product.stock_quantity,
            stock_display=build_detailed_stock_display(
                is_available=product.is_available,
                stock_quantity=product.stock_quantity,
                unit=product.unit,
            ),
            images=[],
            seo=seo,
        )
