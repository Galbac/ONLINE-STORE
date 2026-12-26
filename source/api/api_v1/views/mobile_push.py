from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from source.api.dependencies import get_current_user, require_permission, select_explicit_store
from source.common.commiter import Commiter
from source.config.settings import settings
from source.db.models.admin_audit_log import AdminAuditLog
from source.db.models.mobile_push import PushDevice, PushJob, PushPolicy
from source.db.models.refresh_token import RefreshToken
from source.db.models.user import User
from source.schemas.pydantic.constraints import DatabaseId
from source.services.mobile_push import public_image
from source.services.web_push import WebPushService

router = APIRouter(tags=["push-notifications"])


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


class PushDashboard(BaseModel):
    options: PushOptions
    fcm: bool
    web: bool
    devices: int
    browsers: int
    audience: int
    pending: int
    sent: int
    failed: int


@router.get("/admin/notifications/push")
@inject
async def push_dashboard(
    current_user: User = Depends(require_permission("admin:notifications:read")),
    session: FromDishka[AsyncSession] = None,
) -> PushDashboard:
    channels = dict(fcm=bool(settings.fcm.project_id), web=WebPushService.is_configured())
    counts = (
        (
            await session.execute(
                text("""
        SELECT count(device_id) devices,count(subscription_id) browsers,
        count(*) FILTER(WHERE marketing_consent AND role='customer' AND
         ((:fcm AND device_id IS NOT NULL) OR (:web AND subscription_id IS NOT NULL))) audience
        FROM push_targets"""),
                channels,
            )
        )
        .mappings()
        .one()
    )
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
    body: PushOptions,
    current_user: User = Depends(require_permission("admin:notifications:update")),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
) -> PushOptions:
    policy = await session.get(PushPolicy, 1, with_for_update=True)
    for field, value in body.model_dump().items():
        setattr(policy, field, value)
    session.add(
        AdminAuditLog(
            user_id=current_user.id,
            login=current_user.email or str(current_user.id),
            event="push_settings",
            status="success",
            details=body.model_dump(),
        )
    )
    await commiter.commit()
    return body


class Campaign(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    request_id: UUID
    title: str = Field(min_length=1, max_length=65)
    body: str = Field(min_length=1, max_length=180)
    product_id: DatabaseId | None = None
    image: str | None = Field(default=None, max_length=1000, pattern=r"^(https://|/media/)[^\s]+$")


class CampaignResult(BaseModel):
    queued: int
    image: str | None


async def enqueue_campaign(session, current_user, body, *, test):
    image, url = body.image, "/"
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
    result = await session.execute(
        text("""
        INSERT INTO push_jobs(user_id,device_id,subscription_id,event,kind,title,body,url,image)
        SELECT user_id,device_id,subscription_id,:event,:kind,:title,:body,:url,:image FROM push_targets
        WHERE ((:test AND user_id=:uid) OR (NOT :test AND role='customer' AND marketing_consent))
        AND ((:fcm AND device_id IS NOT NULL) OR (:web AND subscription_id IS NOT NULL))
        ON CONFLICT DO NOTHING
    """),
        dict(
            event=f"{kind}:{body.request_id}",
            kind=kind,
            title=body.title,
            body=body.body,
            image=image,
            url=url,
            test=test,
            uid=current_user.id,
            **channels,
        ),
    )
    session.add(
        AdminAuditLog(
            user_id=current_user.id,
            login=current_user.email or str(current_user.id),
            event=f"push_{kind}",
            status="success",
            details={"request_id": str(body.request_id), "queued": result.rowcount, "product_id": body.product_id},
        )
    )
    return CampaignResult(queued=result.rowcount, image=image)


@router.post("/admin/notifications/push/campaign", status_code=202)
@inject
async def send_campaign(
    body: Campaign,
    current_user: User = Depends(require_permission("admin:notifications:update")),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
) -> CampaignResult:
    result = await enqueue_campaign(session, current_user, body, test=False)
    await commiter.commit()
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
