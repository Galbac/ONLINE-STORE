import asyncio

from sqlalchemy import and_, func, or_, select

from source.config.logging import logger
from source.config.settings import settings
from source.db.models.product import Product
from source.db.models.stock_alert import StockAlert
from source.repositories.notification import NotificationSettingsRepository
from source.repositories.stock_alert import stock_alert_lock_key
from source.services.notifications import EmailService, NotificationService
from source.services.sms import SmsService


class StockAlertDeliveryService:
    async def process_batch(self, *, session_factory) -> int:
        email_enabled = settings.email_notifications.enabled
        sms_enabled = settings.sms.enabled and settings.sms.stock_alerts_enabled
        async with session_factory() as session:
            notification_settings = await NotificationSettingsRepository().get(session=session)
            if notification_settings is not None:
                email_enabled = email_enabled and notification_settings.email_enabled
            eligible = and_(
                StockAlert.is_notified.is_(False), Product.is_active.is_(True),
                Product.is_deleted.is_(False), Product.is_available.is_(True), Product.stock_quantity > 0,
                or_(StockAlert.email.is_not(None) if email_enabled else False,
                    StockAlert.phone.is_not(None) if sms_enabled else False),
            )
            ids = list(await session.scalars(select(StockAlert.id).join(Product).where(eligible)
                .order_by(StockAlert.id).limit(settings.stock_alert_delivery.batch_size)))

        sent_count = 0
        for alert_id in ids:
            async with session_factory() as session:
                row = (await session.execute(select(StockAlert, Product).join(Product).where(
                    eligible, StockAlert.id == alert_id,
                ))).first()
                if row is None:
                    continue
                alert, product = row
                locked = await session.scalar(select(func.pg_try_advisory_xact_lock(stock_alert_lock_key(
                    product_id=alert.product_id, user_id=alert.user_id, email=alert.email, phone=alert.phone,
                ))))
                if not locked:
                    continue
                await session.refresh(alert, with_for_update=True)
                await session.refresh(product)
                if alert.is_notified or not product.is_active or product.is_deleted or not product.is_available or product.stock_quantity <= 0:
                    continue
                sent_count += await NotificationService().notify_stock_replenished(
                    session=session, product=product, stock_alerts=[alert],
                    email_service=EmailService() if email_enabled else None,
                    sms_service=SmsService() if sms_enabled else None,
                    email_from=notification_settings.email_from if notification_settings else None,
                    email_sender_name=notification_settings.email_sender_name if notification_settings else None,
                )
                if alert.is_notified:
                    duplicates = await session.scalars(select(StockAlert).where(
                        StockAlert.product_id == alert.product_id, StockAlert.user_id == alert.user_id,
                        StockAlert.email == alert.email, StockAlert.phone == alert.phone,
                        StockAlert.is_notified.is_(False),
                    ).with_for_update())
                    for pending in duplicates:
                        pending.is_notified = True
                await session.commit()
        return sent_count


async def run_stock_alert_delivery(*, stop_event: asyncio.Event, session_factory) -> None:
    while not stop_event.is_set():
        try:
            await StockAlertDeliveryService().process_batch(session_factory=session_factory)
        except Exception as error:
            logger.warning("Stock alert batch failed: %s", type(error).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=settings.stock_alert_delivery.poll_interval_seconds)
        except TimeoutError:
            pass
