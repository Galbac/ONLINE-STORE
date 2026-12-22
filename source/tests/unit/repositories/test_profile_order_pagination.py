from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from source.db.models.order import Order
from source.repositories.order import OrderRepository
from source.schemas.pydantic.profile import ProfileOrderListQueryParams


def test_profile_search_and_status_group_are_applied_to_server_query():
    query = ProfileOrderListQueryParams(q=' #HISTORY-%_ ', status_group='completed')
    statement = OrderRepository()._apply_filters(select(Order.id), query=query)
    compiled = statement.compile(dialect=postgresql.dialect())
    assert 'orders.status IN' in str(compiled)
    assert list(compiled.params.values()) == ['history-/%/_', 'HISTORY-/%/_', ['delivered', 'completed', 'done']]
    assert query.q == 'HISTORY-%_'


@pytest.mark.parametrize('data', [{'q': 'x'*101}, {'q': '\x00'}, {'status_group': 'unknown'}, {'offset': -1}])
def test_profile_order_query_rejects_invalid_search_and_pagination(data):
    with pytest.raises(ValidationError):
        ProfileOrderListQueryParams(**data)


@pytest.mark.asyncio
async def test_status_counts_are_bound_to_customer_in_database_query():
    result = Mock()
    result.all.return_value = [('delivered', 4), ('new', 2)]
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    counts = await OrderRepository().get_status_counts_by_user_id(session=session, user_id=42)
    compiled = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert 'orders.user_id =' in str(compiled)
    assert compiled.params == {'user_id_1': 42}
    assert counts == {'delivered': 4, 'new': 2}


@pytest.mark.asyncio
async def test_order_previews_are_bounded_and_grouped_in_one_query_for_current_page():
    orders = [SimpleNamespace(id=12, preview_images=[]), SimpleNamespace(id=8, preview_images=[])]
    session = SimpleNamespace(execute=AsyncMock(return_value=[(8, "fruit"), (12, "milk"), (12, "bread")]))
    await OrderRepository()._add_previews(session=session, orders=orders)
    assert session.execute.await_count == 1
    query = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert [12, 8] in query.params.values()
    assert 4 in query.params.values()
    assert "PARTITION BY" in str(query)
    assert [o.preview_images for o in orders] == [["milk", "bread"], ["fruit"]]
