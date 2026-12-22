from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from source.db.models.admin_audit_log import AdminAuditLog


class AdminAuditLogRepository:
    async def address_search_changes(
        self, *, session: AsyncSession, before: int | None, limit: int,
    ) -> list[AdminAuditLog]:
        query = select(AdminAuditLog).where(
            AdminAuditLog.event == "update_address_search", AdminAuditLog.status == "success",
        )
        if before is not None:
            query = query.where(AdminAuditLog.id < before)
        return list(await session.scalars(query.order_by(AdminAuditLog.id.desc()).limit(limit)))

    async def create(self, *, session: AsyncSession, **data) -> AdminAuditLog:
        log = AdminAuditLog(**data)
        session.add(log)
        await session.flush()
        await session.refresh(log)
        return log
