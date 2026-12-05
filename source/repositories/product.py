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
from source.schemas.pydantic.admin_product import (
    AdminProductCategoryResponse,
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
from source.utils.product import build_detailed_stock_display, build_stock_display, calculate_discount_percent


class ProductRepository:
    def _store_prices(self, store_id: int | None):
        if store_id is None:
            return Product.price, Product.old_price
        stock_price = select(ProductStock.price).where(
            ProductStock.product_id == Product.id,
            ProductStock.pickup_point_id == store_id,
        ).correlate(Product).scalar_subquery()
        stock_old_price = select(ProductStock.old_price).where(
            ProductStock.product_id == Product.id,
            ProductStock.pickup_point_id == store_id,
        ).correlate(Product).scalar_subquery()
        return func.coalesce(stock_price, Product.price), case(
            (stock_price.is_not(None), stock_old_price), else_=Product.old_price,
        )

    def _store_assortment(self, statement, store_id: int | None):
        if store_id is None:
            return statement
        return statement.where(exists(select(ProductStock.id).where(
            ProductStock.product_id == Product.id,
            ProductStock.pickup_point_id == store_id,
        )))

    def _admin_statement(self, *, query: AdminProductListQueryParams):
        statement = (
            select(Product, Category)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(Product.is_deleted.is_(False))
        )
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
            search_pattern = f"%{query.q}%"
            statement = statement.where(
                or_(
                    Product.name.ilike(search_pattern),
                    Product.article.ilike(search_pattern),
                    Product.barcode.ilike(search_pattern),
                    Product.external_1c_id.ilike(search_pattern),
                ),
            )
        return statement

    def _apply_admin_sort(self, statement, *, sort: str):
        match sort:
            case "name_asc":
                return statement.order_by(Product.name.asc(), Product.id.asc())
            case "price_asc":
                return statement.order_by(Product.price.asc(), Product.name.asc())
            case "stock_asc":
                return statement.order_by(Product.stock_quantity.asc(), Product.name.asc())
            case "newest" | _:
                return statement.order_by(desc(Product.created_date), Product.id.desc())

    async def admin_get_list(
        self,
        *,
        session: AsyncSession,
        query: AdminProductListQueryParams,
    ) -> list[AdminProductListItemResponse]:
        result = await session.execute(
            self._apply_admin_sort(self._admin_statement(query=query), sort=query.sort)
            .limit(query.limit)
            .offset(query.offset),
        )
        return [
            self._build_admin_product_response(product=product, category=category)
            for product, category in result.all()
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
        for product in products:
            await session.refresh(product)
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
        for product in products:
            await session.refresh(product)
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

    async def get_facets(
        self,
        *,
        session: AsyncSession,
        category_ids: set[int] | None = None,
        store_id: int | None = None,
    ) -> ProductFacetsResponse:
        price, old_price = self._store_prices(store_id)
        statement = select(
            func.count(case(((old_price.is_not(None)) & (old_price > price), 1))).label("discount_count"),
            func.count(case((Product.is_halal.is_(True), 1))).label("halal_count"),
            func.coalesce(func.min(price), Decimal("0.00")).label("min_price"),
            func.coalesce(func.max(price), Decimal("0.00")).label("max_price"),
            func.count(Product.id).label("total_count"),
        ).where(
            Product.is_active.is_(True),
            Product.is_deleted.is_(False),
        )
        if store_id is None:
            statement = statement.where(Product.is_available.is_(True), Product.stock_quantity > 0)
        if category_ids is not None:
            statement = statement.where(Product.category_id.in_(category_ids))

        if store_id is not None:
            store_has_stock = exists(
                select(ProductStock.id).where(
                    ProductStock.product_id == Product.id,
                    ProductStock.pickup_point_id == store_id,
                    ProductStock.stock_quantity > 0,
                ),
            )
            statement = statement.where(store_has_stock)

        statement = self._store_assortment(statement, store_id)
        result = (await session.execute(statement)).one()
        discount_count = int(result.discount_count or 0)
        halal_count = int(result.halal_count or 0)
        total_count = int(result.total_count or 0)
        min_price = Decimal(str(result.min_price or "0.00"))
        max_price = Decimal(str(result.max_price or "0.00"))

        return ProductFacetsResponse(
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
        if query.store_id is not None and query.in_stock is not None:
            store_has_stock = exists(
                select(ProductStock.id).where(
                    ProductStock.product_id == Product.id,
                    ProductStock.pickup_point_id == query.store_id,
                    ProductStock.stock_quantity > 0,
                ),
            )
            statement = statement.where(store_has_stock if query.in_stock else ~store_has_stock)
        elif query.in_stock is True:
            statement = statement.where(
                Product.is_available.is_(True),
                Product.stock_quantity > 0,
            )
        elif query.in_stock is False:
            statement = statement.where(
                (Product.is_available.is_(False)) | (Product.stock_quantity <= 0),
            )
        if query.min_price is not None:
            statement = statement.where(price >= query.min_price)
        if query.max_price is not None:
            statement = statement.where(price <= query.max_price)
        if query.has_discount is True:
            statement = statement.where(
                old_price.is_not(None),
                old_price > price,
            )
        elif query.has_discount is False:
            statement = statement.where(
                (old_price.is_(None)) | (old_price <= price),
            )
        if query.product_type is not None:
            statement = statement.where(Product.product_type == query.product_type)
        if query.tag is not None:
            tag_val = query.tag.strip()
            if tag_val.lower() in ("halal", "халяль"):
                statement = statement.where(
                    (Product.is_halal.is_(True))
                    | Product.name.ilike(f"%{tag_val}%")
                    | Product.description.ilike(f"%{tag_val}%")
                    | Product.search_keywords.ilike(f"%{tag_val}%")
                )
            else:
                statement = statement.where(
                    Product.name.ilike(f"%{tag_val}%")
                    | Product.description.ilike(f"%{tag_val}%")
                    | Product.search_keywords.ilike(f"%{tag_val}%")
                )
        if query.article is not None:
            article_val = query.article.strip()
            clean_val = re.sub(r"^(арт|art)\.?\s*[:\-]?\s*", "", article_val, flags=re.IGNORECASE).strip()
            article_filters = [Product.article.ilike(f"%{article_val}%")]
            if clean_val and clean_val != article_val:
                article_filters.append(Product.article.ilike(f"%{clean_val}%"))
            if clean_val.isdigit():
                article_filters.append(Product.id == int(clean_val))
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
        search_pattern = f"%{query.q}%"
        clean_q = re.sub(r"^(арт|art)\.?\s*[:\-]?\s*", "", query.q, flags=re.IGNORECASE).strip()
        search_conditions = [
            Product.name.ilike(search_pattern),
            Product.description.ilike(search_pattern),
            Product.article.ilike(search_pattern),
            Product.barcode.ilike(search_pattern),
            Product.search_keywords.ilike(search_pattern),
        ]
        if clean_q and clean_q != query.q:
            search_conditions.append(Product.article.ilike(f"%{clean_q}%"))
        if clean_q.isdigit():
            search_conditions.append(Product.id == int(clean_q))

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
            art_filters = [Product.article.ilike(f"%{article_val}%")]
            if clean_art and clean_art != article_val:
                art_filters.append(Product.article.ilike(f"%{clean_art}%"))
            if clean_art.isdigit():
                art_filters.append(Product.id == int(clean_art))
            statement = statement.where(or_(*art_filters))
        if query.store_id is not None and query.in_stock is not None:
            store_has_stock = exists(
                select(ProductStock.id).where(
                    ProductStock.product_id == Product.id,
                    ProductStock.pickup_point_id == query.store_id,
                    ProductStock.stock_quantity > 0,
                ),
            )
            statement = statement.where(store_has_stock if query.in_stock else ~store_has_stock)
        elif query.in_stock is True:
            statement = statement.where(
                Product.is_available.is_(True),
                Product.stock_quantity > 0,
            )
        elif query.in_stock is False:
            statement = statement.where(
                (Product.is_available.is_(False)) | (Product.stock_quantity <= 0),
            )
        if query.has_discount is True:
            statement = statement.where(
                old_price.is_not(None),
                old_price > price,
            )
        elif query.has_discount is False:
            statement = statement.where(
                (old_price.is_(None)) | (old_price <= price),
            )
        if query.min_price is not None:
            statement = statement.where(price >= query.min_price)
        if query.max_price is not None:
            statement = statement.where(price <= query.max_price)
        if query.product_type is not None:
            statement = statement.where(Product.product_type == query.product_type)
        if query.tag is not None:
            tag_val = query.tag.strip()
            if tag_val.lower() in ("halal", "халяль"):
                statement = statement.where(
                    (Product.is_halal.is_(True))
                    | Product.name.ilike(f"%{tag_val}%")
                    | Product.description.ilike(f"%{tag_val}%")
                    | Product.search_keywords.ilike(f"%{tag_val}%")
                )
            else:
                statement = statement.where(
                    Product.name.ilike(f"%{tag_val}%")
                    | Product.description.ilike(f"%{tag_val}%")
                    | Product.search_keywords.ilike(f"%{tag_val}%")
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
            case "relevance" | _:
                clean_q = re.sub(r"^(арт|art)\.?\s*[:\-]?\s*", "", query.q, flags=re.IGNORECASE).strip()
                relevance_cases = [
                    (Product.article == query.q, 0),
                ]
                if clean_q and clean_q != query.q:
                    relevance_cases.append((Product.article == clean_q, 0))
                if clean_q.isdigit():
                    relevance_cases.append((Product.id == int(clean_q), 0))
                relevance_cases.extend([
                    (Product.article.ilike(f"{query.q}%"), 1),
                    (Product.name.ilike(f"%{query.q}%"), 2),
                    (Product.search_keywords.ilike(f"%{query.q}%"), 3),
                    (Product.description.ilike(f"%{query.q}%"), 4),
                ])
                return statement.order_by(
                    case(*relevance_cases, else_=5),
                    Product.popularity.desc(),
                    Product.name.asc(),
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
        if query.store_id is not None and query.in_stock:
            statement = statement.where(
                exists(
                    select(ProductStock.id).where(
                        ProductStock.product_id == Product.id,
                        ProductStock.pickup_point_id == query.store_id,
                        ProductStock.stock_quantity > 0,
                    ),
                ),
            )
        elif query.in_stock:
            statement = statement.where(
                Product.is_available.is_(True),
                Product.stock_quantity > 0,
            )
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
        if query.store_id is not None:
            statement = self._store_assortment(statement, query.store_id)
            if query.in_stock:
                statement = statement.where(exists(select(ProductStock.id).where(
                    ProductStock.product_id == Product.id,
                    ProductStock.pickup_point_id == query.store_id,
                    ProductStock.stock_quantity > 0,
                )))
        elif query.in_stock:
            statement = statement.where(
                Product.is_available.is_(True),
                Product.stock_quantity > 0,
            )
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
        if query.store_id is not None and query.in_stock:
            statement = statement.where(
                exists(
                    select(ProductStock.id).where(
                        ProductStock.product_id == Product.id,
                        ProductStock.pickup_point_id == query.store_id,
                        ProductStock.stock_quantity > 0,
                    ),
                ),
            )
        elif query.in_stock:
            statement = statement.where(
                Product.is_available.is_(True),
                Product.stock_quantity > 0,
            )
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

    async def count_search_active(
        self,
        *,
        session: AsyncSession,
        query: ProductSearchQueryParams,
        category_ids: set[int] | None = None,
    ) -> int:
        products_subquery = self._search_statement(query=query, category_ids=category_ids).subquery()
        result = await session.execute(select(func.count()).select_from(products_subquery))
        return int(result.scalar_one())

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
                Discount.is_active.is_(True),
                Discount.is_deleted.is_(False),
                or_(Discount.starts_at.is_(None), Discount.starts_at <= now),
                or_(Discount.ends_at.is_(None), Discount.ends_at >= now),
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
        if query.store_id is not None and query.in_stock:
            statement = statement.where(
                exists(
                    select(ProductStock.id).where(
                        ProductStock.product_id == Product.id,
                        ProductStock.pickup_point_id == query.store_id,
                        ProductStock.stock_quantity > 0,
                    ),
                ),
            )
        elif query.in_stock:
            statement = statement.where(Product.is_available.is_(True), Product.stock_quantity > 0)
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
        if query.store_id is not None:
            statement = self._store_assortment(statement, query.store_id)
            if query.in_stock:
                statement = statement.where(exists(select(ProductStock.id).where(
                    ProductStock.product_id == Product.id,
                    ProductStock.pickup_point_id == query.store_id,
                    ProductStock.stock_quantity > 0,
                )))
        elif query.in_stock:
            statement = statement.where(
                Product.is_available.is_(True),
                Product.stock_quantity > 0,
            )
        result = await session.execute(statement)
        return [
            self._build_product_response(product=product, category=category)
            for product, category in result.all()
        ]

    async def count_active_by_category_id(self, *, session: AsyncSession, category_id: int) -> int:
        statement = select(func.count(Product.id)).where(
            Product.category_id == category_id,
            Product.is_active.is_(True), Product.is_deleted.is_(False),
        )
        store_id = session.info.get("store_id")
        if store_id is None:
            statement = statement.where(Product.is_available.is_(True), Product.stock_quantity > 0)
        else:
            statement = statement.where(exists(select(ProductStock.id).where(
                ProductStock.product_id == Product.id, ProductStock.pickup_point_id == store_id,
                ProductStock.stock_quantity > 0,
            )))
        result = await session.execute(statement)
        return int(result.scalar_one())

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
            is_available=product.is_available,
            stock_display=build_stock_display(
                is_available=product.is_available,
                stock_quantity=product.stock_quantity,
            ),
            category=product_category,
            created_at=product.created_date,
        )

    def _build_admin_product_response(
        self,
        *,
        product: Product,
        category: Category | None,
    ) -> AdminProductListItemResponse:
        product_category = None
        if category is not None:
            product_category = AdminProductCategoryResponse(
                id=category.id,
                name=category.name,
            )
        return AdminProductListItemResponse(
            id=product.id,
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
            category=product_category,
            price=product.price,
            old_price=product.old_price,
            discount_percent=calculate_discount_percent(price=product.price, old_price=product.old_price),
            unit=product.unit,
            product_type=product.product_type,
            quantity_step=product.quantity_step,
            min_quantity=product.min_quantity,
            is_halal=bool(getattr(product, "is_halal", False)),
            is_available=product.is_available,
            stock_quantity=product.stock_quantity,
            stock_display=build_detailed_stock_display(
                is_available=product.is_available,
                stock_quantity=product.stock_quantity,
                unit=product.unit,
            ),
            images=[],
            seo=seo,
        )
