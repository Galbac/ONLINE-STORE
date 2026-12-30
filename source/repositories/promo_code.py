from datetime import datetime, time

from sqlalchemy import delete, desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from source.db.models.category import Category
from source.db.models.promo_code import PromoCode, PromoCodeCategory, PromoCodeProduct, PromoCodeUsage
from source.db.models.product import Product
from source.db.models.store_settings import StoreSettings
from source.schemas.pydantic.promo_code import AdminPromoCodeListQueryParams
from source.utils.search import text_matches


class PromoCodeRepository:
    async def app_coupons(
        self, *, session: AsyncSession, user_id: int, used: bool, page: int, limit: int, coupon_id: int | None = None,
    ) -> tuple[list[PromoCode], int]:
        usage = select(func.count(PromoCodeUsage.id)).where(
            PromoCodeUsage.promo_code_id == PromoCode.id, PromoCodeUsage.status != "cancelled",
        ).correlate(PromoCode)
        mine = usage.where(PromoCodeUsage.user_id == user_id).scalar_subquery()
        enabled = select(StoreSettings.promo_codes_enabled).order_by(StoreSettings.id).limit(1).scalar_subquery()
        query = select(PromoCode).where(
            PromoCode.show_in_app.is_(True), PromoCode.is_deleted.is_(False),
            PromoCode.is_active.is_(True), enabled.is_not(False),
        )
        if coupon_id is not None:
            query = query.where(PromoCode.id == coupon_id)
        if used:
            query = query.where(mine > 0)
        else:
            query = query.where(
                or_(PromoCode.starts_at.is_(None), PromoCode.starts_at <= func.now()),
                or_(PromoCode.ends_at.is_(None), PromoCode.ends_at > func.now()),
                or_(PromoCode.usage_limit.is_(None), usage.scalar_subquery() < PromoCode.usage_limit),
                or_(PromoCode.per_user_usage_limit.is_(None), mine < PromoCode.per_user_usage_limit),
            )
        total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
        query = query.order_by(PromoCode.ends_at.asc().nulls_last(), PromoCode.id.desc())
        items = await session.scalars(query.offset((page - 1) * limit).limit(limit))
        return list(items.all()), total

    async def coupon_names(self, *, session: AsyncSession, product_ids: set[int], category_ids: set[int]):
        async def names(model, ids):
            if not ids:
                return {}
            result = await session.execute(select(model.id, model.name).where(
                model.id.in_(ids), model.is_active.is_(True), model.is_deleted.is_(False),
            ))
            return dict(result.all())
        return await names(Product, product_ids), await names(Category, category_ids)

    async def has_current(self, *, session: AsyncSession) -> bool:
        usages = select(func.count(PromoCodeUsage.id)).where(
            PromoCodeUsage.promo_code_id == PromoCode.id, PromoCodeUsage.status != "cancelled",
        ).correlate(PromoCode).scalar_subquery()
        current = select(PromoCode.id).where(
            PromoCode.is_active.is_(True), PromoCode.is_deleted.is_(False),
            or_(PromoCode.starts_at.is_(None), PromoCode.starts_at <= func.now()),
            or_(PromoCode.ends_at.is_(None), PromoCode.ends_at > func.now()),
            or_(PromoCode.usage_limit.is_(None), usages < PromoCode.usage_limit),
        )
        return bool(await session.scalar(select(current.exists())))

    async def create(
        self,
        *,
        session: AsyncSession,
        **data,
    ) -> PromoCode:
        promo_code = PromoCode(**data)
        session.add(promo_code)
        await session.flush()
        await session.refresh(promo_code)
        return promo_code

    async def update(
        self,
        *,
        session: AsyncSession,
        promo_code: PromoCode,
        data: dict,
    ) -> PromoCode:
        for field, value in data.items():
            setattr(promo_code, field, value)
        session.add(promo_code)
        await session.flush()
        await session.refresh(promo_code)
        return promo_code

    async def soft_delete(
        self,
        *,
        session: AsyncSession,
        promo_code: PromoCode,
        deleted_at: datetime,
        deleted_by: int,
    ) -> PromoCode:
        promo_code.is_deleted = True
        promo_code.is_active = False
        promo_code.deleted_at = deleted_at
        promo_code.deleted_by = deleted_by
        session.add(promo_code)
        await session.flush()
        await session.refresh(promo_code)
        return promo_code

    async def admin_get_list(
        self,
        *,
        session: AsyncSession,
        query: AdminPromoCodeListQueryParams,
    ) -> list[PromoCode]:
        statement = self._admin_statement(query=query)
        result = await session.execute(
            statement.order_by(desc(PromoCode.created_date), desc(PromoCode.id)).limit(query.limit).offset(query.offset),
        )
        return list(result.scalars().all())

    async def admin_count(
        self,
        *,
        session: AsyncSession,
        query: AdminPromoCodeListQueryParams,
    ) -> int:
        subquery = self._admin_statement(query=query).subquery()
        result = await session.execute(select(func.count()).select_from(subquery))
        return int(result.scalar_one())

    async def admin_get_by_id(self, *, session: AsyncSession, promo_code_id: int) -> PromoCode | None:
        result = await session.execute(
            select(PromoCode).where(
                PromoCode.id == promo_code_id,
                PromoCode.is_deleted.is_(False),
            ),
        )
        return result.scalar_one_or_none()

    def _admin_statement(self, *, query: AdminPromoCodeListQueryParams):
        statement = select(PromoCode).where(PromoCode.is_deleted.is_(False))
        if query.q is not None:
            statement = statement.where(
                or_(
                    text_matches(PromoCode.code, query.q),
                    text_matches(PromoCode.name, query.q),
                ),
            )
        if query.is_active is not None:
            statement = statement.where(PromoCode.is_active.is_(query.is_active))
        if query.discount_type is not None:
            statement = statement.where(PromoCode.discount_type == query.discount_type)
        if query.date_from is not None:
            statement = statement.where(PromoCode.created_date >= datetime.combine(query.date_from, time.min))
        if query.date_to is not None:
            statement = statement.where(PromoCode.created_date <= datetime.combine(query.date_to, time.max))
        return statement

    async def get_by_id(
        self, *, session: AsyncSession, promo_code_id: int, for_update: bool = False, check_store_settings: bool = False,
    ) -> PromoCode | None:
        statement = select(PromoCode).where(PromoCode.id == promo_code_id)
        if check_store_settings:
            enabled = select(StoreSettings.promo_codes_enabled).order_by(StoreSettings.id).limit(1).scalar_subquery()
            statement = statement.where(enabled.is_not(False))
        if for_update:
            statement = statement.with_for_update()
        result = await session.execute(statement)
        return result.scalar_one_or_none()

    async def get_by_code(self, *, session: AsyncSession, code: str) -> PromoCode | None:
        result = await session.execute(select(PromoCode).where(PromoCode.code == code))
        return result.scalar_one_or_none()

    async def get_active_by_code(self, *, session: AsyncSession, code: str) -> PromoCode | None:
        result = await session.execute(
            select(PromoCode).where(
                PromoCode.code == code,
                PromoCode.is_active.is_(True),
                PromoCode.is_deleted.is_(False),
            ),
        )
        return result.scalar_one_or_none()


class PromoCodeUsageRepository:
    async def count_by_promo_code_id(self, *, session: AsyncSession, promo_code_id: int) -> int:
        result = await session.execute(
            select(func.count(PromoCodeUsage.id)).where(PromoCodeUsage.promo_code_id == promo_code_id, PromoCodeUsage.status != "cancelled"),
        )
        return int(result.scalar_one())

    async def count_grouped_by_promo_code_ids(
        self,
        *,
        session: AsyncSession,
        promo_code_ids: list[int],
    ) -> dict[int, int]:
        if not promo_code_ids:
            return {}
        result = await session.execute(
            select(PromoCodeUsage.promo_code_id, func.count(PromoCodeUsage.id))
            .where(PromoCodeUsage.promo_code_id.in_(promo_code_ids), PromoCodeUsage.status != "cancelled")
            .group_by(PromoCodeUsage.promo_code_id),
        )
        return {promo_code_id: count for promo_code_id, count in result.all()}

    async def count_by_code(self, *, session: AsyncSession, promo_code_id: int) -> int:
        result = await session.execute(
            select(func.count(PromoCodeUsage.id)).where(PromoCodeUsage.promo_code_id == promo_code_id, PromoCodeUsage.status != "cancelled"),
        )
        return result.scalar_one()

    async def count_by_user_and_code(self, *, session: AsyncSession, user_id: int, promo_code_id: int) -> int:
        result = await session.execute(
            select(func.count(PromoCodeUsage.id)).where(
                PromoCodeUsage.user_id == user_id,
                PromoCodeUsage.promo_code_id == promo_code_id,
                PromoCodeUsage.status != "cancelled",
            ),
        )
        return result.scalar_one()

    async def create(
        self,
        *,
        session: AsyncSession,
        promo_code_id: int,
        user_id: int,
        order_id: int | None = None,
        status: str = "reserved",
    ) -> PromoCodeUsage:
        usage = PromoCodeUsage(promo_code_id=promo_code_id, user_id=user_id, order_id=order_id, status=status)
        session.add(usage)
        await session.flush()
        await session.refresh(usage)
        return usage

    async def confirm_by_order_id(self, *, session: AsyncSession, order_id: int) -> None:
        await session.execute(
            update(PromoCodeUsage)
            .where(PromoCodeUsage.order_id == order_id, PromoCodeUsage.status == "reserved")
            .values(status="confirmed"),
        )

    async def cancel_by_order_id(self, *, session: AsyncSession, order_id: int) -> None:
        result = await session.execute(select(PromoCodeUsage).where(PromoCodeUsage.order_id == order_id))
        usage = result.scalar_one_or_none()
        if usage is not None:
            usage.status = "cancelled"
            session.add(usage)
            await session.flush()


class PromoCodeProductRepository:
    async def bulk_create(self, *, session: AsyncSession, promo_code_id: int, product_ids: list[int]) -> list[PromoCodeProduct]:
        relations = [
            PromoCodeProduct(promo_code_id=promo_code_id, product_id=product_id)
            for product_id in product_ids
        ]
        session.add_all(relations)
        await session.flush()
        return relations

    async def get_products(self, *, session: AsyncSession, promo_code_id: int) -> list[Product]:
        result = await session.execute(
            select(Product)
            .where(
                or_(
                    Product.id == select(PromoCode.applicable_product_id).where(PromoCode.id == promo_code_id).scalar_subquery(),
                    Product.id.in_(select(PromoCodeProduct.product_id).where(PromoCodeProduct.promo_code_id == promo_code_id)),
                ),
                Product.is_deleted.is_(False),
            )
            .order_by(Product.name.asc(), Product.id.asc()),
        )
        return list(result.scalars().all())

    async def replace_products(self, *, session: AsyncSession, promo_code_id: int, product_ids: list[int]) -> list[PromoCodeProduct]:
        await session.execute(delete(PromoCodeProduct).where(PromoCodeProduct.promo_code_id == promo_code_id))
        if not product_ids:
            await session.flush()
            return []
        return await self.bulk_create(session=session, promo_code_id=promo_code_id, product_ids=product_ids)


class PromoCodeCategoryRepository:
    async def bulk_create(self, *, session: AsyncSession, promo_code_id: int, category_ids: list[int]) -> list[PromoCodeCategory]:
        relations = [
            PromoCodeCategory(promo_code_id=promo_code_id, category_id=category_id)
            for category_id in category_ids
        ]
        session.add_all(relations)
        await session.flush()
        return relations

    async def get_categories(self, *, session: AsyncSession, promo_code_id: int) -> list[Category]:
        result = await session.execute(
            select(Category)
            .where(
                or_(
                    Category.id == select(PromoCode.applicable_category_id).where(PromoCode.id == promo_code_id).scalar_subquery(),
                    Category.id.in_(select(PromoCodeCategory.category_id).where(PromoCodeCategory.promo_code_id == promo_code_id)),
                ),
                Category.is_deleted.is_(False),
            )
            .order_by(Category.name.asc(), Category.id.asc()),
        )
        return list(result.scalars().all())

    async def replace_categories(self, *, session: AsyncSession, promo_code_id: int, category_ids: list[int]) -> list[PromoCodeCategory]:
        await session.execute(delete(PromoCodeCategory).where(PromoCodeCategory.promo_code_id == promo_code_id))
        if not category_ids:
            await session.flush()
            return []
        return await self.bulk_create(session=session, promo_code_id=promo_code_id, category_ids=category_ids)
