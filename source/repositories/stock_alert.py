import hashlib

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from source.db.models.stock_alert import StockAlert


def stock_alert_lock_key(*, product_id: int, user_id: int | None, email: str | None, phone: str | None) -> int:
    identity = f"stock-alert:{product_id}:{user_id}:{email}:{phone}"
    return int.from_bytes(hashlib.sha256(identity.encode()).digest()[:8], "big", signed=True)


class StockAlertRepository:
    async def create_alert(
        self,
        *,
        session: AsyncSession,
        product_id: int,
        user_id: int | None = None,
        email: str | None = None,
        phone: str | None = None,
    ) -> StockAlert:
        email = email.strip().lower() if email else None
        lock_key = stock_alert_lock_key(product_id=product_id, user_id=user_id, email=email, phone=phone)
        await session.execute(select(func.pg_advisory_xact_lock(lock_key)))
        existing = await session.scalar(select(StockAlert).where(
            StockAlert.product_id == product_id,
            StockAlert.user_id == user_id,
            StockAlert.email == email,
            StockAlert.phone == phone,
            StockAlert.is_notified.is_(False),
        ))
        if existing is not None:
            return existing
        alert = StockAlert(
            product_id=product_id,
            user_id=user_id,
            email=email,
            phone=phone,
            is_notified=False,
        )
        session.add(alert)
        await session.flush()
        await session.refresh(alert)
        return alert

    async def get_pending_alerts(
        self,
        *,
        session: AsyncSession,
        product_id: int,
    ) -> list[StockAlert]:
        stmt = (
            select(StockAlert)
            .where(
                StockAlert.product_id == product_id,
                StockAlert.is_notified.is_(False),
            )
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def mark_notified(
        self,
        *,
        session: AsyncSession,
        alert_id: int,
    ) -> None:
        stmt = select(StockAlert).where(StockAlert.id == alert_id)
        result = await session.execute(stmt)
        alert = result.scalar_one_or_none()
        if alert is not None:
            alert.is_notified = True
            session.add(alert)
            await session.flush()
