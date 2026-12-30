from datetime import datetime

from sqlalchemy import desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from source.config.settings import settings
from source.db.models.mobile_push import PushJob
from source.db.models.notification import Notification, NotificationLog, NotificationSettings
from source.schemas.pydantic.notifications import NotificationQueryParams, NotificationResponse


class NotificationRepository:
    async def create(self, *, session: AsyncSession, push_body: str | None = None, **data) -> Notification:
        notification = Notification(**data)
        session.add(notification)
        await session.flush()
        await session.refresh(notification)
        if push_body is not None and push_body != notification.message:
            # The insert trigger queues a generic, private fallback for free-text reasons.
            await session.execute(
                update(PushJob)
                .where(PushJob.event == f"inbox:{notification.id}", PushJob.user_id == notification.user_id,
                       PushJob.kind == "inbox", PushJob.status == "pending")
                .values(body=push_body)
            )
        return notification

    async def get_by_id(self, *, session: AsyncSession, notification_id: int) -> Notification | None:
        result = await session.execute(select(Notification).where(Notification.id == notification_id))
        return result.scalar_one_or_none()

    async def get_by_user_id(
        self,
        *,
        session: AsyncSession,
        user_id: int,
        query: NotificationQueryParams,
    ) -> list[NotificationResponse]:
        statement = select(Notification).where(Notification.user_id == user_id)
        statement = self._apply_filters(statement, query=query)
        statement = statement.order_by(desc(Notification.created_date), desc(Notification.id)).limit(query.limit).offset(query.offset)
        result = await session.execute(statement)
        return [self._build_response(notification) for notification in result.scalars().all()]

    async def count_by_user_id(
        self,
        *,
        session: AsyncSession,
        user_id: int,
        query: NotificationQueryParams | None = None,
    ) -> int:
        statement = select(func.count(Notification.id)).where(Notification.user_id == user_id)
        statement = self._apply_filters(statement, query=query)
        result = await session.execute(statement)
        return int(result.scalar_one())

    async def count_unread_by_user_id(self, *, session: AsyncSession, user_id: int) -> int:
        result = await session.execute(
            select(func.count(Notification.id)).where(
                Notification.user_id == user_id,
                Notification.is_read.is_(False),
            ),
        )
        return int(result.scalar_one())

    async def mark_as_read(self, *, session: AsyncSession, notification: Notification) -> Notification:
        if not notification.is_read:
            notification.is_read = True
            notification.read_at = datetime.now(settings.tz)
            session.add(notification)
            await session.flush()
            await session.refresh(notification)
        return notification

    async def mark_all_as_read(
        self, *, session: AsyncSession, user_id: int, notification_ids: list[int] | None = None,
    ) -> int:
        statement = update(Notification).where(
            Notification.user_id == user_id, Notification.is_read.is_(False),
        )
        if notification_ids is not None:
            statement = statement.where(Notification.id.in_(notification_ids))
        result = await session.execute(statement.values(is_read=True, read_at=datetime.now(settings.tz)))
        return int(result.rowcount or 0)

    def _apply_filters(self, statement, *, query: NotificationQueryParams | None):
        if query is None:
            return statement
        if query.unread_only:
            statement = statement.where(Notification.is_read.is_(False))
        if query.type is not None:
            statement = statement.where(Notification.type.startswith(query.type, autoescape=True))
        return statement

    def _build_response(self, notification: Notification) -> NotificationResponse:
        return NotificationResponse(
            id=notification.id,
            order_id=notification.order_id,
            type=notification.type,
            title=notification.title,
            message=notification.message,
            image_url=notification.image_url,
            is_read=notification.is_read,
            read_at=notification.read_at,
            created_at=notification.created_date,
        )


class NotificationLogRepository:
    async def create(self, *, session: AsyncSession, **data) -> NotificationLog:
        log = NotificationLog(**data)
        session.add(log)
        await session.flush()
        await session.refresh(log)
        return log


class NotificationSettingsRepository:
    async def get(self, *, session: AsyncSession) -> NotificationSettings | None:
        result = await session.execute(select(NotificationSettings).order_by(NotificationSettings.id.asc()).limit(1))
        return result.scalar_one_or_none()

    async def get_or_create_default(self, *, session: AsyncSession) -> tuple[NotificationSettings, bool]:
        notification_settings = await self.get(session=session)
        if notification_settings is not None:
            return notification_settings, False

        notification_settings = NotificationSettings(
            email_enabled=settings.email_notifications.enabled,
            email_from=settings.email_notifications.from_email or None,
            email_sender_name="Супермаркет",
            telegram_enabled=settings.telegram.enabled,
            telegram_admin_chat_id=settings.telegram.admin_chat_id or None,
        )
        session.add(notification_settings)
        await session.flush()
        await session.refresh(notification_settings)
        return notification_settings, True

    async def update(
        self,
        *,
        session: AsyncSession,
        notification_settings: NotificationSettings,
        data: dict,
    ) -> NotificationSettings:
        for field, value in data.items():
            setattr(notification_settings, field, value)
        session.add(notification_settings)
        await session.flush()
        await session.refresh(notification_settings)
        return notification_settings
