from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from source.db.models.product_review import ProductReview
from source.db.models.user import User


class ProductReviewRepository:
    async def get_all(
        self,
        *,
        session: AsyncSession,
        page: int,
        limit: int,
        product_id: int | None = None,
        is_approved: bool | None = None,
    ) -> tuple[list[ProductReview], int, float]:
        conditions = []
        if product_id is not None:
            conditions.append(ProductReview.product_id == product_id)
        if is_approved is not None:
            conditions.append(ProductReview.is_approved.is_(is_approved))
        stats = await session.execute(
            select(func.count(ProductReview.id), func.avg(ProductReview.rating)).where(*conditions)
        )
        total, average = stats.one()
        stmt = (
            select(ProductReview)
            .options(joinedload(ProductReview.user))
            .where(*conditions)
            .order_by(desc(ProductReview.created_date), desc(ProductReview.id))
            .offset((page - 1) * limit)
            .limit(limit)
        )
        result = await session.execute(stmt)
        return list(result.scalars().all()), total, round(float(average), 1) if total else 5.0

    async def get_by_id(self, *, session: AsyncSession, review_id: int) -> ProductReview | None:
        stmt = (
            select(ProductReview)
            .options(joinedload(ProductReview.user))
            .where(ProductReview.id == review_id)
        )
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def create(self, *, session: AsyncSession, **kwargs) -> ProductReview:
        review = ProductReview(**kwargs)
        # Serialize retries even when there is no previous review row to lock.
        await session.execute(select(User.id).where(User.id == review.user_id).with_for_update())
        existing = await session.scalar(
            select(ProductReview)
            .where(
                ProductReview.user_id == review.user_id,
                ProductReview.product_id == review.product_id,
                ProductReview.rating == review.rating,
                ProductReview.text == review.text,
                ProductReview.pros == review.pros,
                ProductReview.cons == review.cons,
                ProductReview.image_url == review.image_url,
            )
            .order_by(ProductReview.id.desc())
            .limit(1)
        )
        if existing is not None:
            return existing

        session.add(review)
        await session.flush()
        await session.refresh(review)
        return review

    async def update(self, *, session: AsyncSession, review: ProductReview, **kwargs) -> ProductReview:
        for key, value in kwargs.items():
            if value is not None:
                setattr(review, key, value)
        session.add(review)
        await session.flush()
        await session.refresh(review)
        return review
