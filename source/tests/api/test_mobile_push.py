import asyncio
from secrets import token_hex
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import requests
from sqlalchemy import select, text

from source.api.api_v1.views.mobile_push import Campaign, enqueue_campaign
from source.config.settings import settings
from source.db.models import (
    Cart,
    CartItem,
    Favorite,
    Feedback,
    FeedbackAttachment,
    FeedbackReply,
    LoyaltyTransaction,
    Notification,
    Order,
    PickupPoint,
    Product,
    PromoCode,
    PushDevice,
    PushJob,
    StockAlert,
    StoreSettings,
    User,
)
from source.db.models.choises.enum import UserRole
from source.repositories.notification import NotificationRepository
from source.schemas.pydantic.notifications import NotificationQueryParams
from source.services import mobile_push
from source.services.auth import AuthService
from source.services.notifications import NotificationService
from source.tests.api import test_profile_address_concurrency, test_staff_operation_boundaries

address_database = test_profile_address_concurrency.address_database
staff_api = test_staff_operation_boundaries.staff_api


async def request(api, method, path, token=None, data=None, expected=200):
    response = await asyncio.to_thread(
        requests.request,
        method,
        api + "/api/" + path,
        headers={"Authorization": "Bearer " + token} if token else {},
        json=data,
        timeout=10,
    )
    assert response.status_code == expected, (path, response.status_code)
    return response.json() if response.content else None


@pytest.mark.asyncio
async def test_device_lifecycle_and_permissions(address_database, staff_api):
    factory, uid = address_database
    api, admin = staff_api
    async with factory.begin() as s:
        user = await s.get(User, uid)
        first = await AuthService().issue_session(session=s, user=user)
        second = await AuthService().issue_session(session=s, user=user)
    path = "notifications/devices"
    a = dict(
        refresh_token=first.refresh_token,
        token=token_hex(16),
        installation=token_hex(32),
        allowed=False,
        platform="android",
    )
    b = dict(
        refresh_token=second.refresh_token,
        token=token_hex(16),
        installation=token_hex(32),
        allowed=True,
        platform="ios",
    )
    await request(api, "PUT", path, None, a, 401)
    await request(api, "PUT", path, admin, a, 403)
    await request(api, "PUT", path, first.access_token, {**a, "platform": "other"}, 400)
    await request(api, "GET", "admin/notifications/push", first.access_token, expected=403)
    stats = await request(api, "GET", "admin/notifications/push", admin)
    assert stats["support_staff"] >= stats["support_global_staff"] >= 0
    assert stats["support_customers"] >= stats["customers"]
    await request(api, "PATCH", "admin/notifications/push", admin, {**stats["options"], "cart_minutes": -1}, 400)
    await request(api, "PATCH", "admin/notifications/push", admin, stats["options"])
    for mode in ("test", "campaign"):
        payload = dict(request_id=str(uuid4()), title="Test", body="Test")
        await request(api, "POST", "admin/notifications/push/" + mode, first.access_token, payload, 403)
    await request(api, "PUT", path, first.access_token, a, 204)
    await request(api, "PUT", path, second.access_token, b, 204)
    async with factory.begin() as s:
        s.add(Notification(user_id=uid, type="payment", title="Оплата", message="Принята"))
        await s.flush()
        assert len((await s.scalars(select(PushJob).where(PushJob.user_id == uid))).all()) == 1
        device = await s.scalar(select(PushDevice).where(PushDevice.token == a["token"]))
        assert not device.allowed
        device_id = device.id
    a.update(allowed=True, token=token_hex(16))
    await request(api, "PUT", path, first.access_token, a, 204)
    await request(api, "PUT", path, first.access_token, a, 204)
    rotated = await request(api, "POST", "auth/refresh", data={"refresh_token": first.refresh_token})
    async with factory.begin() as s:
        s.add(Notification(user_id=uid, type="order_status", title="Заказ", message="Собран"))
        await s.flush()
        assert len((await s.scalars(select(PushJob).where(PushJob.user_id == uid))).all()) == 3
        assert (await s.get(PushDevice, device_id)).token == a["token"]
    await request(api, "POST", "auth/logout", rotated["access_token"], {"refresh_token": rotated["refresh_token"]})
    async with factory.begin() as s:
        assert await s.get(PushDevice, device_id) is None
        assert len((await s.scalars(select(PushJob).where(PushJob.user_id == uid))).all()) == 2
    await request(api, "POST", path + "/revoke", data={"installation": b["installation"]}, expected=204)
    async with factory.begin() as s:
        assert not await s.scalar(select(PushJob.id).where(PushJob.user_id == uid))


@pytest.mark.asyncio
async def test_event_outbox_with_mock_fcm(address_database, monkeypatch):
    factory, uid = address_database
    monkeypatch.setattr(settings.fcm, "project_id", "mock")
    monkeypatch.setattr(settings.web_push, "enabled", False)
    sent = []

    def send(job):
        sent.append(mobile_push.fcm_payload(job)["message"])
        return "sent"

    monkeypatch.setattr(mobile_push, "send_fcm", send)
    async with factory() as s:
        # All fixture mutations and job processing are rolled back together.
        await s.execute(text("UPDATE push_jobs SET status='skipped' WHERE status='pending'"))
        owner = await s.get(User, uid)
        owner.marketing_consent = True
        pair = await AuthService().issue_session(session=s, user=owner)
        refresh = await AuthService()._get_refresh_token(session=s, refresh_token=pair.refresh_token)
        device = PushDevice(
            refresh_id=refresh.id, installation=token_hex(32), token=token_hex(16), platform="android", allowed=True
        )
        product = Product(
            name="Тест",
            slug=uuid4().hex,
            price=120,
            unit="шт",
            stock_quantity=4,
            preview_image_url="https://example.org/product.png",
        )
        cart = Cart(user_id=uid)
        thread = Feedback(user_id=uid, name="Тест", subject="Тест", message="Тест")
        s.add_all([device, product, cart, thread])
        await s.flush()
        item = CartItem(
            cart_id=cart.id, product_id=product.id, name=product.name, price=120, quantity=1, total_price=120, unit="шт"
        )
        s.add_all(
            [
                Favorite(user_id=uid, product_id=product.id),
                item,
                StockAlert(user_id=uid, product_id=product.id),
                PromoCode(code=uuid4().hex, discount_type="percent", discount_value=5, show_in_app=True),
                FeedbackReply(feedback_id=thread.id, message="Приватный ответ", from_support=True),
                FeedbackReply(feedback_id=thread.id, message="Вопрос", from_support=False),
                LoyaltyTransaction(user_id=uid, amount=40, transaction_type="accrual", description="Тест"),
                Notification(user_id=uid, type="payment", title="Оплата", message="Принята"),
            ]
        )
        await s.flush()
        await mobile_push.plan_price_drops(s)
        product.price = 99
        await s.flush()
        await s.execute(text("UPDATE push_policy SET cart_minutes=30"))
        await mobile_push.plan_pushes(s)
        assert not await s.scalar(select(PushJob.id).where(PushJob.kind == "cart", PushJob.user_id == uid))
        await s.execute(
            text("UPDATE carts SET push_changed_at=now()-interval '31 minutes' WHERE id=:id"), {"id": cart.id}
        )
        await mobile_push.plan_pushes(s)
        await mobile_push.plan_pushes(s)
        campaign = Campaign(request_id=uuid4(), title="Акция", body="Скидка", product_id=product.id)
        assert (await enqueue_campaign(s, owner, campaign, test=False)).queued >= 1
        assert (await enqueue_campaign(s, owner, campaign, test=False)).queued == 0
        coupon = await s.scalar(select(PushJob).where(PushJob.kind == "coupons", PushJob.user_id == uid))
        assert coupon.url == f"/cart?coupon={coupon.event.split(':')[1]}#promo-code"
        assert "5%" in coupon.body
        kinds = (await s.scalars(select(PushJob.kind).where(PushJob.user_id == uid))).all()
        assert sorted(kinds) == sorted(
            ["cart", "prices", "stock", "support", "loyalty", "inbox", "coupons", "campaign"]
        )
        owner.marketing_consent = False
        await s.flush()
        while await mobile_push.deliver_next(s):
            pass
        messages = [m for m in sent if m["fid"] == device.token]
        assert {m["data"]["kind"] for m in messages} == {"prices", "stock", "support", "loyalty", "inbox"}
        inbox = next(m["data"] for m in messages if m["data"]["kind"] == "inbox")
        assert inbox["notice_id"].isdigit()
        assert inbox["url"] == f"/profile/notifications?notice={inbox['notice_id']}"
        assert "Приватный ответ" not in str(messages)
        assert any(m["android"]["notification"].get("image") == product.preview_image_url for m in messages)
        assert not await mobile_push.deliver_next(s)


@pytest.mark.asyncio
async def test_old_logout_cannot_remove_new_owner(address_database, staff_api):
    factory, uid = address_database
    api, _ = staff_api
    async with factory.begin() as s:
        old = await AuthService().issue_session(session=s, user=await s.get(User, uid))
        other = await s.scalar(
            select(User).where(
                User.id != uid, User.is_active.is_(True), User.is_deleted.is_(False), User.role == "customer"
            )
        )
        assert other is not None
        new = await AuthService().issue_session(session=s, user=other)
    path = "notifications/devices"
    fid = token_hex(16)
    first, second = token_hex(32), token_hex(32)
    try:
        for pair, key in [(old, first), (new, second)]:
            await request(
                api,
                "PUT",
                path,
                pair.access_token,
                dict(
                    refresh_token=pair.refresh_token,
                    token=fid,
                    installation=key,
                    allowed=True,
                    platform="ios",
                ),
                204,
            )
        await request(api, "POST", path + "/revoke", data={"installation": first}, expected=204)
        async with factory() as s:
            current = await s.scalar(
                text("""SELECT user_id FROM push_targets JOIN push_devices d
                ON d.id=device_id WHERE token=:token"""),
                {"token": fid},
            )
            assert current == other.id
    finally:
        await request(api, "POST", "auth/logout", new.access_token, {"refresh_token": new.refresh_token})


@pytest.mark.asyncio
async def test_worker_rechecks_cart_and_retries_only_transient_errors(address_database, monkeypatch):
    factory, uid = address_database
    monkeypatch.setattr(settings.fcm, "project_id", "mock")
    monkeypatch.setattr(settings.web_push, "enabled", False)
    attempts = []

    def sender(job):
        attempts.append(job.kind)
        return "retry" if len(attempts) == 1 else "unregistered"

    monkeypatch.setattr(mobile_push, "send_fcm", sender)
    async with factory() as s:
        await s.execute(text("UPDATE push_jobs SET status='skipped' WHERE status='pending'"))
        owner = await s.get(User, uid)
        owner.marketing_consent = True
        pair = await AuthService().issue_session(session=s, user=owner)
        refresh = await AuthService()._get_refresh_token(session=s, refresh_token=pair.refresh_token)
        device = PushDevice(
            refresh_id=refresh.id, installation=token_hex(32), token=token_hex(16), platform="ios", allowed=True
        )
        s.add(device)
        await s.flush()
        for kind in ("cart", "test"):
            s.add(
                PushJob(
                    device_id=device.id, user_id=uid, event=uuid4().hex, kind=kind, title="Test", body="Test", url="/"
                )
            )
        await s.flush()
        assert await mobile_push.deliver_next(s)
        assert await mobile_push.deliver_next(s)
        assert not await mobile_push.deliver_next(s)
        assert attempts == ["test"]
        await s.execute(text("UPDATE push_jobs SET due=now() WHERE user_id=:id"), {"id": uid})
        assert await mobile_push.deliver_next(s)
        assert attempts == ["test", "test"]
        assert not await s.scalar(select(PushDevice.id).where(PushDevice.id == device.id))


@pytest.mark.asyncio
async def test_web_campaign_requires_consent_and_carries_image(address_database, monkeypatch):
    from source.db.models.push_subscription import PushSubscription
    from source.repositories.push_subscription import PushSubscriptionRepository

    factory, uid = address_database
    monkeypatch.setattr(settings.web_push, "enabled", True)
    monkeypatch.setattr(settings.web_push, "vapid_public_key", "mock")
    monkeypatch.setattr(settings.web_push, "vapid_private_key", "mock")
    monkeypatch.setattr(settings.fcm, "project_id", "")
    async with factory() as s:
        await s.execute(text("UPDATE push_jobs SET status='skipped' WHERE status='pending'"))
        owner = await s.get(User, uid)
        owner.marketing_consent = False
        sub = PushSubscription(
            user_id=uid, endpoint=f"https://fcm.googleapis.com/fcm/send/{uuid4().hex}", auth="fixture", p256dh="fixture"
        )
        s.add(sub)
        await s.flush()
        campaign = Campaign(request_id=uuid4(), title="Акция", body="Тест", image="https://example.org/a.png")
        assert sub not in await PushSubscriptionRepository().get_all_active(session=s, marketing_only=True)
        await enqueue_campaign(s, owner, campaign, test=False)
        assert not await s.scalar(select(PushJob.id).where(PushJob.user_id == uid))
        owner.marketing_consent = True
        await s.flush()
        await enqueue_campaign(s, owner, campaign, test=False)
        calls = []

        async def send(self, **kwargs):
            calls.append(kwargs)
            return True

        monkeypatch.setattr(mobile_push.WebPushService, "send_to_subscription", send)
        while await mobile_push.deliver_next(s):
            pass
        messages = [i for i in calls if i["subscription"].id == sub.id]
        assert len(messages) == 1 and messages[0]["image"] == campaign.image


@pytest.mark.asyncio
async def test_favorite_follows_store_price_and_temporary_discounts(address_database, monkeypatch):
    from source.db.models import Discount, ProductStock
    from source.repositories.favorite import FavoriteRepository

    factory, uid = address_database
    monkeypatch.setattr(settings.fcm, "project_id", "mock")
    monkeypatch.setattr(settings.web_push, "enabled", False)
    monkeypatch.setattr(mobile_push, "send_fcm", lambda job: pytest.fail("Expired offer delivered"))
    async with factory() as s:
        await s.execute(text("UPDATE push_jobs SET status='skipped' WHERE status='pending'"))
        owner = await s.get(User, uid)
        pair = await AuthService().issue_session(session=s, user=owner)
        refresh = await AuthService()._get_refresh_token(session=s, refresh_token=pair.refresh_token)
        s.add(
            PushDevice(
                refresh_id=refresh.id, installation=token_hex(32), token=token_hex(16), allowed=True, platform="android"
            )
        )
        store_id = await s.scalar(select(PickupPoint.id).limit(1))
        assert store_id
        s.info["store_id"] = store_id
        item = Product(name="Тест", slug=uuid4().hex, price=300, unit="шт")
        s.add(item)
        await s.flush()
        s.add(ProductStock(product_id=item.id, pickup_point_id=store_id, price=200, stock_quantity=5))
        await s.flush()
        favorite = await FavoriteRepository().create(session=s, user_id=uid, product_id=item.id)
        assert favorite.last_push_price == 200
        item.price = 100
        await s.flush()
        await mobile_push.plan_price_drops(s)
        assert not await s.scalar(select(PushJob.id).where(PushJob.user_id == uid))
        offer = Discount(
            name="Тест", type="product", discount_type="percent", discount_value=20, applicable_product_id=item.id
        )
        s.add(offer)
        await s.flush()
        await mobile_push.plan_price_drops(s)
        job = await s.scalar(select(PushJob).where(PushJob.user_id == uid))
        assert job and "200,00 ₽ → 160,00 ₽" in job.body
        offer.is_active = False
        await s.flush()
        assert await mobile_push.deliver_next(s)
        await s.refresh(job)
        assert job.status == "skipped"


@pytest.mark.asyncio
async def test_banner_dispatch_once_to_eligible_devices(address_database, monkeypatch):
    from source.db.models.banner import Banner
    from source.repositories.banner import BannerRepository

    factory, uid = address_database
    monkeypatch.setattr(settings.fcm, "project_id", "mock")
    monkeypatch.setattr(settings.web_push, "enabled", False)
    sent = []
    monkeypatch.setattr(mobile_push, "send_fcm", lambda job: sent.append(mobile_push.fcm_payload(job)["message"]) or "sent")
    async with factory() as s:
        await s.execute(text("UPDATE push_jobs SET status='skipped' WHERE status='pending'"))
        owner = await s.get(User, uid)
        owner.marketing_consent = True
        for allowed in (True, True, False):
            pair = await AuthService().issue_session(session=s, user=owner)
            refresh = await AuthService()._get_refresh_token(session=s, refresh_token=pair.refresh_token)
            s.add(PushDevice(refresh_id=refresh.id, installation=token_hex(32), token=token_hex(16),
                             platform="android", allowed=allowed))
        banner = Banner(title="Обложка", push_title="Сегодня", push_body="Скидки", link="/discounts", is_active=False)
        s.add(banner)
        await s.flush()
        await mobile_push.plan_banner_pushes(s)
        await s.refresh(banner)
        assert not banner.push_sent
        banner.is_active = True
        await s.flush()
        await s.refresh(banner)
        draft_version = banner.updated_date
        await mobile_push.plan_banner_pushes(s)
        await s.refresh(banner)
        published_version = banner.updated_date
        assert banner.push_sent and published_version != draft_version
        await mobile_push.plan_banner_pushes(s)
        await s.refresh(banner)
        assert banner.updated_date == published_version
        event = f"banner:{banner.id}"
        jobs = (await s.scalars(select(PushJob).where(PushJob.event == event, PushJob.user_id == uid))).all()
        assert len(jobs) == 2
        await mobile_push.deliver_next(s)
        owner.marketing_consent = False
        await s.flush()
        await mobile_push.deliver_next(s)
        assert len(sent) == 1
        assert sent[0]["notification"] == {"title": "Сегодня", "body": "Скидки"}
        assert sent[0]["data"]["banner_id"] == str(banner.id)
        assert sent[0]["data"]["url"] == "/discounts"
        repository = BannerRepository()
        for _ in range(2):
            assert await repository.track_click(session=s, banner_id=banner.id, placement="push", visitor_key=f"u:{uid}")
        stats = (await repository.click_stats(s, [banner.id]))[banner.id]
        assert (stats["push"], stats["push_unique"]) == (2, 1)


@pytest.mark.asyncio
async def test_banner_push_rechecks_selected_store(address_database, monkeypatch):
    from source.db.models.banner import Banner
    from source.db.models.pickup_point import PickupPoint

    factory, uid = address_database
    monkeypatch.setattr(settings.fcm, "project_id", "mock")
    monkeypatch.setattr(settings.web_push, "enabled", False)
    sent = []
    monkeypatch.setattr(mobile_push, "send_fcm", lambda job: sent.append(mobile_push.fcm_payload(job)["message"]) or "sent")
    async with factory() as s:
        await s.execute(text("UPDATE push_jobs SET status='skipped' WHERE status='pending'"))
        owner = await s.get(User, uid)
        owner.marketing_consent = True
        first, second = PickupPoint(name="First"), PickupPoint(name="Second")
        s.add_all([first, second])
        await s.flush()
        devices = []
        for store_id in (first.id, first.id, second.id, None):
            pair = await AuthService().issue_session(session=s, user=owner)
            refresh = await AuthService()._get_refresh_token(session=s, refresh_token=pair.refresh_token)
            devices.append(PushDevice(refresh_id=refresh.id, installation=token_hex(32), token=token_hex(16),
                                      platform="android", allowed=True, store_id=store_id))
        banner = Banner(title="Local", push_title="Today", push_body="Sale", store_id=first.id)
        s.add_all([banner, *devices])
        await s.flush()
        await mobile_push.plan_banner_pushes(s)
        jobs = await s.scalars(select(PushJob.device_id).where(PushJob.event == f"banner:{banner.id}"))
        assert set(jobs) == {devices[0].id, devices[1].id}
        devices[0].store_id = second.id
        await s.flush()
        await mobile_push.deliver_next(s)
        await mobile_push.deliver_next(s)
        assert [message["fid"] for message in sent] == [devices[1].token]
        assert sent[0]["data"]["store_id"] == str(first.id)

async def add_device(session, owner):
    pair = await AuthService().issue_session(session=session, user=owner)
    refresh = await AuthService()._get_refresh_token(session=session, refresh_token=pair.refresh_token)
    device = PushDevice(
        refresh_id=refresh.id, installation=token_hex(32), token=token_hex(16), platform="ios", allowed=True,
    )
    session.add(device)
    await session.flush()
    return device


@pytest.mark.asyncio
async def test_media_library_recognizes_campaign_photos_once_without_exposing_recipient_data(address_database):
    from source.db.models.upload import Upload
    from source.repositories.upload import UploadRepository

    factory, uid = address_database
    async with factory() as s:
        files = [
            Upload(url=f"/media/banner/{name}.webp", stored_filename=f"banner/{name}.webp",
                   original_filename=f"{name}.webp", mime_type="image/webp", size=123, storage_type="local")
            for name in ("snow", "fruits", "unused")
        ]
        s.add_all(files)
        await s.flush()
        for url in (files[0].url, files[0].url, "https://shop.example.org" + files[1].url + "?v=2#picture"):
            s.add(Notification(user_id=uid, type="campaign", title="Дегустация", message="Ждём вас", image_url=url))
        await s.flush()
        uploads = UploadRepository()
        assert await uploads.campaign_image_ids(session=s, file_ids=[f.id for f in files]) == {files[0].id, files[1].id}
        assert await uploads.campaign_image_ids(session=s, file_ids=[files[2].id]) == set()


@pytest.mark.asyncio
async def test_greeting_is_personal_and_once_per_customer_even_on_two_devices(address_database, monkeypatch):
    factory, uid = address_database
    monkeypatch.setattr(settings.fcm, "project_id", "mock")
    monkeypatch.setattr(settings.web_push, "enabled", False)
    async with factory() as s:
        owner = await s.get(User, uid)
        owner.marketing_consent = True
        opt_out = User(name="No", phone="+7994" + str(uuid4().int % 10**7).zfill(7), password_hash="unused")
        s.add(opt_out)
        await s.flush()
        await add_device(s, owner)
        await add_device(s, owner)
        await add_device(s, opt_out)
        monkeypatch.setattr(settings.fcm, "media_origin", "https://shop.example.org")
        body = Campaign(
            request_id=uuid4(), title="С Новым годом!", body="Спасибо, что вы с нами!",
            destination="message", image="/media/banner/winter.webp",
        )
        users = set()
        result = await enqueue_campaign(s, owner, body, test=False, inbox_users=users)
        assert result.queued >= 2 and uid in users and opt_out.id not in users
        assert (await enqueue_campaign(s, owner, body, test=False)).queued == 0
        inbox = (await s.scalars(select(Notification).where(Notification.user_id.in_([uid, opt_out.id])))).one()
        assert (inbox.user_id, inbox.title, inbox.message) == (uid, body.title, body.body)
        jobs = (await s.scalars(select(PushJob).where(PushJob.user_id.in_([uid, opt_out.id])))).all()
        assert len(jobs) == 2
        assert all(job.kind == "campaign" and job.url == f"/profile/notifications?notice={inbox.id}" for job in jobs)
        assert all(job.image == "https://shop.example.org/media/banner/winter.webp" for job in jobs)
        repository = NotificationRepository()
        messages = await repository.get_by_user_id(session=s, user_id=uid, query=NotificationQueryParams(type="campaign"))
        assert len(messages) == 1 and messages[0].image_url == body.image
        opened = await NotificationService().mark_as_read(
            session=s, user=owner, notification_id=inbox.id, notification_repository=repository,
            redis_service=None, notification_cache_service=None,
        )
        assert opened.is_read and opened.image_url == body.image
        assert not await s.scalar(select(PushJob.id).where(PushJob.user_id == opt_out.id))
        preview = body.model_copy(update={"request_id": uuid4()})
        assert (await enqueue_campaign(s, owner, preview, test=True)).queued == 2
        assert len((await s.scalars(select(Notification).where(Notification.user_id == uid))).all()) == 1


@pytest.mark.asyncio
async def test_staff_pushes_match_role_store_and_latest_status(address_database, monkeypatch):
    factory, uid = address_database
    monkeypatch.setattr(settings.fcm, "project_id", "mock")
    monkeypatch.setattr(settings.web_push, "enabled", False)
    sent = []
    monkeypatch.setattr(mobile_push, "send_fcm", lambda job: sent.append(job) or "sent")
    async with factory() as s:
        await s.execute(text("UPDATE push_jobs SET status='skipped' WHERE status='pending'"))
        await s.execute(text("UPDATE notification_settings SET notify_admin_new_order=true"))
        store = await s.scalar(select(PickupPoint.id).limit(1))
        other = PickupPoint(name="Не тот магазин")
        s.add(other)
        await s.flush()

        async def staff(role, branch=store):
            user = User(role=role, name="Staff", phone="+7994" + str(uuid4().int % 10**7).zfill(7),
                        password_hash="unused", assigned_pickup_point_id=branch)
            s.add(user)
            await s.flush()
            await add_device(s, user)
            return user

        admin = await staff(UserRole.ADMIN, None)
        manager = await staff(UserRole.MANAGER)
        picker = await staff(UserRole.PICKER)
        courier = await staff(UserRole.COURIER)
        elsewhere = await staff(UserRole.MANAGER, other.id)
        editor = await staff(UserRole.CONTENT_MANAGER)
        customer = await s.get(User, uid)
        await add_device(s, customer)
        order = Order(user_id=uid, order_number="TEMP", status="new", delivery_type="delivery", final_price=219,
                      customer_name="Скрыто", customer_phone=customer.phone, fulfilling_store_id=store)
        s.add(order)
        await s.flush()
        order.order_number = f"TEST-{order.id}"
        await s.flush()
        recipients = {admin.id, manager.id, picker.id, courier.id, elsewhere.id, editor.id, uid}
        jobs = (await s.scalars(select(PushJob).where(PushJob.user_id.in_(recipients)))).all()
        assert {j.user_id for j in jobs} == {admin.id, manager.id} and len(jobs) == 2
        manager.assigned_pickup_point_id = other.id
        await s.flush()

        async def drain():
            sent.clear()
            while await mobile_push.deliver_next(s):
                pass
            return [job for job in sent if job.user_id in recipients]

        new = await drain()
        assert [(j.user_id, j.url) for j in new] == [(admin.id, f"/admin/orders/{order.id}")]
        assert order.order_number in new[0].title and "219" in new[0].body
        assert customer.phone not in new[0].body and "Скрыто" not in new[0].body
        order.status = "confirmed"
        await s.flush()
        assert [(j.user_id, j.url) for j in await drain()] == [(picker.id, f"/admin/orders/assembly?order={order.id}")]
        order.status = "assembled"
        await s.flush()
        assert [(j.user_id, j.url) for j in await drain()] == [(courier.id, f"/admin/orders/courier?order={order.id}")]
        thread = Feedback(user_id=uid, order_id=order.id, name="Тест", subject="Тайна", message="Секрет")
        s.add(thread)
        await s.flush()
        alert = await drain()
        assert [(j.user_id, j.url) for j in alert] == [(admin.id, f"/admin/feedback?ticket={thread.id}")]
        assert "Секрет" not in alert[0].body and "Тайна" not in alert[0].title + alert[0].body
        notification = mobile_push.fcm_payload(alert[0])["message"]["notification"]
        assert notification["title"] == f"{order.order_number} · Новый вопрос"
        assert f"POB-{thread.id:06}" in notification["body"]
        assert "Тайна" not in str(notification) and "Секрет" not in str(notification)
        s.add(FeedbackReply(feedback_id=thread.id, message="Приватная переписка", from_support=True))
        await s.flush()
        reply = await drain()
        assert [(j.user_id, j.url) for j in reply] == [(uid, f"/feedback?ticket={thread.id}")]
        assert "Приватная переписка" not in reply[0].body and "Тайна" not in reply[0].body

        config = await s.scalar(select(StoreSettings).order_by(StoreSettings.id).limit(1))
        if config is None:
            config = StoreSettings()
            s.add(config)
        config.mobile_home = dict(config.mobile_home or {}, support_topics=["Вопрос о доставке"])
        await s.flush()
        public = Feedback(user_id=uid, order_id=order.id, name="Тест", subject="Вопрос о доставке", message="Секрет")
        s.add(public)
        await s.flush()
        alert = await drain()
        assert len(alert) == 1 and "Вопрос о доставке" in alert[0].body and "Секрет" not in alert[0].body
        s.add(FeedbackReply(feedback_id=public.id, message="Секрет", from_support=True))
        await s.flush()
        reply = await drain()
        assert len(reply) == 1 and "Вопрос о доставке" in reply[0].body and "Секрет" not in reply[0].body
        customer_alert = mobile_push.fcm_payload(reply[0])["message"]["notification"]
        assert "Вопрос о доставке" in customer_alert["body"]
        assert "Секрет" not in str(customer_alert)
        s.add(FeedbackReply(feedback_id=public.id, message="Дополнение", from_support=False))
        await s.flush()
        followup = await drain()
        assert len(followup) == 1
        staff_alert = mobile_push.fcm_payload(followup[0])["message"]["notification"]
        assert staff_alert["title"] == f"{order.order_number} · Уточнение"
        assert "Дополнение" not in str(staff_alert) and "Вопрос о доставке" in staff_alert["body"]
        order.status = "cancelled"
        await s.flush()
        admin.role = UserRole.CONTENT_MANAGER
        await s.flush()
        assert await drain() == []


@pytest.mark.asyncio
async def test_cancelled_order_customer_and_staff_have_separate_private_pushes(address_database, monkeypatch):
    factory, uid = address_database
    monkeypatch.setattr(settings.fcm, "project_id", "mock")
    monkeypatch.setattr(settings.web_push, "enabled", False)
    sent = {}
    def capture(job):
        sent[job.user_id] = mobile_push.fcm_payload(job)["message"]
        return "sent"

    monkeypatch.setattr(mobile_push, "send_fcm", capture)
    async with factory() as s:
        await s.execute(text("UPDATE push_jobs SET status='skipped' WHERE status='pending'"))
        await s.execute(text("UPDATE notification_settings SET notify_customer_order_status=true"))
        admin = User(role=UserRole.ADMIN, name="Staff", phone="+7994" + str(uuid4().int % 10**7).zfill(7),
                     password_hash="unused")
        s.add(admin)
        customer = await s.get(User, uid)
        await add_device(s, admin)
        await add_device(s, customer)
        order = Order(user_id=uid, order_number="TEMP", status="new", delivery_type="pickup",
                      final_price=219, payment_status="unpaid", customer_name="Скрыто", customer_phone=customer.phone)
        s.add(order)
        await s.flush()
        order.order_number = f"TEST-{order.id}"
        await s.flush()
        order.status = "cancelled"
        await s.flush()
        order.cancelled_by = "customer"
        order.cancel_reason = "Личное сообщение"
        await NotificationService().notify_order_cancelled(
            session=s, order=order, notification_repository=NotificationRepository(),
            email_service=AsyncMock(), telegram_service=AsyncMock(),
        )
        while await mobile_push.deliver_next(s):
            pass
        buyer = sent[uid]
        staff = sent[admin.id]
        assert buyer["data"]["url"] == f"/profile/orders/{order.id}"
        assert staff["data"]["url"] == f"/admin/orders/{order.id}"
        inbox = await s.get(Notification, int(buyer["data"]["notice_id"]))
        assert order.cancel_reason in inbox.message
        for message in [buyer["notification"], staff["notification"]]:
            assert order.order_number in message["title"]
            assert "Самовывоз" in message["body"] and "219" in message["body"]
            assert "Личное" not in message["body"] and customer.phone not in message["body"]
        assert "Оплачивать заказ не нужно" in buyer["notification"]["body"]
        assert "Покупатель" in staff["notification"]["body"]
        assert "Оплаты нет" in staff["notification"]["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["open", "resolved", "removed", "unlinked"])
async def test_support_push_for_web_and_phone_uses_current_ticket_without_message_text(
    state, address_database, monkeypatch,
):
    from source.db.models.push_subscription import PushSubscription

    factory, uid = address_database
    monkeypatch.setattr(settings.fcm, "project_id", "mock")
    monkeypatch.setattr(mobile_push.WebPushService, "is_configured", staticmethod(lambda: True))
    web, phone = [], []

    async def send_web(_self, **data):
        web.append({key: data[key] for key in ("title", "body", "url")})
        return True

    monkeypatch.setattr(mobile_push.WebPushService, "send_to_subscription", send_web)
    monkeypatch.setattr(mobile_push, "send_fcm", lambda job: phone.append(mobile_push.fcm_payload(job)["message"]) or "sent")
    async with factory() as s:
        await s.execute(text("UPDATE push_jobs SET status='skipped' WHERE status='pending'"))
        customer = await s.get(User, uid)
        await add_device(s, customer)
        s.add(PushSubscription(
            user_id=uid, endpoint=f"https://fcm.googleapis.com/fcm/send/{uuid4().hex}", auth="fixture", p256dh="fixture",
        ))
        settings_row = await s.scalar(select(StoreSettings).order_by(StoreSettings.id).limit(1))
        if settings_row is None:
            settings_row = StoreSettings()
            s.add(settings_row)
        settings_row.mobile_home = dict(settings_row.mobile_home or {}, support_topics=["Другое"])
        thread = Feedback(user_id=uid, name="Пользователь", subject="Другое", message="Номер телефона")
        s.add(thread)
        await s.flush()
        s.add(FeedbackReply(feedback_id=thread.id, message="Секретный ответ", from_support=True))
        await s.flush()
        if state == "resolved":
            thread.status = "resolved"
        elif state == "removed":
            await s.delete(thread)
        elif state == "unlinked":
            thread.user_id = None
        await s.flush()
        while await mobile_push.deliver_next(s):
            pass
        if state in ("removed", "unlinked"):
            assert web == phone == []
            return
        assert len(web) == len(phone) == 1
        assert web[0] == {**phone[0]["notification"], "url": phone[0]["data"]["url"]}
        assert web[0]["url"] == f"/feedback?ticket={thread.id}"
        assert web[0]["title"] == f"Ответ поддержки · POB-{thread.id:06}"
        assert "закрыто" not in web[0]["body"]
        assert ("продолжить чат" in web[0]["body"]) == (state == "resolved")
        assert all(word not in str(web[0]) for word in ("Другое", "Секретный", "телефона", "Пользователь"))


@pytest.mark.asyncio
async def test_support_reach_counts_accounts_on_configured_channels_without_marketing_consent(address_database):
    from source.api.api_v1.views.mobile_push import push_reach
    from source.db.models.push_subscription import PushSubscription

    factory, uid = address_database
    async with factory() as s:
        async def counts(fcm=True, web=True):
            data = await push_reach(s, fcm=fcm, web=web)
            return data["support_customers"], data["support_staff"], data["support_global_staff"], data["customers"]

        initial = await counts()
        browser_only = await counts(fcm=False)
        store = PickupPoint(name="Проверка чата")
        s.add(store)
        await s.flush()

        async def staff(role, branch=None):
            employee = User(role=role, name="Staff", phone="+7994" + str(uuid4().int % 10**7).zfill(7),
                            password_hash="unused", assigned_pickup_point_id=branch)
            s.add(employee)
            await s.flush()
            await add_device(s, employee)
            return employee

        customer = await s.get(User, uid)
        customer.marketing_consent = False
        await add_device(s, customer)
        await add_device(s, customer)
        admin = await staff(UserRole.ADMIN)
        await staff(UserRole.MANAGER, store.id)
        await staff(UserRole.COURIER)
        await staff(UserRole.PICKER)
        for owner in (customer, admin):
            s.add(PushSubscription(user_id=owner.id, endpoint=f"https://fcm.googleapis.com/fcm/send/{uuid4().hex}",
                                   auth="fixture", p256dh="fixture"))
        await s.flush()
        assert await counts() == (initial[0] + 1, initial[1] + 2, initial[2] + 1, initial[3])
        assert await counts(fcm=False) == (browser_only[0] + 1, browser_only[1] + 1, browser_only[2] + 1, browser_only[3])
        assert await counts(fcm=False, web=False) == (0, 0, 0, 0)
        admin.is_blocked = True
        await s.flush()
        assert await counts() == (initial[0] + 1, initial[1] + 1, initial[2], initial[3])


@pytest.mark.asyncio
async def test_chat_push_counts_only_photos_of_the_matching_message(address_database, monkeypatch):
    factory, uid = address_database
    monkeypatch.setattr(settings.fcm, "project_id", "mock")
    monkeypatch.setattr(settings.web_push, "enabled", False)
    sent = []
    monkeypatch.setattr(mobile_push, "send_fcm", lambda job: sent.append(mobile_push.fcm_payload(job)["message"]) or "sent")
    async with factory() as s:
        await s.execute(text("UPDATE push_jobs SET status='skipped' WHERE status='pending'"))
        admin = User(role=UserRole.ADMIN, name="Admin", password_hash="unused",
                     phone="+7994" + str(uuid4().int % 10**7).zfill(7))
        s.add(admin)
        await s.flush()
        await add_device(s, admin)
        await add_device(s, await s.get(User, uid))
        thread = Feedback(user_id=uid, name="Пользователь", subject="Другое", message="Личное")
        s.add(thread)
        await s.flush()

        def photos(count):
            return [
                FeedbackAttachment(feedback_id=thread.id, filename="private.webp", mime_type="image/webp",
                                   content=b"private", size=7)
                for _ in range(count)
            ]

        s.add_all(photos(1))
        for source, count in [(True, 2), (False, 3), (True, 0)]:
            s.add(FeedbackReply(feedback_id=thread.id, from_support=source, message="" if count else "Личное",
                                attachments=photos(count)))
            await s.flush()
        while await mobile_push.deliver_next(s):
            pass
        staff_url = f"/admin/feedback?ticket={thread.id}"
        buyer_url = f"/feedback?ticket={thread.id}"
        assert [item["data"]["url"] for item in sent] == [staff_url, buyer_url, staff_url, buyer_url]
        texts = [item["notification"]["body"] for item in sent]
        assert "Покупатель прислал 1 фото" in texts[0]
        assert "Поддержка прислала 2 фото" in texts[1]
        assert "Покупатель прислал 3 фото" in texts[2]
        assert "фото" not in texts[3]
        assert all(word not in str(sent) for word in ("private", "Личное", "/attachments/", "image/webp"))
