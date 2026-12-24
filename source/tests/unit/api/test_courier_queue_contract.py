from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from source.api.api_v1.views.staff_ops import get_courier_orders_queue
from source.db.models.order import Order
from source.repositories.order import OrderRepository


@pytest.mark.asyncio
@pytest.mark.parametrize("address_owner,expected_street", [(3, "Тестовая"), (99, None), (None, None)])
async def test_courier_queue_exposes_only_the_orders_delivery_address(address_owner, expected_street):
    order = Order(id=1, user_id=3, order_number="AUDIT-COURIER", status="assembled", delivery_type="delivery",
                  address_id=10 if address_owner is not None else None, customer_name="Test", customer_phone="+79990000003",
                  final_price=Decimal("1250"), payment_status="paid", sync_status="pending", created_date=datetime.now(UTC),
                  comment="Позвонить перед приездом", leave_at_door=True, dont_ring_doorbell=True)
    result = Mock()
    result.scalars.return_value.all.return_value = [order]
    addresses = Mock()
    addresses.scalars.return_value.all.return_value = [SimpleNamespace(
        id=10, user_id=address_owner, latitude=42.98, longitude=47.5, city="Кизляр", street="Тестовая", house="1", building="2", apartment="3",
        entrance="4", floor="5", intercom="6", comment="Вход со двора",
    )]
    session = AsyncMock()
    session.scalar.return_value = 1
    session.execute.side_effect = [result, addresses]
    response = await get_courier_orders_queue.__dishka_orig_func__(
        current_user=SimpleNamespace(assigned_pickup_point_id=7), session=session, order_repository=OrderRepository(),
    )
    assert response.items[0].payment_status == "paid"
    assert response.items[0].comment == "Позвонить перед приездом"
    assert response.items[0].leave_at_door is True
    assert response.items[0].dont_ring_doorbell is True
    if expected_street is None:
        assert response.items[0].address is None
    else:
        assert response.items[0].address.street == expected_street
        assert response.items[0].address.latitude == 42.98
        assert response.items[0].address.longitude == 47.5
        assert response.items[0].address.intercom == "6"
    statement = session.execute.call_args_list[0].args[0]
    assert 7 in statement.compile().params.values()
