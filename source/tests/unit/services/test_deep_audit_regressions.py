from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from source.config.settings import settings
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.errors.notification import NotificationSendError
from source.schemas.pydantic.admin_category import AdminCategoryUpdateRequest
from source.schemas.pydantic.admin_product import AdminProductCreateRequest, AdminProductUpdateRequest
from source.services.notifications import EmailService
from source.services.store_catalog import StoreCatalogService
from source.services.admin_auth import PermissionService
from source.api.api_v1.views.staff_ops import _validate_operation
from source.tests.unit.services.test_admin_category_service import update_category, build_category_repository
from source.tests.unit.services.test_admin_product_service import update_product, build_repository


@pytest.mark.asyncio
async def test_product_seo_update_persists_flat_model_fields():
    repository = build_repository()
    await update_product(product_repository=repository, data=AdminProductUpdateRequest(seo={'meta_title': 'Новое SEO'}))
    assert repository.products[0].meta_title == 'Новое SEO'
    assert not hasattr(repository.products[0], 'seo')


@pytest.mark.asyncio
async def test_category_seo_update_persists_flat_model_fields():
    repository = build_category_repository()
    await update_category(category_repository=repository, data=AdminCategoryUpdateRequest(seo={'meta_title': 'Новое SEO'}))
    assert repository.categories[0].meta_title == 'Новое SEO'
    assert not hasattr(repository.categories[0], 'seo')


@pytest.mark.asyncio
async def test_manual_unavailability_is_respected_with_positive_store_stock():
    product = Product(id=1, name='Товар', is_available=False)
    result = MagicMock()
    result.scalars.return_value.all.return_value = [ProductStock(product_id=1, stock_quantity=Decimal('10'))]
    session = AsyncMock()
    session.execute.return_value = result
    scoped = await StoreCatalogService().scope_products(session=session, products=[product], store_id=1)
    assert scoped[0].stock_quantity == 10
    assert scoped[0].is_available is False


@pytest.mark.asyncio
async def test_registration_mail_does_not_claim_success_when_smtp_missing(monkeypatch):
    monkeypatch.setattr(settings.smtp, 'host', '')
    monkeypatch.setattr(settings.email_notifications, 'host', '')
    with pytest.raises(NotificationSendError):
        await EmailService().send_register_otp_email(email='audit@example.com', code='5678')


@pytest.mark.asyncio
async def test_registration_mail_propagates_smtp_failure(monkeypatch):
    monkeypatch.setattr(settings.smtp, 'host', 'localhost')
    monkeypatch.setattr(EmailService, '_send_message', MagicMock(side_effect=ConnectionError('offline')))
    with pytest.raises(NotificationSendError):
        await EmailService().send_register_otp_email(email='audit@example.com', code='5678')


@pytest.mark.parametrize('current,target,allowed', [
    ('cancelled','assembling',{'confirmed'}), ('completed','assembled',{'assembling'}),
    ('cancelled','delivering',{'assembled'}), ('new','delivered',{'delivering'}),
])
def test_terminal_or_invalid_staff_order_transitions_are_rejected(current,target,allowed):
    order = SimpleNamespace(status=current, delivery_type='delivery', payment_method='on_delivery')
    with pytest.raises(HTTPException) as exc:
        _validate_operation(order, SimpleNamespace(), target=target, allowed=allowed)
    assert exc.value.status_code == 409


def test_delivered_repeat_does_not_repeat_side_effects():
    order = SimpleNamespace(status='delivered', delivery_type='delivery')
    assert not _validate_operation(order, SimpleNamespace(), target='delivered', allowed={'delivering'})


def test_courier_cannot_mark_unpaid_online_payment_as_paid():
    order = SimpleNamespace(status='delivering', delivery_type='delivery', payment_method='online', payment_status='unpaid')
    with pytest.raises(HTTPException) as exc:
        _validate_operation(order, SimpleNamespace(), target='delivered', allowed={'delivering'})
    assert exc.value.status_code == 409


def test_staff_cannot_modify_other_store_order():
    order = SimpleNamespace(status='confirmed', fulfilling_store_id=2)
    with pytest.raises(HTTPException) as exc:
        _validate_operation(order, SimpleNamespace(assigned_pickup_point_id=1), target='assembling', allowed={'confirmed'})
    assert exc.value.status_code == 403


def test_zero_low_stock_threshold_matches_stock_update_contract():
    data = AdminProductCreateRequest(name='Товар', slug='product', category_id=1, price=1,
                                    unit='шт', product_type='piece', quantity_step=1,
                                    min_quantity=1, low_stock_threshold=0)
    assert data.low_stock_threshold == 0


@pytest.mark.parametrize('model,field', [
    (AdminProductUpdateRequest,'name'), (AdminProductUpdateRequest,'price'),
    (AdminProductUpdateRequest,'stock_quantity'), (AdminCategoryUpdateRequest,'name'),
])
def test_patch_cannot_clear_required_database_fields(model,field):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        model.model_validate({field: None})


@pytest.mark.asyncio
@pytest.mark.parametrize('balance,percent', [(0,3),(299,3),(300,5),(999,5),(1000,7)])
async def test_cashback_accrual_matches_the_percentage_shown_to_customer(balance,percent):
    from source.services.loyalty import LoyaltyService
    repository = AsyncMock()
    repository.get_or_create_account.return_value = SimpleNamespace(balance=balance)
    commiter = AsyncMock()
    order = SimpleNamespace(id=12, user_id=3, final_price=Decimal('1000.00'), order_number='AUDIT-12')
    amount = await LoyaltyService().accrue_order_cashback(
        session=AsyncMock(), loyalty_repository=repository, commiter=commiter, order=order,
    )
    assert amount == percent * 10
    assert repository.add_transaction.call_args.kwargs['amount'] == amount
    assert repository.add_transaction.call_args.kwargs['order_id'] == order.id
    commiter.commit.assert_not_called()


@pytest.mark.asyncio
async def test_pickup_calculation_needs_no_delivery_address_and_costs_zero():
    from source.schemas.pydantic.delivery import DeliveryCalculateRequest
    from source.services.delivery import DeliveryService
    data = DeliveryCalculateRequest(delivery_type='pickup', pickup_point_id=4, order_amount=1000)
    settings_repository = AsyncMock()
    settings_repository.get_settings.return_value = SimpleNamespace(pickup_enabled=True, min_order_amount=Decimal('0'))
    points = AsyncMock()
    points.get_by_id.return_value = SimpleNamespace(is_active=True, is_deleted=False)
    result = await DeliveryService().calculate(
        session=AsyncMock(), redis_service=AsyncMock(), delivery_cache_service=AsyncMock(),
        delivery_settings_repository=settings_repository, delivery_zone_service=AsyncMock(),
        delivery_zone_repository=AsyncMock(), address_repository=AsyncMock(), user_id=None,
        pickup_point_repository=points, data=data,
    )
    assert result.available
    assert result.delivery_price == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("actor, viewer, title", [
    ("admin", 3, "Магазин отменил заказ"),
    ("customer", 3, "Вы отменили заказ"),
    ("customer", 7, "Покупатель отменил заказ"),
    (None, 3, "Заказ отменён"),
])
async def test_tracking_cancellation_explains_who_cancelled(actor, viewer, title):
    from datetime import datetime, UTC
    from source.services.order_tracking import OrderTrackingService

    orders = AsyncMock()
    now = datetime.now(UTC)
    orders.get_by_id.return_value = SimpleNamespace(
        id=1, user_id=3, status="cancelled", delivery_type="pickup", order_number="AUDIT",
        payment_status="unpaid", created_date=now, cancelled_at=now, cancelled_by=actor,
        cancel_reason="Не получится забрать", updated_date=now,
    )
    history = AsyncMock()
    history.get_by_order_id.return_value = []
    tracking = await OrderTrackingService().get_tracking(
        session=AsyncMock(), order_repository=orders, order_status_history_repository=history,
        user=SimpleNamespace(id=viewer, role="admin" if viewer != 3 else "customer"), order_id=1,
    )
    step = next(s for s in tracking.steps if s.is_current)
    assert (step.title, step.description, step.timestamp) == (title, "Не получится забрать", now)
    assert not tracking.cancel_allowed_by_status


@pytest.mark.asyncio
@pytest.mark.parametrize('delivery_type,status,current', [
    ('delivery','delivering','delivering'),('delivery','in_delivery','delivering'),
    ('delivery','completed','delivered'),('pickup','assembled','assembled'),
    ('pickup','ready_for_pickup','ready_for_pickup'),
    ('pickup','completed','completed'),
    ('pickup','awaiting_confirmation','awaiting_confirmation'),
    ('delivery','pending_payment','pending_payment'),
])
async def test_tracking_uses_real_fulfillment_steps(delivery_type,status,current):
    from datetime import datetime, timedelta, UTC
    from source.services.order_tracking import OrderTrackingService
    orders = AsyncMock()
    orders.get_by_id.return_value = SimpleNamespace(
        id=1,user_id=3,status=status,delivery_type=delivery_type,order_number='AUDIT',
        payment_status='paid',created_date=datetime.now(UTC),
    )
    history = AsyncMock()
    packed_at = orders.get_by_id.return_value.created_date + timedelta(minutes=11)
    history.get_by_order_id.return_value = [SimpleNamespace(status="new", created_date=packed_at)] + (
        [SimpleNamespace(status="assembled", created_date=packed_at)]
        if status in {"assembled", "ready_for_pickup"} else []
    )
    tracking = await OrderTrackingService().get_tracking(
        session=AsyncMock(),order_repository=orders,order_status_history_repository=history,
        user=SimpleNamespace(id=3,role='customer'),order_id=1,
    )
    assert tracking.steps[0].timestamp == orders.get_by_id.return_value.created_date
    assert next(s.step_key for s in tracking.steps if s.is_current) == current
    if status in {"awaiting_confirmation", "pending_payment"}:
        assert not next(s for s in tracking.steps if s.step_key == "confirmed").is_completed
        assert tracking.cancel_allowed_by_status == (status in settings.orders.cancel_allowed_statuses_raw.split(","))
    if status == "completed":
        assert not tracking.cancel_allowed_by_status
    if delivery_type == 'pickup':
        assert all('курьер' not in s.title.lower() for s in tracking.steps)
        if status in {"assembled", "ready_for_pickup"}:
            steps = {step.step_key: step for step in tracking.steps}
            assert steps["assembled"].timestamp == packed_at
            assert "дождитесь" in steps["assembled"].description.lower()
            assert steps["ready_for_pickup"].timestamp is None
            assert steps["ready_for_pickup"].is_completed == (status == "ready_for_pickup")
    assert tracking.estimated_delivery is None


def test_admin_order_patch_accepts_typed_payload_and_rejects_price_changes():
    from pydantic import ValidationError
    from source.errors.auth import EmptyOrderUpdateError
    from source.schemas.pydantic.order import AdminOrderUpdateRequest
    from source.services.admin_order import AdminOrderService
    service = AdminOrderService()
    service.validate_update_payload_fields(payload=AdminOrderUpdateRequest(internal_comment="Примечание"))
    with pytest.raises(EmptyOrderUpdateError):
        service.validate_update_payload_fields(payload=AdminOrderUpdateRequest())
    with pytest.raises(ValidationError):
        AdminOrderUpdateRequest.model_validate({"internal_comment": "Примечание", "final_price": 1})


@pytest.mark.asyncio
async def test_empty_dashboard_does_not_fabricate_metrics_couriers_or_retention():
    from unittest.mock import MagicMock
    from source.services.admin_dashboard import AdminDashboardService
    result = MagicMock()
    result.scalar.return_value = 0
    result.scalars.return_value.all.return_value = []
    result.all.return_value = []
    result.one.return_value = (None, 0)
    session = AsyncMock()
    session.execute.return_value = result
    permissions = PermissionService()
    response = await AdminDashboardService().get_full_analytics(
        session=session, user=SimpleNamespace(is_active=True, is_deleted=False, role='admin'),
        permission_service=permissions, redis_service=AsyncMock(), period='week',
    )
    assert response.operations.top_couriers == []
    assert response.retention_cohorts == []
    assert response.operations.picking_minutes is None
    assert response.operations.transit_minutes is None
    assert response.operations.total_lifecycle_minutes is None
    assert response.operations.csat_score is None
    assert response.operations.total_reviews_count == 0
    assert response.operations.total_tips_amount is None
    assert response.operations.nps_score is None
    assert response.operations.on_time_delivery_percent is None
    assert response.financial.acquiring_saved_amount is None
    assert response.inventory.estimated_lost_revenue is None
    assert response.inventory.turnover_days is None


@pytest.mark.asyncio
async def test_retention_uses_first_purchase_and_distinguishes_zero_from_future():
    from datetime import date, datetime
    from unittest.mock import MagicMock
    from source.services.admin_dashboard import AdminDashboardService
    empty = MagicMock()
    empty.scalar.return_value = 0
    empty.scalars.return_value.all.return_value = []
    empty.all.return_value = []
    empty.one.return_value = (None, 0)
    months = MagicMock()
    months.all.return_value = [
        (1, datetime(2026, 8, 1)), (1, datetime(2026, 9, 1)),
        (2, datetime(2026, 8, 1)), (2, datetime(2026, 10, 1)),
        (3, datetime(2026, 9, 1)),
    ]
    session = AsyncMock()
    async def execute(statement):
        return months if [column['name'] for column in statement.column_descriptions] == ['user_id', 'purchase_month'] else empty
    session.execute.side_effect = execute
    permissions = PermissionService()
    response = await AdminDashboardService().get_full_analytics(
        session=session, redis_service=AsyncMock(), permission_service=permissions,
        user=SimpleNamespace(is_active=True, is_deleted=False, role='admin'),
        period='custom', date_from=date(2026, 11, 1), date_to=date(2026, 11, 1),
    )
    august, september = response.retention_cohorts
    assert (august.cohort_name, august.users_count, august.m0, august.m1, august.m2, august.m3) == ('08.2026', 2, 100, 50, 50, 0)
    assert (september.users_count, september.m1, september.m2, september.m3) == (1, 0, 0, None)


@pytest.mark.asyncio
async def test_feedback_missing_order_is_rejected_before_writing():
    from source.errors.auth import OrderNotFoundError
    from source.schemas.pydantic.feedback import FeedbackCreateRequest
    from source.services.feedback import FeedbackService
    repository = AsyncMock()
    repository.order_exists.return_value = False
    commiter = AsyncMock()
    with pytest.raises(OrderNotFoundError):
        await FeedbackService().create_feedback(
            session=AsyncMock(), feedback_repository=repository, commiter=commiter,
            data=FeedbackCreateRequest(name='Аудит', subject='Вопрос', message='Неверный номер заказа', order_id=999999),
        )
    repository.create.assert_not_awaited()
    commiter.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_feedback_reply_uses_email_contract_and_does_not_resolve_failed_delivery():
    from unittest.mock import create_autospec
    from fastapi import HTTPException
    from source.api.api_v1.views.feedback import reply_to_feedback
    from source.errors.notification import NotificationSendError
    from source.schemas.pydantic.feedback import FeedbackReplyRequest
    from source.services.notifications import EmailService
    repository = AsyncMock()
    repository.get_by_id.return_value = SimpleNamespace(email='audit@example.com', subject='Вопрос')
    service = AsyncMock()
    email = create_autospec(EmailService, instance=True)
    email.send_email.side_effect = NotificationSendError('SMTP unavailable')
    kwargs = dict(
        feedback_id=1, body=FeedbackReplyRequest(message='Проверенный ответ'), current_user=SimpleNamespace(id=1),
        session=AsyncMock(), feedback_repository=repository, feedback_service=service,
        email_service=email, commiter=AsyncMock(),
    )
    view = getattr(reply_to_feedback, '__dishka_orig_func__', reply_to_feedback)
    with pytest.raises(HTTPException) as error:
        await view(**kwargs)
    assert error.value.status_code == 503
    service.update_status.assert_not_awaited()
    email.send_email.assert_awaited_once_with(email='audit@example.com', subject='Ответ на ваше обращение: Вопрос', message='Проверенный ответ')
    email.send_email.side_effect = None
    await view(**kwargs)
    service.update_status.assert_awaited_once()
