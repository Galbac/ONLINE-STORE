from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from source.db.models.category import Category
from source.db.models.favorite import Favorite
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.repositories.product import ProductRepository
from source.schemas.pydantic.favorite import FavoriteIndexItem, FavoriteProductResponse, FavoritesQueryParams
from source.schemas.pydantic.product import ProductCategoryShortResponse
from source.utils.product import build_stock_display, calculate_discount_percent


def favorite_prices(store_id, product_id):
    price, _, _ = ProductRepository.branch_prices()
    return select(price.label("sale")).select_from(Product).outerjoin(ProductStock, (
        (ProductStock.product_id == Product.id) & (ProductStock.pickup_point_id == store_id)
    )).where(Product.id == product_id)


class FavoriteRepository:
    async def clear(self, *, session: AsyncSession, user_id: int) -> None:
        await session.execute(delete(Favorite).where(
            Favorite.user_id == user_id, Favorite.store_id == session.info.get("store_id"),
        ))

    async def get_by_user_and_product(
        self,
        *,
        session: AsyncSession,
        user_id: int,
        product_id: int,
    ) -> Favorite | None:
        result = await session.execute(
            select(Favorite).where(
                Favorite.user_id == user_id,
                Favorite.product_id == product_id,
                Favorite.store_id == session.info.get("store_id"),
            ),
        )
        return result.scalar_one_or_none()

    async def exists(
        self,
        *,
        session: AsyncSession,
        user_id: int,
        product_id: int,
    ) -> bool:
        result = await session.execute(
            select(Favorite.id).where(
                Favorite.user_id == user_id,
                Favorite.product_id == product_id,
                Favorite.store_id == session.info.get("store_id"),
            ),
        )
        return result.scalar_one_or_none() is not None

    async def create(
        self,
        *,
        session: AsyncSession,
        user_id: int,
        product_id: int,
    ) -> Favorite:
        await session.execute(insert(Favorite).values(
            last_push_price=favorite_prices(session.info.get("store_id"), product_id).scalar_subquery(),
            user_id=user_id, product_id=product_id, store_id=session.info.get("store_id"),
        ).on_conflict_do_nothing(index_elements=[Favorite.user_id, Favorite.product_id, Favorite.store_id]))
        return await self.get_by_user_and_product(session=session, user_id=user_id, product_id=product_id)

    async def delete(
        self,
        *,
        session: AsyncSession,
        favorite: Favorite,
    ) -> None:
        await session.delete(favorite)
        await session.flush()

    async def get_index(self, *, session: AsyncSession, user_id: int) -> list[FavoriteIndexItem]:
        statement = (
            select(Product.id, Product.name)
            .join(Favorite, Favorite.product_id == Product.id)
            .where(Favorite.user_id == user_id, Favorite.store_id == session.info.get("store_id"))
            .order_by(Favorite.created_date.desc(), Favorite.id.desc())
        )
        result = await session.execute(statement)
        return [FavoriteIndexItem(id=product_id, name=name) for product_id, name in result]

    async def get_by_user_id(
        self,
        *,
        session: AsyncSession,
        user_id: int,
        query: FavoritesQueryParams,
    ) -> list[FavoriteProductResponse]:
        statement = (
            self._base_statement(user_id=user_id, store_id=session.info.get("store_id"))
            .order_by(Favorite.created_date.desc(), Favorite.id.desc())
            .limit(query.limit)
            .offset(query.offset)
        )
        if query.product_ids:
            statement = statement.where(Favorite.product_id.in_(query.product_ids))
        result = await session.execute(statement)
        return [
            self._build_product_response(product=product, category=category)
            for product, category in result.all()
        ]

    async def count_by_user_id(
        self,
        *,
        session: AsyncSession,
        user_id: int,
    ) -> int:
        subquery = self._base_statement(user_id=user_id, store_id=session.info.get("store_id")).subquery()
        result = await session.execute(select(func.count()).select_from(subquery))
        return int(result.scalar_one())

    def _base_statement(self, *, user_id: int, store_id: int | None):
        return (
            select(Product, Category)
            .join(Favorite, Favorite.product_id == Product.id)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(
                Favorite.user_id == user_id,
                Favorite.store_id == store_id,
            )
        )

    def _build_product_response(self, *, product: Product, category: Category | None) -> FavoriteProductResponse:
        product_category = None
        if category is not None:
            product_category = ProductCategoryShortResponse(id=category.id, name=category.name, slug=category.slug)
        return FavoriteProductResponse(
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
            is_halal=product.is_halal,
            is_available=product.is_available and product.is_active and not product.is_deleted and product.stock_quantity > 0,
            stock_display=build_stock_display(
                is_available=product.is_available and product.is_active and not product.is_deleted,
                stock_quantity=product.stock_quantity,
                unit=product.unit,
            ),
            category=product_category,
            created_at=product.created_date,
        )
