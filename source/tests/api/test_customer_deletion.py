import json
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from source.db.models import (
    Address, Cart, CartItem, Favorite, Feedback, FeedbackAttachment, FeedbackReply, IntegrationLog,
    Order, OrderItem, OrderStatusHistory, Payment, Product, ProductReview, Refund, User,
)
from source.db.models.choises.enum import UserRole
from source.repositories.address import AddressRepository
from source.repositories.delivery_time_slot import DeliveryTimeSlotRepository
from source.repositories.feedback import FeedbackRepository
from source.repositories.order import OrderRepository
from source.repositories.order_item import OrderItemRepository
from source.repositories.order_status_history import OrderStatusHistoryRepository
from source.repositories.payment import PaymentRepository
from source.repositories.pickup_point import PickupPointRepository
from source.repositories.product_review import ProductReviewRepository
from source.repositories.refund import RefundRepository
from source.repositories.user import UserRepository
from source.schemas.pydantic.customer_access import AccessComplete
from source.schemas.pydantic.user import UserMeDeleteRequest
from source.services.admin_auth import PermissionService
from source.services.admin_dashboard import AdminDashboardService
from source.services.admin_order import AdminOrderService
from source.services.auth import AuthService
from source.services.auth_cache import AuthCacheService
from source.services.customer_access import CustomerAccessService
from source.services.order_cache import OrderCacheService
from source.services.profile_cache import ProfileCacheService
from source.services.review import ReviewService
from source.services.user import UserService
from source.services.user_cache import UserCacheService
from source.tests.api.test_profile_address_concurrency import address_database


async def analytics(session, redis):
    return await AdminDashboardService().get_full_analytics(
        session=session, redis_service=redis,
        user=SimpleNamespace(is_active=True, is_deleted=False, role=UserRole.ADMIN),
        permission_service=PermissionService(),
        period="custom", date_from=date(2050, 2, 1), date_to=date(2050, 2, 1),
    )


async def admin_order(session, redis, order_id):
    return await AdminOrderService().get_order_detail(
        session=session, redis_service=redis, order_id=order_id,
        user=SimpleNamespace(is_active=True, is_deleted=False, role=UserRole.ADMIN),
        permission_service=PermissionService(), order_repository=OrderRepository(),
        order_item_repository=OrderItemRepository(), address_repository=AddressRepository(),
        pickup_point_repository=PickupPointRepository(), payment_repository=PaymentRepository(),
        refund_repository=RefundRepository(), order_status_history_repository=OrderStatusHistoryRepository(),
        order_cache_service=OrderCacheService(), delivery_time_slot_repository=DeliveryTimeSlotRepository(),
    )


@pytest.mark.asyncio
async def test_customer_deletion_preserves_sales_and_allows_fresh_registration(address_database):
    factory, owner_id = address_database
    auth = AuthService()
    redis = AsyncMock()
    redis.get.return_value = None
    async with factory() as session:
        user = await session.get(User, owner_id)
        name = user.name
        phone = user.phone
        email = user.email = f"test-{uuid4().hex}@example.com"
        user.password_hash = auth.hash_password("StrongPassword123")
        user.marketing_consent = True
        address = Address(user_id=owner_id, city="Москва", street="Мира", house="1",
                          entrance_photo=b"private", is_default=True)
        unused = Address(user_id=owner_id, city="Москва", street="Лесная", house="2")
        product = Product(name="Чай", slug=uuid4().hex, price=Decimal("100.10"), unit="шт")
        cart = Cart(user_id=owner_id)
        other = User(name="Другой покупатель", phone=f"+7995{uuid4().int % 10**7:07d}")
        ticket = Feedback(user_id=owner_id, name=user.name, email=email, phone=phone, subject="Заказ", message=phone)
        session.add_all([address, unused, product, cart, other, ticket])
        await session.flush()
        address_id, unused_id, product_id = address.id, unused.id, product.id
        cart_id, other_id, ticket_id = cart.id, other.id, ticket.id
        session.add(Cart(user_id=other_id))
        session.add(Favorite(user_id=other_id, product_id=product.id))
        session.add(FeedbackReply(feedback_id=ticket_id, from_support=False, message=email))
        session.add(FeedbackAttachment(feedback_id=ticket_id, filename="photo.jpg", mime_type="image/jpeg",
                                       content=b"private", size=7))
        session.add(ProductReview(user_id=owner_id, product_id=product.id, rating=5, text="Хороший чай",
                                  pros="Аромат", cons="Цена", image_url="/media/tea.jpg"))
        session.add(Favorite(user_id=owner_id, product_id=product.id))
        session.add(CartItem(cart_id=cart_id, product_id=product.id, name=product.name, quantity=1,
                             unit=product.unit, price=product.price, total_price=product.price))
        order_ids = []
        for status, amount in (("paid", Decimal("100.10")), ("partial_refunded", Decimal("250.25"))):
            order = Order(
                user_id=owner_id, order_number=uuid4().hex, status="completed", payment_status=status,
                payment_method="online", delivery_type="delivery", address_id=address.id,
                customer_name=user.name, customer_phone=phone, customer_email=email, comment=phone,
                subtotal=amount, final_price=amount, items_count=1, created_date=datetime(2050, 2, 1, 12, tzinfo=UTC),
            )
            session.add(order)
            await session.flush()
            order_ids.append(order.id)
            session.add(OrderStatusHistory(order_id=order.id, status=order.status, comment=email))
            session.add(OrderItem(
                order_id=order.id, product_id=product.id, product_name=product.name, product_slug=product.slug,
                quantity=1, unit=product.unit, product_type="piece", price=amount, total_price=amount, final_price=amount,
            ))
            payment = Payment(order_id=order.id, amount=amount, status="succeeded", provider="yookassa",
                              provider_payment_id=uuid4().hex)
            session.add(payment)
            await session.flush()
            if status == "partial_refunded":
                session.add(Refund(payment_id=payment.id, amount=Decimal("50.05"), status="succeeded",
                                   currency="RUB", provider_refund_id=uuid4().hex))
        ticket.order_id = order_ids[-1]
        log = IntegrationLog(
            system="1c", entity_type="orders", entity_id=order_ids[-1], action="manual_sync_order", status="success",
            request_payload={"customer": {"phone": phone}, "delivery": {"address": "Мира 1"}, "total": "250.25"},
        )
        session.add(log)
        await session.flush()
        log_id, payload, order_updated_at = log.id, log.request_payload, order.updated_date
        original_order = await admin_order(session, redis, order_ids[-1])
        before = await analytics(session, redis)
        await UserService().delete_current_user_account(
            session=session, redis_service=redis, user_cache_service=UserCacheService(),
            auth_cache_service=AuthCacheService(), profile_cache_service=ProfileCacheService(),
            auth_service=auth, user_repository=UserRepository(), user_id=owner_id, access_token=None,
            data=UserMeDeleteRequest(password="StrongPassword123", confirm=True),
        )
        session.expire_all()
        after = await analytics(session, redis)
        assert after.financial == before.financial
        assert after.financial.orders_count == 2
        assert after.financial.total_revenue == Decimal("350.35")
        assert after.financial.refunds_amount == Decimal("50.05")
        assert after.financial.net_revenue == Decimal("300.30")
        assert after.sales_timeline == before.sales_timeline
        assert after.payment_breakdown == before.payment_breakdown
        assert after.delivery_breakdown == before.delivery_breakdown
        assert after.retention_cohorts == before.retention_cohorts
        assert after.status_funnel == before.status_funnel
        assert after.top_products == before.top_products
        assert after.customers.average_ltv == before.customers.average_ltv
        assert after.customers.repeat_customers == before.customers.repeat_customers
        assert after.customers.total_customers == before.customers.total_customers - 1
        assert after.rfm_segments == before.rfm_segments
        assert await AddressRepository().get_by_user_id(session=session, user_id=owner_id) == []
        assert await session.get(Address, unused_id) is None
        archived = await session.get(Address, address_id)
        assert archived.is_deleted and not archived.is_default
        for model in (Cart, Favorite):
            assert await session.scalar(select(model.id).where(model.user_id == owner_id)) is None
        assert await session.scalar(select(CartItem.id).where(CartItem.cart_id == cart_id)) is None
        assert await session.scalar(select(Cart.id).where(Cart.user_id == other_id))
        assert await session.scalar(select(Favorite.id).where(Favorite.user_id == other_id))
        feedback = FeedbackRepository()
        ticket = await feedback.get_by_id(session=session, feedback_id=ticket_id)
        assert (ticket.name, ticket.email, ticket.phone, ticket.message) == (name, email, phone, phone)
        assert ticket.replies[0].message == email and ticket.order_number == original_order.order_number
        attachment_id = ticket.attachments[0].id
        attachment = await feedback.get_attachment(
            session=session, feedback_id=ticket_id, attachment_id=attachment_id, owner_id=None,
        )
        assert attachment.content == b"private"
        reviews = ReviewService()
        repo = ProductReviewRepository()
        public = await reviews.get_product_reviews(session=session, review_repository=repo, product_id=product_id)
        admin = await reviews.get_all_reviews(session=session, review_repository=repo, review_id=public.items[0].id)
        for review in (public.items[0], admin.items[0]):
            assert review.user_name == "Удалённый аккаунт"
            assert (review.rating, review.text, review.pros, review.cons) == (5, "Хороший чай", "Аромат", "Цена")
            assert review.image_url == "/media/tea.jpg"
        assert await admin_order(session, redis, order_ids[-1]) == original_order
        assert original_order.address.street == "Мира" and original_order.customer.phone == phone
        for order_id in order_ids:
            saved = await session.get(Order, order_id)
            assert saved.user_id == owner_id and saved.customer_name == name
            assert saved.customer_phone == phone and saved.customer_email == email
            assert saved.address_id == address_id and saved.comment == phone
            history = await session.scalar(select(OrderStatusHistory).where(OrderStatusHistory.order_id == order_id))
            assert history.status == "completed" and history.comment == email
        assert (await session.get(Order, order_ids[-1])).updated_date == order_updated_at
        assert (await session.get(IntegrationLog, log_id)).request_payload == payload
        for login in (phone, email):
            assert await auth._get_user_by_login(session=session, login=login) is None

        access = CustomerAccessService(session, redis, auth)
        access.policy = AsyncMock(return_value=SimpleNamespace(
            registration=["sms"], login=["sms"], recovery=[], required_fields=[],
        ))
        redis.get.return_value = json.dumps({
            "step": "register", "method": "sms", "channel": "app", "login": phone, "user_id": None,
        })
        redis.consume_if_equal.return_value = True
        result = await access.complete(
            AccessComplete(ticket="t" * 40, name="Иван", agreed_to_privacy=True, email=email), "127.0.0.1",
        )
        assert result.user.id != owner_id
        assert (await auth._get_user_by_login(session=session, login=email)).id == result.user.id
        for model in (Order, Address, Cart, Favorite, ProductReview):
            assert await session.scalar(select(model.id).where(model.user_id == result.user.id)) is None
        assert await feedback.get_by_id(session=session, feedback_id=ticket_id, owner_id=result.user.id) is None
        assert await feedback.get_attachment(
            session=session, feedback_id=ticket_id, attachment_id=attachment_id, owner_id=result.user.id,
        ) is None
        redis.get.return_value = None
        assert await admin_order(session, redis, order_ids[-1]) == original_order
