from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.services.loyalty import LoyaltyService
from source.errors.auth import OrderLoyaltyProgramDisabledError
from source.tests.unit.services.test_order_service import execute_create_order


@pytest.mark.asyncio
async def test_disabled_program_does_not_create_account_or_accrual():
    settings_repository = AsyncMock()
    settings_repository.get_or_create_default.return_value = (SimpleNamespace(loyalty_program_enabled=False), False)
    repository = AsyncMock()
    commiter = AsyncMock()
    amount = await LoyaltyService().accrue_order_cashback(
        session=None, loyalty_repository=repository, commiter=commiter,
        order=SimpleNamespace(), settings_repository=settings_repository,
    )
    assert amount == 0
    assert not repository.mock_calls
    assert not commiter.mock_calls


@pytest.mark.asyncio
async def test_disabled_program_rejects_spending_before_creating_order():
    with pytest.raises(OrderLoyaltyProgramDisabledError):
        await execute_create_order(use_points=50, store_settings=SimpleNamespace(
            maintenance_mode=False, loyalty_program_enabled=False,
            online_payment_enabled=True, pay_on_delivery_enabled=True,
        ))


class LoyaltyLedger:
    def __init__(self, transactions):
        self.transactions = list(transactions)
        self.account = SimpleNamespace(balance=10)
        self.locked = False

    async def get_or_create_account(self, *, session, user_id, for_update):
        assert for_update is True
        self.locked = True
        return self.account

    async def get_order_points_to_restore(self, *, session, user_id, order_id):
        assert self.locked
        return max(-sum(amount for owner, order, kind, amount in self.transactions
                        if owner == user_id and order == order_id and kind in {"write_off", "refund"}), 0)

    async def add_transaction(self, *, session, user_id, order_id, amount, transaction_type, description):
        self.account.balance += amount
        self.transactions.append((user_id, order_id, transaction_type, amount))


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger,expected", [
    ([(3, 7, "write_off", -63)], 63),
    ([(3, 7, "write_off", -63), (3, 7, "refund", 20)], 43),
    ([(3, 7, "write_off", -63), (3, 7, "refund", 63)], 0),
    ([(3, 8, "write_off", -99), (4, 7, "write_off", -99), (3, 7, "accrual", 100)], 0),
])
async def test_cancellation_returns_only_unreturned_points_of_the_same_order_once(ledger, expected):
    repository = LoyaltyLedger(ledger)
    service = LoyaltyService()
    order = SimpleNamespace(id=7, user_id=3, order_number="TEST-7", status="cancelled")
    assert await service.restore_cancelled_order_points(session=None, loyalty_repository=repository, order=order) == expected
    assert repository.account.balance == 10 + expected
    assert await service.restore_cancelled_order_points(session=None, loyalty_repository=repository, order=order) == 0
    assert repository.account.balance == 10 + expected


@pytest.mark.asyncio
async def test_active_order_cannot_restore_spent_points():
    repository = AsyncMock()
    with pytest.raises(ValueError, match="отменённого"):
        await LoyaltyService().restore_cancelled_order_points(session=None, loyalty_repository=repository,
            order=SimpleNamespace(status="new"))
    assert not repository.mock_calls
