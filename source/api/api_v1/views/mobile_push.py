from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from redis.exceptions import RedisError
from sqlalchemy import delete, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from source.api.dependencies import get_current_user, require_permission, select_explicit_store
from source.common.commiter import Commiter
from source.config.logging import logger
from source.config.settings import settings
from source.db.models.admin_audit_log import AdminAuditLog
from source.db.models.mobile_push import PushDevice, PushJob, PushPolicy
from source.db.models.refresh_token import RefreshToken
from source.db.models.user import User
from source.schemas.pydantic.constraints import DatabaseId
from source.services.app_badge import badge_count, read_chat, read_order
from source.services.mobile_push import public_image
from source.services.redis import RedisService
from source.services.web_push import WebPushService

router = APIRouter(tags=["push-notifications"])


class ChatRead(BaseModel):
    ticket_id: DatabaseId
    through_reply: int = Field(ge=0, le=2**63 - 1)


class OrderRead(BaseModel):
    order_id: DatabaseId
    status: str = Field(max_length=50)
    payment_status: str | None = Field(max_length=50)
    sync_status: str = Field(max_length=50)


@router.get("/notifications/badge")
@inject
async def get_badge(
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
) -> dict[str, int]:
    return {"count": await badge_count(session, current_user.id)}


@router.patch("/notifications/badge")
@inject
async def mark_badge_read(
    body: ChatRead | OrderRead,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
) -> dict[str, int]:
    if isinstance(body, ChatRead):
        await read_chat(session, current_user.id, body.ticket_id, body.through_reply)
    else:
        await read_order(session, current_user.id, body.order_id, body.status, body.payment_status, body.sync_status)
    count = await badge_count(session, current_user.id)
    await commiter.commit()
    return {"count": count}


class Installation(BaseModel):
    # Random per-login capability. Only its digest is stored on the server.
    installation: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)

    def digest(self) -> str:
        return sha256(self.installation.encode()).hexdigest()


class DeviceRegistration(Installation):
    refresh_token: str = Field(min_length=1, max_length=4096, repr=False)
    token: str = Field(min_length=20, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$", repr=False)
    platform: Literal["android", "ios"]
    allowed: bool = Field(strict=True)


@router.put("/notifications/devices", status_code=204, dependencies=[Depends(select_explicit_store)])
@inject
async def register_device(
    body: DeviceRegistration,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
):
    refresh_id = await session.scalar(
        select(RefreshToken.id)
        .where(
            RefreshToken.user_id == current_user.id,
            RefreshToken.token_hash == sha256(body.refresh_token.encode()).hexdigest(),
            RefreshToken.revoked_at.is_(None),
            RefreshToken.expires_at > datetime.now(UTC),
        )
        .with_for_update()
    )
    if not refresh_id:
        raise HTTPException(403, "Войдите в аккаунт повторно")
    digest = body.digest()
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:token, 0))"), {"token": body.token})
    await session.execute(
        delete(PushDevice).where(
            PushDevice.refresh_id != refresh_id,
            or_(PushDevice.installation == digest, PushDevice.token == body.token),
        )
    )
    device = await session.scalar(select(PushDevice).where(PushDevice.refresh_id == refresh_id).with_for_update())
    if not device:
        device = PushDevice(refresh_id=refresh_id)
        session.add(device)
    elif not body.allowed:
        await session.execute(delete(PushJob).where(PushJob.device_id == device.id, PushJob.status == "pending"))
    device.store_id = session.info.get("store_id")
    device.installation, device.token = digest, body.token
    device.platform, device.allowed = body.platform, body.allowed
    await commiter.commit()


@router.post("/notifications/devices/revoke", status_code=204)
@inject
async def revoke_device(
    body: Installation,
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
):
    # Also works after local sign-out when the device reconnects.
    await session.execute(delete(PushDevice).where(PushDevice.installation == body.digest()))
    await commiter.commit()


class PushOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True, strict=True)
    cart_minutes: int = Field(ge=0, le=10080)
    prices: bool
    stock: bool
    loyalty: bool
    support: bool
    coupons: bool


class PushOptionsUpdate(PushOptions):
    expected_options: PushOptions | None = None


class PushDashboard(BaseModel):
    options: PushOptions
    fcm: bool
    web: bool
    devices: int
    browsers: int
    audience: int
    customers: int
    support_customers: int
    support_staff: int
    support_global_staff: int
    pending: int
    sent: int
    failed: int


async def push_reach(session: AsyncSession, *, fcm: bool, web: bool) -> dict[str, int]:
    # Чат доступен без согласия на рекламу. Общие вопросы получают только сотрудники без привязки к магазину.
    result = await session.execute(
        text("""
        SELECT count(device_id) devices, count(subscription_id) browsers,
            count(*) FILTER (WHERE reachable AND role='customer' AND marketing_consent) audience,
            count(DISTINCT user_id) FILTER (WHERE reachable AND role='customer' AND marketing_consent) customers,
            count(DISTINCT user_id) FILTER (WHERE reachable AND role='customer') support_customers,
            count(DISTINCT user_id) FILTER (WHERE reachable AND role IN ('admin','manager')) support_staff,
            count(DISTINCT user_id) FILTER (WHERE reachable AND role IN ('admin','manager')
                                            AND assigned_pickup_point_id IS NULL) support_global_staff
        FROM (
            SELECT t.*, u.assigned_pickup_point_id,
                ((:fcm AND t.device_id IS NOT NULL) OR (:web AND t.subscription_id IS NOT NULL)) AS reachable
            FROM push_targets t JOIN users u ON u.id=t.user_id
        ) AS targets"""),
        dict(fcm=fcm, web=web),
    )
    return dict(result.mappings().one())


@router.get("/admin/notifications/push")
@inject
async def push_dashboard(
    current_user: User = Depends(require_permission("admin:notifications:read")),
    session: FromDishka[AsyncSession] = None,
) -> PushDashboard:
    channels = dict(fcm=bool(settings.fcm.project_id), web=WebPushService.is_configured())
    counts = await push_reach(session, **channels)
    stats = (
        (
            await session.execute(
                text("""
        SELECT count(*) FILTER(WHERE status='pending') pending,
        count(*) FILTER(WHERE status='sent') sent,count(*) FILTER(WHERE status='failed') failed
        FROM push_jobs WHERE created_at>now()-interval '24 hours'""")
            )
        )
        .mappings()
        .one()
    )
    return PushDashboard(options=await session.get(PushPolicy, 1), **channels, **counts, **stats)


@router.patch("/admin/notifications/push")
@inject
async def save_push_options(
    body: PushOptionsUpdate,
    current_user: User = Depends(require_permission("admin:notifications:update")),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
) -> PushOptions:
    policy = await session.get(PushPolicy, 1, with_for_update=True)
    if body.expected_options is not None and body.expected_options != PushOptions.model_validate(policy):
        raise HTTPException(409, "Правила уже изменились. Загрузите новую версию перед сохранением.")
    options = body.model_dump(exclude={"expected_options"})
    for field, value in options.items():
        setattr(policy, field, value)
    session.add(
        AdminAuditLog(
            user_id=current_user.id,
            login=current_user.email or str(current_user.id),
            event="push_settings",
            status="success",
            details=options,
        )
    )
    await commiter.commit()
    return PushOptions.model_validate(options)


class Campaign(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    request_id: UUID
    title: str = Field(min_length=1, max_length=65)
    body: str = Field(min_length=1, max_length=180)
    destination: Literal["home", "message", "catalog", "discounts", "cart", "loyalty", "product"] | None = None
    product_id: DatabaseId | None = None
    image: str | None = Field(default=None, max_length=1000, pattern=r"^(https://|/media/)[^\s]+$")

    @model_validator(mode="after")
    def check_destination(self):
        if self.destination is None:
            self.destination = "product" if self.product_id is not None else "home"
        if (self.destination == "product") != (self.product_id is not None):
            raise ValueError("Выберите товар для перехода или уберите его из рассылки")
        if "\x00" in self.title or "\x00" in self.body:
            raise ValueError("Недопустимый символ в тексте уведомления")
        return self


class CampaignResult(BaseModel):
    queued: int
    image: str | None


async def enqueue_campaign(session, current_user, body, *, test, inbox_users=None):
    image = body.image
    url = {
        "home": "/", "catalog": "/catalog", "discounts": "/catalog?has_discount=true",
        "cart": "/cart", "loyalty": "/profile/loyalty", "message": "/profile/notifications",
    }.get(body.destination)
    if body.product_id:
        product = (
            await session.execute(
                text("""
            SELECT p.slug,coalesce((SELECT i.url FROM product_images i WHERE i.product_id=p.id
             AND NOT i.is_deleted AND i.url IS NOT NULL ORDER BY i.is_main DESC,i.sort_order,i.id LIMIT 1),
             p.preview_image_url) AS image FROM products p WHERE p.id=:id AND p.is_active AND NOT p.is_deleted
        """),
                {"id": body.product_id},
            )
        ).first()
        if not product:
            raise HTTPException(404, "Активный товар не найден")
        url = f"/product/{product.slug}"
        image = image or product.image
    if image and not public_image(image):
        raise HTTPException(422, "Для картинки нужен публичный HTTPS-адрес. Проверьте PUSH_MEDIA_ORIGIN")
    image = public_image(image)
    channels = dict(fcm=bool(settings.fcm.project_id), web=WebPushService.is_configured())
    if not any(channels.values()):
        raise HTTPException(503, "FCM и Web Push не настроены")
    kind = "test" if test else "campaign"
    event = f"{kind}:{body.request_id}"
    # Retrying the same request must not create another message or add recipients.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:event, 0))"), {"event": event})
    if await session.scalar(select(PushJob.id).where(PushJob.event == event).limit(1)):
        return CampaignResult(queued=0, image=image)
    if test:
        url = "/admin/notifications/settings"
    personal = not test and body.destination == "message"
    result = await session.execute(
        text("""
        WITH targets AS MATERIALIZED (
          SELECT user_id,device_id,subscription_id FROM push_targets
          WHERE ((:test AND user_id=:uid) OR (NOT :test AND role='customer' AND marketing_consent))
          AND ((:fcm AND device_id IS NOT NULL) OR (:web AND subscription_id IS NOT NULL))
        ), inbox AS (
          INSERT INTO notifications(user_id,type,title,message,image_url,created_date,updated_date)
          SELECT DISTINCT user_id,'campaign',:title,:body,:inbox_image,now(),now() FROM targets WHERE :personal
          RETURNING id,user_id
        )
        INSERT INTO push_jobs(user_id,device_id,subscription_id,event,kind,title,body,url,image)
        SELECT t.user_id,t.device_id,t.subscription_id,:event,:kind,:title,:body,
               CASE WHEN i.id IS NULL THEN :url ELSE '/profile/notifications?notice='||i.id END,:image
        FROM targets t LEFT JOIN inbox i ON i.user_id=t.user_id
        ON CONFLICT DO NOTHING RETURNING user_id
    """),
        dict(
            event=event, kind=kind, title=body.title, body=body.body, image=image,
            url=url, test=test, uid=current_user.id, personal=personal, inbox_image=body.image, **channels,
        ),
    )
    queued = result.scalars().all()
    if personal and inbox_users is not None:
        inbox_users.update(queued)
    session.add(
        AdminAuditLog(
            user_id=current_user.id,
            login=current_user.email or str(current_user.id),
            event=f"push_{kind}",
            status="success",
            details={"request_id": str(body.request_id), "queued": len(queued), "product_id": body.product_id,
                     "destination": body.destination, "recipients": len(set(queued))},
        )
    )
    return CampaignResult(queued=len(queued), image=image)


@router.post("/admin/notifications/push/campaign", status_code=202)
@inject
async def send_campaign(
    body: Campaign,
    current_user: User = Depends(require_permission("admin:notifications:update")),
    session: FromDishka[AsyncSession] = None,
    redis_service: FromDishka[RedisService] = None,
    commiter: FromDishka[Commiter] = None,
) -> CampaignResult:
    inbox_users: set[int] = set()
    result = await enqueue_campaign(session, current_user, body, test=False, inbox_users=inbox_users)
    await commiter.commit()
    if inbox_users:
        try:
            await redis_service.set_many(
                {f"notifications:version:{uid}": uuid4().hex for uid in inbox_users},
                ttl_seconds=max(3600, settings.notifications.cache_ttl_seconds * 2),
            )
        except (RedisError, OSError) as error:
            # The messages and delivery jobs are already committed.
            logger.warning("Campaign queued, inbox cache refresh failed: %s", type(error).__name__)
    return result


@router.post("/admin/notifications/push/test", status_code=202)
@inject
async def test_campaign(
    body: Campaign,
    current_user: User = Depends(require_permission("admin:notifications:test")),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
) -> CampaignResult:
    result = await enqueue_campaign(session, current_user, body, test=True)
    await commiter.commit()
    return result
