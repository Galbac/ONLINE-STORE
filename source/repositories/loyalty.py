from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from source.db.models.loyalty import LoyaltyAccount, LoyaltyTransaction
from source.db.models.order import Order
from source.schemas.pydantic.loyalty import LoyaltyDirection


class LoyaltyRepository:
    @staticmethod
    async def get_order_points_spent(*, session: AsyncSession, order) -> int:
        if order.subtotal - order.discount_amount - order.promo_discount_amount + order.delivery_price <= order.final_price:
            return 0
        # Keep the original payment breakdown even if cancellation later refunded the points.
        total = await session.scalar(select(func.sum(LoyaltyTransaction.amount)).where(
            LoyaltyTransaction.user_id == order.user_id,
            LoyaltyTransaction.order_id == order.id,
            LoyaltyTransaction.transaction_type == "write_off",
        ))
        return max(-int(total or 0), 0)

    async def get_order_points_to_restore(self, *, session: AsyncSession, user_id: int, order_id: int) -> int:
        total = await session.scalar(select(func.coalesce(func.sum(LoyaltyTransaction.amount), 0)).where(
            LoyaltyTransaction.user_id == user_id,
            LoyaltyTransaction.order_id == order_id,
            LoyaltyTransaction.transaction_type.in_(("write_off", "refund")),
        ))
        return max(-int(total or 0), 0)

    async def get_or_create_account(
        self,
        *,
        session: AsyncSession,
        user_id: int,
        for_update: bool = False,
    ) -> LoyaltyAccount:
        stmt = select(LoyaltyAccount).where(LoyaltyAccount.user_id == user_id)
        if for_update:
            stmt = stmt.with_for_update()
        result = await session.execute(stmt)
        account = result.scalar_one_or_none()
        if account is None:
            account = LoyaltyAccount(user_id=user_id, balance=0)
            session.add(account)
            await session.flush()
            await session.refresh(account)
        return account

    async def get_transactions(
        self,
        *,
        session: AsyncSession,
        user_id: int,
        page: int,
        limit: int,
        direction: LoyaltyDirection = "all",
    ) -> tuple[list[LoyaltyTransaction], int]:
        conditions = [LoyaltyTransaction.user_id == user_id]
        if direction == "credit":
            conditions.append(LoyaltyTransaction.amount > 0)
        elif direction == "debit":
            conditions.append(LoyaltyTransaction.amount < 0)
        total = await session.scalar(
            select(func.count(LoyaltyTransaction.id)).where(*conditions)
        ) or 0
        stmt = (
            select(LoyaltyTransaction)
            .options(joinedload(LoyaltyTransaction.order.and_(Order.user_id == user_id)).load_only(Order.order_number))
            .where(*conditions)
            .order_by(desc(LoyaltyTransaction.created_date), desc(LoyaltyTransaction.id))
            .offset((page - 1) * limit)
            .limit(limit)
        )
        result = await session.execute(stmt)
        return list(result.scalars().all()), total

    async def add_transaction(
        self,
        *,
        session: AsyncSession,
        user_id: int,
        amount: int,
        transaction_type: str,
        description: str,
        order_id: int | None = None,
    ) -> tuple[LoyaltyAccount, LoyaltyTransaction]:
        account = await self.get_or_create_account(session=session, user_id=user_id)
        account.balance += amount
        if account.balance < 0:
            account.balance = 0

        transaction = LoyaltyTransaction(
            user_id=user_id,
            order_id=order_id,
            amount=amount,
            transaction_type=transaction_type,
            description=description,
        )
        session.add(account)
        session.add(transaction)
        await session.flush()
        await session.refresh(account)
        await session.refresh(transaction)
        return account, transaction
