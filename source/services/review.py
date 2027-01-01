from sqlalchemy.ext.asyncio import AsyncSession

from source.common.commiter import Commiter
from source.db.models.user import User
from source.repositories.product import ProductRepository
from source.repositories.product_review import ProductReviewRepository
from source.schemas.pydantic.review import (
    AdminReviewListResponse,
    AdminReviewResponse,
    ReviewCreateRequest,
    ReviewListResponse,
    ReviewResponse,
)


def mask_user_name(name: str | None) -> str:
    if not name or not name.strip():
        return "Покупатель"
    parts = name.strip().split()
    if len(parts) >= 2:
        return f"{parts[0]} {parts[1][0]}."
    first = parts[0]
    if len(first) > 2:
        return f"{first[:2]}***"
    return first


def _review_author(user: User | None) -> str:
    if getattr(user, "is_deleted", False):
        return "Удалённый аккаунт"
    return mask_user_name(user.name if user else None)


class ReviewService:
    async def get_product_reviews(
        self,
        *,
        session: AsyncSession,
        review_repository: ProductReviewRepository,
        product_id: int,
        page: int = 1,
        limit: int = 20,
    ) -> ReviewListResponse:
        return await self.get_all_reviews(
            session=session, review_repository=review_repository, product_id=product_id,
            is_approved=True, page=page, limit=limit,
        )

    async def get_all_reviews(
        self,
        *,
        session: AsyncSession,
        review_repository: ProductReviewRepository,
        is_approved: bool | None = None,
        page: int = 1,
        limit: int = 20,
        product_id: int | None = None,
        q: str | None = None,
        review_id: int | None = None,
    ) -> ReviewListResponse:
        reviews, total, average = await review_repository.get_all(
            session=session, is_approved=is_approved, product_id=product_id,
            page=page, limit=limit, q=q, review_id=review_id,
        )
        admin_list = product_id is None
        items = []
        for r in reviews:
            fields = dict(
                id=r.id,
                product_id=r.product_id,
                user_id=r.user_id,
                user_name=_review_author(r.user),
                rating=r.rating,
                text=r.text,
                pros=r.pros,
                cons=r.cons,
                image_url=r.image_url,
                is_approved=r.is_approved,
                created_date=r.created_date,
            )
            if admin_list:
                review = AdminReviewResponse(
                    **fields,
                    product_name=r.product.name,
                    product_article=r.product.article,
                    product_image_url=r.product.preview_image_url,
                )
            else:
                review = ReviewResponse(**fields)
            items.append(review)
        response = AdminReviewListResponse if admin_list else ReviewListResponse
        return response(
            items=items, total=total, average_rating=average,
            page=page, limit=limit, pages=(total + limit - 1) // limit,
        )

    async def create_review(
        self,
        *,
        session: AsyncSession,
        review_repository: ProductReviewRepository,
        product_repository: ProductRepository,
        commiter: Commiter,
        user: User,
        product_id: int,
        data: ReviewCreateRequest,
    ) -> ReviewResponse:
        review = await review_repository.create(
            session=session,
            product_id=product_id,
            user_id=user.id,
            rating=data.rating,
            text=data.text,
            pros=data.pros,
            cons=data.cons,
            image_url=data.image_url,
            is_approved=True,
        )
        await commiter.commit()
        return ReviewResponse(
            id=review.id,
            product_id=review.product_id,
            user_id=review.user_id,
            user_name=user.name,
            rating=review.rating,
            text=review.text,
            pros=review.pros,
            cons=review.cons,
            image_url=review.image_url,
            is_approved=review.is_approved,
            created_date=review.created_date,
        )

    async def moderate_review(
        self,
        *,
        session: AsyncSession,
        review_repository: ProductReviewRepository,
        commiter: Commiter,
        review_id: int,
        is_approved: bool,
    ) -> ReviewResponse | None:
        review = await review_repository.get_by_id(session=session, review_id=review_id)
        if review is None:
            return None
        updated = await review_repository.update(session=session, review=review, is_approved=is_approved)
        await commiter.commit()
        return ReviewResponse(
            id=updated.id,
            product_id=updated.product_id,
            user_id=updated.user_id,
            user_name=_review_author(updated.user),
            rating=updated.rating,
            text=updated.text,
            pros=updated.pros,
            cons=updated.cons,
            image_url=updated.image_url,
            is_approved=updated.is_approved,
            created_date=updated.created_date,
        )
