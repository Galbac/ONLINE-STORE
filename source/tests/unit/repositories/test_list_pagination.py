from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.dialects import postgresql

from source.api.api_v1.views.staff_ops import get_courier_orders_queue, get_orders_for_assembly
from source.repositories.banner import BannerRepository
from source.repositories.feedback import FeedbackRepository
from source.repositories.product_review import ProductReviewRepository
from source.services.banner import BannerService
from source.services.feedback import FeedbackService
from source.services.review import ReviewService


def compiled(session):
    return session.execute.await_args.args[0].compile(dialect=postgresql.dialect())


@pytest.mark.asyncio
@pytest.mark.parametrize("view", [get_orders_for_assembly, get_courier_orders_queue])
async def test_staff_queue_pages_past_first_hundred_in_assigned_store(view):
    rows = Mock()
    rows.scalars.return_value.all.return_value = []
    session = SimpleNamespace(scalar=AsyncMock(return_value=123), execute=AsyncMock(return_value=rows))
    response = await view.__dishka_orig_func__(
        current_user=SimpleNamespace(assigned_pickup_point_id=7), session=session, page=8, limit=20,
    )
    assert (response.page, response.total, response.pages, response.items) == (8, 123, 7, [])
    statement = compiled(session)
    assert 140 in statement.params.values()
    assert "orders.fulfilling_store_id =" in str(statement)
    assert "orders.fulfilling_store_id =" in str(session.scalar.await_args.args[0])
    assert "orders.created_date ASC, orders.id ASC" in str(statement)


@pytest.mark.asyncio
@pytest.mark.parametrize("view", [get_orders_for_assembly, get_courier_orders_queue])
async def test_staff_queue_detail_keeps_store_and_status_filters(view):
    rows = Mock()
    rows.scalars.return_value.all.return_value = []
    session = SimpleNamespace(scalar=AsyncMock(return_value=0), execute=AsyncMock(return_value=rows))
    result = await view.__dishka_orig_func__(
        current_user=SimpleNamespace(assigned_pickup_point_id=7), session=session, order_id=42,
    )
    assert result.items == []
    for query in (session.scalar, session.execute):
        statement = query.await_args.args[0].compile(dialect=postgresql.dialect())
        assert "orders.id =" in str(statement) and 42 in statement.params.values()
        assert "orders.fulfilling_store_id =" in str(statement) and 7 in statement.params.values()
        assert "orders.status IN" in str(statement)


@pytest.mark.asyncio
async def test_review_summary_covers_all_approved_reviews_even_on_empty_page():
    stats, rows = Mock(), Mock()
    stats.one.return_value = (23, 4.26)
    rows.scalars.return_value.all.return_value = []
    session = SimpleNamespace(execute=AsyncMock(side_effect=[stats, rows]))
    response = await ReviewService().get_product_reviews(
        session=session, review_repository=ProductReviewRepository(), product_id=42, page=4, limit=10,
    )
    assert (response.total, response.pages, response.average_rating, response.items) == (23, 3, 4.3, [])
    for call in session.execute.await_args_list:
        sql = str(call.args[0].compile(dialect=postgresql.dialect()))
        assert "product_id =" in sql and "is_approved IS true" in sql
    assert 30 in compiled(session).params.values()


@pytest.mark.asyncio
async def test_feedback_search_and_counts_are_applied_before_pagination():
    subjects, statuses, rows = Mock(), Mock(), Mock()
    subjects.all.return_value = [("Тема", 120), ("Другая", 31)]
    statuses.all.return_value = [("new", 23), ("resolved", 6)]
    rows.scalars.return_value.all.return_value = []
    session = SimpleNamespace(execute=AsyncMock(side_effect=[subjects, statuses, rows]))
    response = await FeedbackService().get_all_feedbacks(
        session=session, feedback_repository=FeedbackRepository(), page=3, limit=20,
        status="new", subject="Тема", q="100%", with_photos=True, date_from=datetime.now(UTC),
    )
    assert (response.overall_total, response.total, response.pages) == (151, 23, 2)
    assert response.status_counts == {"new": 23, "resolved": 6}
    counts = session.execute.await_args_list[1].args[0]
    assert "feedbacks.status =" not in str(counts)
    statement = compiled(session)
    assert "feedbacks.status =" in str(statement)
    assert "100/%" in statement.params.values()
    assert 40 in statement.params.values()
    for sql in (str(counts), str(statement)):
        assert "feedbacks.subject =" in sql and "feedbacks.created_date >=" in sql
        assert "EXISTS" in sql and "feedbacks.message" in sql


@pytest.mark.asyncio
async def test_banner_filters_apply_to_count_and_items_before_pagination():
    rows = Mock()
    rows.scalars.return_value.all.return_value = []
    session = SimpleNamespace(scalar=AsyncMock(return_value=14), execute=AsyncMock(return_value=rows))
    response = await BannerService().get_all_banners(
        session=session, banner_repository=BannerRepository(), page=2, limit=10,
        q="  20%  ", is_active=False, has_image=False,
    )
    assert (response.page, response.total, response.pages) == (2, 14, 2)
    for statement in (session.scalar.await_args.args[0], session.execute.await_args.args[0]):
        query = statement.compile(dialect=postgresql.dialect())
        where = str(query).split("WHERE")[1]
        assert "banners.is_active IS false" in where
        assert "coalesce(trim(banners.image_url)" in where
        assert all(f"banners.{field}" in where for field in ("title", "subtitle", "badge", "link"))
        assert "20/%" in query.params.values()
    assert "ORDER BY banners.sort_order ASC, banners.id DESC" in str(compiled(session))
