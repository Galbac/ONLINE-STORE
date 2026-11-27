from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.dialects import postgresql

from source.repositories.delivery_time_slot import DeliveryTimeSlotRepository
from source.repositories.promo_code import PromoCodeRepository
from source.repositories.stock_alert import StockAlertRepository


@pytest.mark.asyncio
@pytest.mark.parametrize("repository,identifier", [(PromoCodeRepository(), "promo_code_id"), (DeliveryTimeSlotRepository(), "slot_id")])
async def test_checkout_limit_rows_can_be_locked_until_transaction_commit(repository, identifier):
    result = Mock()
    result.scalar_one_or_none.return_value = object()
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    await repository.get_by_id(session=session, **{identifier: 1}, for_update=True)
    query = str(session.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in query


@pytest.mark.asyncio
async def test_existing_pending_stock_subscription_is_returned_without_another_insert():
    existing = SimpleNamespace(id=1)
    session = SimpleNamespace(execute=AsyncMock(), scalar=AsyncMock(return_value=existing), add=Mock(), flush=AsyncMock())
    result = await StockAlertRepository().create_alert(session=session, product_id=1, email="Audit@Example.COM")
    assert result is existing
    query = str(session.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
    assert "pg_advisory_xact_lock" in query
    session.add.assert_not_called()
    session.flush.assert_not_awaited()
