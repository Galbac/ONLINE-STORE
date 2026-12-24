import asyncio
import logging
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from sqlalchemy import delete

from source.config.settings import settings
from source.db.models.address_review import AddressReview
from source.repositories.notification import NotificationSettingsRepository
from source.schemas.pydantic.address_search import SearchCheck
from source.services.address_quality import compare
from source.services.address_search import check, refresh_dadata_quota
from source.services.notifications import TelegramNotificationService

logger = logging.getLogger(__name__)


async def monitor(redis: Redis, factory) -> None:
    if not await redis.set("address-monitor:lock", "1", ex=3500, nx=True):
        return
    if await redis.set("address-monitor:settlement", "1", ex=86400, nx=True):
        settlement = await check(SearchCheck(query="Липовая 45", city="Махачкала"), redis)
    else:
        settlement = None
    results = await check(SearchCheck(query="Исмаилова 79", city="Махачкала"), redis)
    issues = []
    for row in results:
        if row.status == "unconfigured":
            continue
        key = f"address-monitor:failure:{row.provider}"
        if row.status in ("timeout", "limit", "error"):
            if await redis.incr(key) >= 2:
                issues.append(f"{row.provider} ({row.status})")
            await redis.expire(key, 10800)
        else:
            await redis.delete(key)
    if settlement is not None and not any(row.house == "45" for r in settlement for row in r.items):
        issues.append("нет подсказки по контрольному адресу в посёлке")
    if not any(r.status == "ok" for r in results):
        issues.append("контрольный дом не найден точно")
    elif compare(results).issue:
        issues.append("геокодеры расходятся по контрольному адресу")
    await refresh_dadata_quota(redis)
    async with factory() as session:
        await session.execute(delete(AddressReview).where(
            AddressReview.verified.is_(False),
            AddressReview.updated_date < datetime.now(UTC) - timedelta(days=30)))
        await session.commit()
        if issues and settings.telegram.enabled:
            config = await NotificationSettingsRepository().get(session=session)
            chat = (config.telegram_admin_chat_id if config else None) or settings.telegram.admin_chat_id
            if (chat and (not config or config.telegram_enabled)
                    and await redis.set("address-monitor:alert", "1", ex=21600, nx=True)):
                await TelegramNotificationService().send_message(
                    chat_id=chat, message="Проверьте поиск адресов в админке. " + ", ".join(issues), session=session)


async def run_monitor(stop, factory) -> None:
    async with Redis.from_url(settings.redis.url) as redis:
        while not stop.is_set():
            try:
                await monitor(redis, factory)
            except Exception as error:
                logger.warning("Address monitor unavailable (%s)", type(error).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=3600)
            except TimeoutError:
                pass
