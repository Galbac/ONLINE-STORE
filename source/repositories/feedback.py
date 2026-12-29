import re
from datetime import datetime

from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from source.db.models.feedback import Feedback, FeedbackAttachment
from source.db.models.order import Order


class FeedbackRepository:
    async def get_attachment(self, *, session: AsyncSession, feedback_id: int, attachment_id: int) -> FeedbackAttachment | None:
        return await session.scalar(select(FeedbackAttachment).where(
            FeedbackAttachment.feedback_id == feedback_id, FeedbackAttachment.id == attachment_id,
        ).options(undefer(FeedbackAttachment.content)))

    async def order_exists(self, *, session: AsyncSession, order_id: int, user_id: int | None = None) -> bool:
        stmt = select(Order.id).where(Order.id == order_id)
        if user_id is not None:
            stmt = stmt.where(Order.user_id == user_id)
        return await session.scalar(stmt) is not None

    async def get_for_user(
        self, *, session: AsyncSession, user_id: int, page: int, limit: int,
    ) -> tuple[list[Feedback], int]:
        owned = Feedback.user_id == user_id
        total = await session.scalar(select(func.count(Feedback.id)).where(owned)) or 0
        stmt = select(Feedback).where(owned).order_by(Feedback.updated_date.desc(), Feedback.id.desc()).offset((page - 1) * limit).limit(limit)
        return list((await session.scalars(stmt)).all()), total

    async def count_new(self, *, session: AsyncSession) -> int:
        return await session.scalar(select(func.count(Feedback.id)).where(Feedback.status == "new")) or 0

    async def get_all(
        self,
        *,
        session: AsyncSession,
        status: str | None,
        page: int,
        limit: int,
        q: str | None,
        subject: str | None,
        date_from: datetime | None,
        date_to: datetime | None,
        with_photos: bool,
        feedback_id: int | None = None,
    ) -> tuple[list[Feedback], dict[str, int], dict[str, int]]:
        conditions = []
        if feedback_id is not None:
            conditions.append(Feedback.id == feedback_id)
        if subject:
            conditions.append(Feedback.subject == subject)
        if date_from:
            conditions.append(Feedback.created_date >= date_from)
        if date_to:
            conditions.append(Feedback.created_date < date_to)
        if with_photos:
            conditions.append(Feedback.attachments.any())
        if query := (q or "").strip():
            fields = (Feedback.name, Feedback.email, Feedback.subject, Feedback.message)
            matches = [column.icontains(query, autoescape=True) for column in fields]
            if ticket := re.fullmatch(r"#?(?:pob-)?(\d+)", query, flags=re.I):
                number = int(ticket[1])
                if 0 < number < 2**63:
                    matches.append(Feedback.id == number)
                    if "pob-" not in query.lower():
                        matches.append(Feedback.order_id == number)
            if re.fullmatch(r"[+\d\s()-]+", query) and (digits := re.sub(r"\D", "", query)):
                if len(digits) == 11 and digits.startswith("8"):
                    digits = "7" + digits[1:]
                matches.append(func.regexp_replace(Feedback.phone, "[^0-9]", "", "g").contains(digits))
            conditions.append(or_(*matches))

        topics = await session.execute(select(Feedback.subject, func.count()).group_by(Feedback.subject))
        counts = await session.execute(
            select(Feedback.status, func.count()).where(*conditions).group_by(Feedback.status)
        )
        if status:
            conditions.append(Feedback.status == status)
        stmt = (
            select(Feedback).where(*conditions)
            .order_by(desc(Feedback.updated_date), desc(Feedback.id))
            .offset((page - 1) * limit).limit(limit)
        )
        result = await session.execute(stmt)
        return list(result.scalars().all()), dict(counts.all()), dict(topics.all())

    async def get_by_id(
        self, *, session: AsyncSession, feedback_id: int, owner_id: int | None = None, for_update: bool = False,
    ) -> Feedback | None:
        stmt = select(Feedback).where(Feedback.id == feedback_id)
        if owner_id is not None:
            stmt = stmt.where(Feedback.user_id == owner_id)
        if for_update:
            stmt = stmt.with_for_update()
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def create(self, *, session: AsyncSession, **kwargs) -> Feedback:
        feedback = Feedback(**kwargs)
        session.add(feedback)
        await session.flush()
        await session.refresh(feedback)
        return feedback

    async def update_status(
        self,
        *,
        session: AsyncSession,
        feedback: Feedback,
        status: str,
    ) -> Feedback:
        feedback.status = status
        session.add(feedback)
        await session.flush()
        await session.refresh(feedback)
        return feedback
