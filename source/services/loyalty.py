from decimal import Decimal
from sqlalchemy.ext.asyncio import AsyncSession

from source.common.commiter import Commiter
from source.db.models.user import User
from source.repositories.loyalty import LoyaltyRepository
from source.schemas.pydantic.loyalty import LoyaltyDirection, LoyaltyResponse, LoyaltyTransactionResponse


class LoyaltyService:
    async def restore_cancelled_order_points(self, *, session, loyalty_repository, order) -> int:
        if order.status != "cancelled":
            raise ValueError("Бонусы возвращаются только для отменённого заказа")
        await loyalty_repository.get_or_create_account(session=session, user_id=order.user_id, for_update=True)
        amount = await loyalty_repository.get_order_points_to_restore(session=session, user_id=order.user_id, order_id=order.id)
        if amount:
            await loyalty_repository.add_transaction(
                session=session, user_id=order.user_id, order_id=order.id, amount=amount,
                transaction_type="refund", description=f"Возврат бонусов за отменённый заказ #{order.order_number}",
            )
        return amount

    @staticmethod
    def cashback_percent(balance: int) -> int:
        return 7 if balance >= 1000 else 5 if balance >= 300 else 3

    async def accrue_order_cashback(self, *, session, loyalty_repository, commiter, order, settings_repository=None) -> int:
        if settings_repository is not None:
            store_settings, _ = await settings_repository.get_or_create_default(session=session)
            if not store_settings.loyalty_program_enabled:
                return 0
        account = await loyalty_repository.get_or_create_account(
            session=session, user_id=order.user_id, for_update=True,
        )
        percent = self.cashback_percent(account.balance)
        amount = int(order.final_price * Decimal(percent) / Decimal("100"))
        await self.accrue_points(session=session, loyalty_repository=loyalty_repository,
                                 commiter=commiter, user_id=order.user_id, amount=amount,
                                 description=f"Кэшбэк {percent}% за заказ #{order.order_number}",
                                 order_id=order.id, commit=False)
        return amount

    async def get_loyalty_info(
        self,
        *,
        session: AsyncSession,
        loyalty_repository: LoyaltyRepository,
        user: User,
        settings_repository=None,
        page: int = 1,
        limit: int = 20,
        direction: LoyaltyDirection = "all",
    ) -> LoyaltyResponse:
        account = await loyalty_repository.get_or_create_account(session=session, user_id=user.id)
        transactions, total = await loyalty_repository.get_transactions(
            session=session, user_id=user.id, page=page, limit=limit, direction=direction,
        )

        level = "Золотой" if account.balance >= 1000 else "Серебряный" if account.balance >= 300 else "Базовый"
        cashback_percent = self.cashback_percent(account.balance)
        if settings_repository is not None:
            store_settings, _ = await settings_repository.get_or_create_default(session=session)
            if not store_settings.loyalty_program_enabled:
                cashback_percent = 0

        history = []
        for transaction in transactions:
            item = LoyaltyTransactionResponse.model_validate(transaction)
            if (
                item.transaction_type == "write_off"
                and item.order_id is not None
                and item.description == f"Списание бонусов на заказ #{item.order_id}"
                and transaction.order is not None
            ):
                item.description = f"Списание бонусов на заказ #{transaction.order.order_number}"
            history.append(item)

        return LoyaltyResponse(
            total=total, page=page, limit=limit, pages=(total + limit - 1) // limit,
            balance=account.balance,
            level=level,
            cashback_percent=cashback_percent,
            transactions=history,
        )

    async def accrue_points(
        self,
        *,
        session: AsyncSession,
        loyalty_repository: LoyaltyRepository,
        commiter: Commiter,
        user_id: int,
        amount: int,
        description: str,
        order_id: int | None = None,
        commit: bool = True,
    ) -> None:
        if amount <= 0:
            return
        await loyalty_repository.add_transaction(
            session=session,
            user_id=user_id,
            amount=amount,
            transaction_type="accrual",
            description=description,
            order_id=order_id,
        )
        if commit:
            await commiter.commit()

    async def write_off_points(
        self,
        *,
        session: AsyncSession,
        loyalty_repository: LoyaltyRepository,
        commiter: Commiter,
        user_id: int,
        points_to_spend: int,
        order_id: int | None = None,
        order_number: str | None = None,
    ) -> int:
        if points_to_spend <= 0:
            return 0
        account = await loyalty_repository.get_or_create_account(session=session, user_id=user_id, for_update=True)
        actual_deduct = min(account.balance, points_to_spend)
        if actual_deduct <= 0:
            return 0

        await loyalty_repository.add_transaction(
            session=session,
            user_id=user_id,
            amount=-actual_deduct,
            transaction_type="write_off",
            description=f"Списание бонусов на заказ #{order_number or order_id}" if order_id else "Списание бонусов",
            order_id=order_id,
        )
        await session.flush()
        return actual_deduct
