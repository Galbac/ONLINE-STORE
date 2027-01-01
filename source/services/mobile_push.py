import asyncio
import time
from decimal import Decimal
from functools import lru_cache
from types import SimpleNamespace
from urllib.parse import urlsplit

import google.auth
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials
from sqlalchemy import func, select, text, update

from source.config.logging import logger
from source.config.settings import settings
from source.db.models.favorite import Favorite
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.repositories.product import ProductRepository
from source.db.models.push_subscription import PushSubscription
from source.repositories.push_subscription import PushSubscriptionRepository
from source.services.app_badge import badge_count
from source.services.notifications import cancellation_body
from source.services.web_push import WebPushService


def public_image(url):
    if not url:
        return None
    if url.startswith("/") and not url.startswith("//"):
        url = settings.fcm.media_origin + url
    try:
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.hostname and parts.username is None and len(url) <= 1000:
            return url
    except ValueError:
        pass
    return None


def _push_text(job) -> tuple[str, str]:
    if job.kind == "staff-order" and job.event.endswith(":cancelled") and getattr(job, "delivery_type", None):
        return job.title, cancellation_body(job, staff=True)
    if job.kind in {"support", "staff-feedback"} and getattr(job, "ticket_id", None):
        ticket = f"POB-{job.ticket_id:06}"
        order = job.ticket_order
        context = (f"{ticket}. " if order else "") + job.ticket_topic
        if photos := getattr(job, "ticket_photos", 0):
            sender = "Поддержка прислала" if job.kind == "support" else "Покупатель прислал"
            context += f"{sender} {photos} фото. "
        if job.kind == "support":
            title = f"Ответ по заказу {order}" if order else f"Ответ поддержки · {ticket}"
            action = (
                "Вопрос отмечен как решённый. Вы можете продолжить чат."
                if job.ticket_status == "resolved"
                else "Посмотрите в чате." if photos else "Прочитайте ответ поддержки в чате."
            )
        else:
            if job.event.endswith(":new"):
                title = f"{order or ticket} · Новый вопрос"
            else:
                title = f"{order or ticket} · Уточнение"
            action = "Ответьте покупателю в чате."
        return title, context + action
    return job.title, job.body


def fcm_payload(job):
    badge = getattr(job, "badge", None)
    if job.kind == "badge":
        return {"message": {"fid": job.token, "apns": {
            "headers": {"apns-collapse-id": "badge", "apns-push-type": "alert", "apns-expiration": str(int(time.time()) + 600)},
            "payload": {"aps": {"badge": badge}},
        }}}
    image = public_image(job.image)
    title, body = _push_text(job)
    notification = {"title": title[:80], "body": body[:200]}
    android = {"channel_id": "pobeda", "sound": "default", "tag": str(job.id)}
    apns = {
        "payload": {"aps": {"sound": "default"}},
        "headers": {"apns-expiration": str(int(time.time()) + 600), "apns-collapse-id": str(job.id)},
    }
    if badge is not None:
        apns["payload"]["aps"]["badge"] = badge
        android["notification_count"] = badge
    if image:
        android["image"] = image
        apns["fcm_options"] = {"image": image}
        apns["payload"]["aps"]["mutable-content"] = 1
    return {
        "message": {
            "fid": job.token,
            "notification": notification,
            "data": {
                **({"badge": str(badge)} if badge is not None else {}),
                "user_id": str(job.user_id), "url": job.url, "kind": job.kind, "id": str(job.id),
                **({"store_id": str(job.banner_store_id)} if getattr(job, "banner_store_id", None) else {}),
                **({"notice_id": job.event.removeprefix("inbox:")} if job.kind == "inbox" else {}),
                **({"banner_id": job.event.split(":", 1)[1]} if job.kind == "banner" else {}),
            },
            "android": {"priority": "high", "ttl": "600s", "notification": android},
            "apns": apns,
        }
    }


@lru_cache(maxsize=1)
def credentials():
    scopes = ["https://www.googleapis.com/auth/firebase.messaging"]
    if settings.fcm.credentials_file:
        return Credentials.from_service_account_file(settings.fcm.credentials_file, scopes=scopes)
    return google.auth.default(scopes=scopes)[0]


def send_fcm(job):
    url = f"https://fcm.googleapis.com/v1/projects/{settings.fcm.project_id}/messages:send"
    with AuthorizedSession(credentials(), refresh_timeout=8) as client:
        response = client.post(url, json=fcm_payload(job), timeout=10, allow_redirects=False)
    if response.status_code == 200:
        return "sent"
    if response.status_code == 404:
        details = response.json().get("error", {}).get("details", [])
        if any(detail.get("errorCode") == "UNREGISTERED" for detail in details):
            return "unregistered"
    return "retry" if response.status_code in (408, 429) or response.status_code >= 500 else "failed"


def price_snapshot():
    available = (
        func.coalesce(
            ProductStock.stock_quantity - ProductStock.reserved_quantity,
            Product.stock_quantity - Product.reserved_quantity,
        )
        >= Product.min_quantity
    )
    price, _, _ = ProductRepository.branch_prices()
    return (
        select(
            price.label("sale"),
            Favorite.id,
            Favorite.user_id,
            Favorite.last_push_price,
            Product.name,
            Product.slug,
            Product.preview_image_url,
            available.label("available"),
        )
        .select_from(Favorite)
        .join(Product, Product.id == Favorite.product_id)
        .outerjoin(
            ProductStock,
            ((ProductStock.product_id == Product.id) & (ProductStock.pickup_point_id == Favorite.store_id)),
        )
        .where(
            Product.is_active,
            Product.is_available,
            ~Product.is_deleted,
            Favorite.store_id.is_(None) | ProductStock.id.is_not(None),
        )
    )


async def plan_price_drops(session):
    # Reuse the catalog price, including offers that start without a product edit.
    targets = select(text("user_id")).select_from(text("push_targets"))
    prices = price_snapshot().where(Favorite.user_id.in_(targets)).cte("prices").prefix_with("MATERIALIZED")
    changed = (
        await session.execute(
            update(Favorite)
            .where(
                Favorite.id == prices.c.id,
                Favorite.last_push_price.is_distinct_from(prices.c.sale),
            )
            .values(last_push_price=prices.c.sale, updated_date=Favorite.updated_date)
            .returning(*prices.c)
            .execution_options(synchronize_session=False)
        )
    ).all()
    if not changed or not await session.scalar(text("SELECT prices FROM push_policy")):
        return
    drops = [
        dict(
            uid=row.user_id,
            favorite=row.id,
            amount=str(row.sale),
            message=f"{row.name[:140]} · " + f"{row.last_push_price:.2f} ₽ → {row.sale:.2f} ₽".replace(".", ","),
            url=f"/product/{row.slug}",
            image=row.preview_image_url,
        )
        for row in changed
        if row.available and row.last_push_price is not None and row.sale < row.last_push_price
    ]
    if drops:
        await session.execute(
            text("""
            INSERT INTO push_jobs(user_id,device_id,subscription_id,event,kind,title,body,url,image)
            SELECT user_id,device_id,subscription_id,
                   concat('price:',cast(:favorite AS bigint),':',txid_current(),':',cast(:amount AS text)),
                   'prices','Снижение цены в избранном',:message,:url,:image
            FROM push_targets WHERE user_id=:uid AND role='customer' ON CONFLICT DO NOTHING"""),
            drops,
        )


async def plan_banner_pushes(session):
    await session.execute(text("""
        WITH published AS (
            UPDATE banners SET push_sent=true, updated_date=clock_timestamp()
            WHERE NOT push_sent AND is_active AND push_title IS NOT NULL AND push_body IS NOT NULL
              AND (starts_at IS NULL OR starts_at<=now()) AND (ends_at IS NULL OR ends_at>now())
              AND (store_id IS NULL OR EXISTS (
                  SELECT 1 FROM pickup_points p WHERE p.id=banners.store_id AND p.is_active AND NOT p.is_deleted))
            RETURNING id, store_id, push_title, push_body, link, mobile_image_url, image_url
        )
        INSERT INTO push_jobs(user_id,device_id,event,kind,title,body,url,image)
        SELECT t.user_id,t.device_id,'banner:'||b.id,'banner',b.push_title,b.push_body,
               coalesce(nullif(b.link,''),'/catalog'),coalesce(b.mobile_image_url,b.image_url)
        FROM published b CROSS JOIN push_targets t
        JOIN push_devices d ON d.id=t.device_id
        WHERE (b.store_id IS NULL OR b.store_id=d.store_id) AND t.marketing_consent AND t.role='customer'
        ON CONFLICT DO NOTHING
    """))


async def plan_pushes(session):
    if not await session.scalar(text("SELECT pg_try_advisory_xact_lock(2051219107)")):
        return
    await session.execute(
        text("""DELETE FROM push_devices d USING refresh_tokens r
        WHERE r.id=d.refresh_id AND (r.revoked_at IS NOT NULL OR r.expires_at<=now())""")
    )
    await session.execute(text("DELETE FROM push_jobs WHERE created_at<now()-interval '7 days'"))
    await session.execute(
        text("""UPDATE push_jobs SET status='expired'
        WHERE status='pending' AND created_at<now()-interval '1 hour'""")
    )
    await plan_price_drops(session)
    await session.execute(
        text("""WITH due AS (
        SELECT c.id,c.user_id,c.push_changed_at,items.first_name,items.positions FROM carts c CROSS JOIN push_policy p
        CROSS JOIN LATERAL (
          SELECT i.name AS first_name, count(*) OVER () AS positions FROM cart_items i
          WHERE i.cart_id=c.id AND i.quantity>0 ORDER BY i.id LIMIT 1
        ) items
        WHERE p.cart_minutes>0 AND c.push_changed_at<=now()-make_interval(mins=>p.cart_minutes)
        AND c.push_changed_at>now()-make_interval(mins=>p.cart_minutes)-interval '1 hour'
    )
    INSERT INTO push_jobs(user_id,device_id,subscription_id,event,kind,title,body,url)
        SELECT t.user_id,device_id,subscription_id,'cart:'||c.id||':'||extract(epoch FROM c.push_changed_at),
          'cart','Заказ ещё не оформлен','В корзине «'||left(c.first_name,85)||'»'||
          CASE WHEN c.positions>1 THEN ' и другие товары' ELSE '' END||
          '. Проверьте количество и выберите время получения.','/cart'
        FROM due c JOIN push_targets t ON t.user_id=c.user_id
        WHERE t.marketing_consent AND t.role='customer' ON CONFLICT DO NOTHING""")
    )
    await session.execute(
        text("""WITH available AS (
        UPDATE stock_alerts a SET push_sent=true FROM products p
        WHERE (SELECT stock FROM push_policy) AND NOT a.push_sent
        AND a.user_id IS NOT NULL AND p.id=a.product_id AND p.is_active AND p.is_available AND NOT p.is_deleted
        AND p.stock_quantity-p.reserved_quantity>=p.min_quantity
        RETURNING a.id,a.user_id,p.name,p.slug,p.preview_image_url
    )
    INSERT INTO push_jobs(user_id,device_id,subscription_id,event,kind,title,body,url,image)
        SELECT t.user_id,device_id,subscription_id,'stock:'||a.id,'stock','Товар снова в наличии',
          '«'||left(a.name,135)||'» можно заказать. Откройте карточку товара.','/product/'||a.slug,a.preview_image_url
        FROM available a JOIN push_targets t ON t.user_id=a.user_id WHERE t.role='customer' ON CONFLICT DO NOTHING""")
    )
    if settings.fcm.project_id:
        await plan_banner_pushes(session)
    await session.execute(
        text("""WITH offers AS (
        UPDATE promo_codes SET push_sent=true WHERE (SELECT coupons FROM push_policy) AND NOT push_sent
        AND show_in_app AND is_active AND NOT is_deleted AND (starts_at IS NULL OR starts_at<=now())
        AND coalesce((SELECT promo_codes_enabled FROM store_settings ORDER BY id LIMIT 1),true)
        AND (ends_at IS NULL OR ends_at>now()) RETURNING id,code,name,discount_type,discount_value
    )
    INSERT INTO push_jobs(user_id,device_id,subscription_id,event,kind,title,body,url)
        SELECT user_id,device_id,subscription_id,'coupon:'||o.id,'coupons','Новый промокод '||o.code,
          'Скидка '||replace(trim_scale(o.discount_value)::text,'.',',')||
            CASE WHEN o.discount_type='percent' THEN '%' ELSE ' ₽' END||'. Условия и применение — по нажатию.',
          '/cart?coupon='||o.id||'#promo-code'
        FROM offers o CROSS JOIN push_targets WHERE marketing_consent AND role='customer'
        ON CONFLICT DO NOTHING""")
    )


async def deliver_next(session):
    job = (
        await session.execute(
            text("""
        SELECT j.*,d.token,b.store_id AS banner_store_id,t.user_id AS active,t.marketing_consent,t.role,
        staff_order.delivery_type,staff_order.final_price,staff_order.cancelled_by,staff_order.payment_status,
        ticket.id AS ticket_id, ticket.status AS ticket_status,
        CASE WHEN ticket.user_id=staff_order.user_id THEN staff_order.order_number END AS ticket_order,
        CASE WHEN ticket.subject<>'Другое' THEN push_public_topic(ticket.subject) ELSE '' END AS ticket_topic,
        CASE WHEN ticket.id IS NOT NULL THEN (
          SELECT count(*) FROM feedback_attachments photo WHERE photo.feedback_id=ticket.id AND
            CASE WHEN j.kind='support' THEN photo.reply_id=reply.id
                 WHEN split_part(j.event,':',3)='new' THEN photo.reply_id IS NULL
                 ELSE photo.reply_id::text=split_part(j.event,':',3) END
        ) END AS ticket_photos,
        CASE j.kind WHEN 'cart' THEN p.cart_minutes>0 AND EXISTS (
          SELECT 1 FROM carts c JOIN cart_items i ON i.cart_id=c.id WHERE i.quantity>0
          AND c.user_id=j.user_id AND c.push_changed_at<=now()-make_interval(mins=>p.cart_minutes)
          AND j.event='cart:'||c.id||':'||extract(epoch FROM c.push_changed_at))
        WHEN 'staff-order' THEN t.role IN ('admin','manager') AND staff_order.id IS NOT NULL
          AND (u.assigned_pickup_point_id IS NULL OR u.assigned_pickup_point_id=staff_order.fulfilling_store_id)
          AND CASE split_part(j.event,':',3)
            WHEN 'new' THEN staff_order.status IN ('new','created','awaiting_confirmation','pending_payment')
              AND coalesce((SELECT notify_admin_new_order FROM notification_settings ORDER BY id LIMIT 1),true)
            WHEN 'cancelled' THEN staff_order.status='cancelled'
            WHEN 'paid' THEN staff_order.payment_status='paid' AND staff_order.status<>'cancelled'
            WHEN 'payment' THEN staff_order.payment_status IN ('failed','cancelled','canceled') AND staff_order.status<>'cancelled'
              AND coalesce((SELECT notify_admin_payment_error FROM notification_settings ORDER BY id LIMIT 1),true)
            WHEN 'sync' THEN staff_order.sync_status='error'
              AND coalesce((SELECT notify_admin_1c_error FROM notification_settings ORDER BY id LIMIT 1),true)
            ELSE split_part(j.event,':',3)=staff_order.payment_status END
        WHEN 'staff-pick' THEN t.role='picker' AND staff_order.status IN ('confirmed','paid')
          AND (u.assigned_pickup_point_id IS NULL OR u.assigned_pickup_point_id=staff_order.fulfilling_store_id)
        WHEN 'staff-deliver' THEN t.role='courier' AND staff_order.status='assembled'
          AND staff_order.delivery_type='delivery'
          AND (u.assigned_pickup_point_id IS NULL OR u.assigned_pickup_point_id=staff_order.fulfilling_store_id)
        WHEN 'staff-feedback' THEN p.support AND t.role IN ('admin','manager') AND ticket.status<>'resolved'
          AND (u.assigned_pickup_point_id IS NULL OR u.assigned_pickup_point_id=staff_order.fulfilling_store_id)
        WHEN 'prices' THEN p.prices
        WHEN 'loyalty' THEN p.loyalty
        WHEN 'support' THEN p.support AND ticket.user_id=j.user_id AND j.url='/feedback?ticket='||ticket.id
        WHEN 'stock' THEN p.stock AND EXISTS (
          SELECT 1 FROM stock_alerts a JOIN products pr ON pr.id=a.product_id
          WHERE 'stock:'||a.id=j.event AND a.user_id=j.user_id AND pr.is_active AND NOT pr.is_deleted
            AND pr.is_available AND pr.stock_quantity-pr.reserved_quantity>=pr.min_quantity)
        WHEN 'banner' THEN t.role='customer' AND b.is_active AND b.push_sent
          AND (b.store_id IS NULL OR (b.store_id=d.store_id AND EXISTS (
              SELECT 1 FROM pickup_points point WHERE point.id=b.store_id AND point.is_active AND NOT point.is_deleted)))
          AND coalesce(nullif(b.link,''),'/catalog')=j.url
          AND (b.ends_at IS NULL OR b.ends_at>now()) AND (b.starts_at IS NULL OR b.starts_at<=now())
        WHEN 'coupons' THEN p.coupons AND EXISTS (
          SELECT 1 FROM promo_codes pc WHERE 'coupon:'||pc.id=j.event AND pc.is_active AND NOT pc.is_deleted
          AND pc.show_in_app AND (pc.ends_at IS NULL OR pc.ends_at>now()) AND (pc.starts_at IS NULL OR pc.starts_at<=now())
          AND coalesce((SELECT promo_codes_enabled FROM store_settings ORDER BY id LIMIT 1),true)
          AND (pc.usage_limit IS NULL OR pc.usage_limit > (SELECT count(*) FROM promo_code_usages pu
              WHERE pu.promo_code_id=pc.id AND pu.status<>'cancelled'))
          AND (pc.per_user_usage_limit IS NULL OR pc.per_user_usage_limit > (SELECT count(*) FROM promo_code_usages pu
              WHERE pu.promo_code_id=pc.id AND pu.status<>'cancelled' AND pu.user_id=j.user_id)))
        ELSE true END AS enabled
        FROM push_jobs j CROSS JOIN push_policy p
        LEFT JOIN push_targets t ON j.user_id=t.user_id AND
          (t.device_id=j.device_id OR t.subscription_id=j.subscription_id)
        LEFT JOIN push_devices d ON d.id=j.device_id
        JOIN users u ON u.id=j.user_id
        LEFT JOIN feedback_replies reply ON reply.from_support AND reply.id=CASE
          WHEN j.kind='support' THEN split_part(j.event,':',2)::bigint END
        LEFT JOIN feedbacks ticket ON ticket.id=CASE
          WHEN j.kind='staff-feedback' THEN split_part(j.event,':',2)::bigint
          WHEN j.kind='support' THEN reply.feedback_id END
        LEFT JOIN orders staff_order ON staff_order.id=CASE
          WHEN j.kind IN ('staff-order','staff-pick','staff-deliver') THEN split_part(j.event,':',2)::bigint
          WHEN j.kind IN ('staff-feedback','support') AND ticket.user_id IS NOT NULL THEN ticket.order_id END
          AND (ticket.id IS NULL OR ticket.user_id=staff_order.user_id)
        LEFT JOIN banners b ON b.id=CASE WHEN j.kind='banner' THEN split_part(j.event,':',2)::bigint END
        WHERE j.status='pending' AND j.due<=now() AND j.created_at>now()-interval '1 hour'
        AND ((:web AND j.subscription_id IS NOT NULL) OR (:fcm AND j.device_id IS NOT NULL))
        ORDER BY (j.kind IN ('coupons','campaign','cart','banner')),j.due,j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
    """),
            dict(web=WebPushService.is_configured(), fcm=bool(settings.fcm.project_id)),
        )
    ).first()
    if not job:
        return False
    if job.kind == "prices":
        _, favorite, _, amount = job.event.split(":")
        row = (
            await session.execute(
                price_snapshot().where(
                    Favorite.id == int(favorite),
                    Favorite.user_id == job.user_id,
                )
            )
        ).first()
        if not row or not row.available or row.sale != Decimal(amount):
            await session.execute(text("UPDATE push_jobs SET status='skipped' WHERE id=:id"), {"id": job.id})
            return True
    state = "skipped"
    audience_matches = job.kind in ("test", "badge") or job.kind.startswith("staff-") or job.role == "customer"
    consent = job.kind not in ("campaign", "cart", "coupons", "banner") or job.marketing_consent
    if job.active and job.enabled and audience_matches and consent:
        if job.device_id:
            job = SimpleNamespace(**job._mapping, badge=await badge_count(session, job.user_id))
            try:
                state = await asyncio.to_thread(send_fcm, job)
            except Exception as error:
                logger.warning("FCM job %s: %s", job.id, type(error).__name__)
                state = "retry"
            if state == "unregistered":
                await session.execute(
                    text("DELETE FROM push_devices WHERE id=:id AND token=:token"),
                    {"id": job.device_id, "token": job.token},
                )
                state = "failed"
        else:
            sub = await session.get(PushSubscription, job.subscription_id)
            if sub and sub.user_id == job.user_id and sub.is_active:
                title, body = _push_text(job)
                sent = await WebPushService().send_to_subscription(
                    session=session,
                    push_subscription_repository=PushSubscriptionRepository(),
                    subscription=sub,
                    title=title,
                    body=body,
                    url=job.url,
                    image=public_image(job.image),
                    tag=f"push-{job.id}",
                )
                state = "sent" if sent else "retry"
    if state == "retry":
        state = "pending" if job.attempts < 4 else "failed"
    await session.execute(
        text("""UPDATE push_jobs SET status=:state,attempts=attempts+1,
        due=now()+make_interval(secs=>:delay) WHERE id=:id"""),
        dict(state=state, delay=60 * 2**job.attempts, id=job.id),
    )
    return True


async def run_push_delivery(stop_event, session_factory):
    next_plan = 0
    while not stop_event.is_set():
        try:
            if time.monotonic() >= next_plan:
                async with session_factory.begin() as session:
                    await plan_pushes(session)
                next_plan = time.monotonic() + 30
            async with session_factory.begin() as session:
                if await deliver_next(session):
                    continue
        except Exception as error:
            logger.error("Push delivery: %s", type(error).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=3)
        except TimeoutError:
            pass
