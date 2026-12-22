from datetime import date

from sqlalchemy import and_, distinct, func, literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from source.db.models.product import Product
from source.db.models.product_view import ProductView
from source.schemas.pydantic.product_view import ProductViewStats


class ProductViewRepository:
    async def track(self, *, session: AsyncSession, product_id: int, today: date, visitor_key: str) -> bool:
        active_product = select(Product.id, literal(today), literal(visitor_key)).where(
            Product.id == product_id, Product.is_active.is_(True), Product.is_deleted.is_(False),
        )
        statement = insert(ProductView).from_select(
            ["product_id", "view_date", "visitor_key"], active_product,
        ).on_conflict_do_update(
            index_elements=[ProductView.product_id, ProductView.view_date, ProductView.visitor_key],
            set_={"view_count": ProductView.view_count + 1},
        ).returning(ProductView.product_id)
        return await session.scalar(statement) is not None

    async def stats(
        self, *, session: AsyncSession, product_id: int, date_from: date | None, date_to: date,
    ) -> ProductViewStats | None:
        match = and_(ProductView.product_id == Product.id, ProductView.view_date <= date_to)
        if date_from is not None:
            match = and_(match, ProductView.view_date >= date_from)
        row = (await session.execute(
            select(
                func.coalesce(func.sum(ProductView.view_count), 0),
                func.count(distinct(ProductView.visitor_key)),
            )
            .select_from(Product)
            .outerjoin(ProductView, match)
            .where(Product.id == product_id, Product.is_deleted.is_(False))
            .group_by(Product.id)
        )).one_or_none()
        if row is None:
            return None
        return ProductViewStats(date_from=date_from, date_to=date_to, total_views=row[0], unique_visitors=row[1])
