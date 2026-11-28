import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from source.api.dependencies import select_store_context
from source.db.models.pickup_point import PickupPoint
from source.repositories.pickup_point import PickupPointRepository
from source.schemas.pydantic.delivery import AdminPickupPointListQueryParams, PickupPointListQueryParams


@pytest_asyncio.fixture
async def pickup_order_database():
    url = os.environ.get('GROCERY_AUDIT_DATABASE_URL')
    if not url:
        pytest.skip('Requires an explicitly selected local grocery_audit database')
    parsed = make_url(url)
    assert parsed.host in {'localhost', '127.0.0.1'}
    assert parsed.database in {'grocery_audit', 'grocery_audit_concurrency_20261128'}
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            city = 'pickup-order-' + uuid4().hex
            points = [
                PickupPoint(name='Z ' + city, city=city, address='Synthetic test address', sort_order=0),
                PickupPoint(name='AAA ' + city, city=city, address='Synthetic test address', sort_order=0),
            ]
            session.add_all(points)
            await session.flush()
            try:
                yield session, city, [point.id for point in points]
            finally:
                await session.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('audience', ['public', 'admin'])
@pytest.mark.parametrize('offset', [0, 1])
async def test_public_store_pagination_uses_default_id_order_and_admin_keeps_name_order(pickup_order_database, audience, offset):
    session, city, ids = pickup_order_database
    query = (
        PickupPointListQueryParams(city=city, only_active=True, limit=1, offset=offset)
        if audience == 'public'
        else AdminPickupPointListQueryParams(city=city, is_active=True, limit=1, page=offset + 1)
    )
    result = await PickupPointRepository().get_list(session=session, query=query)
    expected_ids = ids if audience == 'public' else list(reversed(ids))
    assert [point.id for point in result] == [expected_ids[offset]]


@pytest.mark.asyncio
async def test_first_public_store_matches_implicit_api_store_context(pickup_order_database):
    session, _, _ = pickup_order_database
    await getattr(select_store_context, '__dishka_orig_func__', select_store_context)(
        store_id=None, x_store_id=None, session=session,
    )
    result = await PickupPointRepository().get_list(
        session=session, query=PickupPointListQueryParams(only_active=True, limit=1),
    )
    assert result[0].id == session.info['store_id']
