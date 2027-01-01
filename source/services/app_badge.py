from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def badge_count(session: AsyncSession, user_id: int) -> int:
    return await session.scalar(text("SELECT app_badge_count(:uid)"), {"uid": user_id})


async def read_chat(session: AsyncSession, user_id: int, ticket_id: int, through_reply: int) -> None:
    await session.execute(text("""
        DELETE FROM badge_unread WHERE id IN (
            SELECT id FROM visible_badge_unread WHERE user_id=:uid AND ticket_id=:ticket
              AND (reply_id IS NULL OR reply_id<=:through)
        )
    """), {"uid": user_id, "ticket": ticket_id, "through": through_reply})


async def read_order(
    session: AsyncSession, user_id: int, order_id: int, status: str, payment_status: str | None, sync_status: str,
) -> None:
    # A stale detail page must not acknowledge a later cancellation or payment error.
    await session.execute(text("""
        DELETE FROM badge_unread WHERE id IN (
            SELECT b.id FROM visible_badge_unread b JOIN orders o ON o.id=b.order_id
            WHERE b.user_id=:uid AND b.order_id=:oid AND o.status=:status
              AND o.payment_status IS NOT DISTINCT FROM :payment AND o.sync_status=:sync
        )
    """), {"uid": user_id, "oid": order_id, "status": status, "payment": payment_status, "sync": sync_status})
