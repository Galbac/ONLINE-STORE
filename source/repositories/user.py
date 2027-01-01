from datetime import datetime, time

from sqlalchemy import delete, desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from source.db.models import (
    Address, AppInstallation, BadgeUnread, Cart, Favorite, Notification, Order,
    PushDevice, PushJob, PushSubscription, RefreshToken, StockAlert,
)
from source.db.models.user import User
from source.db.models.choises.enum import UserRole
from source.schemas.pydantic.admin_staff import AdminStaffListQueryParams
from source.schemas.pydantic.user import AdminUserListQueryParams
from source.utils.search import text_matches

STAFF_ROLES = (
    UserRole.ADMIN,
    UserRole.MANAGER,
    UserRole.CONTENT_MANAGER,
    UserRole.PICKER,
    UserRole.COURIER,
)


class UserRepository:
    async def create(self, *, session: AsyncSession, **data) -> User:
        user = User(**data)
        session.add(user)
        await session.flush()
        await session.refresh(user)
        return user

    async def get_by_id(
        self,
        *,
        session: AsyncSession,
        user_id: int,
    ) -> User | None:
        result = await session.execute(select(User).where(User.id == user_id))
        return result.scalar_one_or_none()

    async def count_customers(self, *, session: AsyncSession) -> int:
        result = await session.execute(
            select(func.count(User.id)).where(
                User.role == UserRole.CUSTOMER,
                User.is_deleted.is_(False),
            ),
        )
        return int(result.scalar_one())

    async def admin_get_customers(
        self,
        *,
        session: AsyncSession,
        query: AdminUserListQueryParams,
    ) -> list[User]:
        statement = self._apply_admin_customer_filters(select(User), query=query)
        result = await session.execute(
            statement.order_by(desc(User.created_date)).limit(query.limit).offset(query.offset),
        )
        return list(result.scalars().all())

    async def admin_count_customers(
        self,
        *,
        session: AsyncSession,
        query: AdminUserListQueryParams,
    ) -> int:
        statement = self._apply_admin_customer_filters(select(User.id), query=query).subquery()
        result = await session.execute(select(func.count()).select_from(statement))
        return int(result.scalar_one())

    async def admin_get_staff_list(
        self,
        *,
        session: AsyncSession,
        query: AdminStaffListQueryParams,
    ) -> list[User]:
        statement = self._apply_admin_staff_filters(select(User), query=query)
        result = await session.execute(
            statement.order_by(desc(User.created_date)).limit(query.limit).offset(query.offset),
        )
        return list(result.scalars().all())

    async def admin_count_staff(
        self,
        *,
        session: AsyncSession,
        query: AdminStaffListQueryParams,
    ) -> int:
        statement = self._apply_admin_staff_filters(select(User.id), query=query).subquery()
        result = await session.execute(select(func.count()).select_from(statement))
        return int(result.scalar_one())

    async def count_active_admins(self, *, session: AsyncSession) -> int:
        result = await session.execute(
            select(User.id).where(
                User.role == UserRole.ADMIN,
                User.is_active.is_(True),
                User.is_deleted.is_(False),
                User.is_blocked.is_(False),
            ).order_by(User.id).with_for_update(),
        )
        return len(result.scalars().all())

    async def get_by_phone(
        self,
        *,
        session: AsyncSession,
        phone: str,
    ) -> User | None:
        result = await session.execute(select(User).where(User.phone == phone))
        return result.scalar_one_or_none()

    async def get_by_email(
        self,
        *,
        session: AsyncSession,
        email: str,
    ) -> User | None:
        result = await session.execute(select(User).where(User.email == email))
        return result.scalar_one_or_none()

    async def update(
        self,
        *,
        session: AsyncSession,
        user: User,
    ) -> User:
        session.add(user)
        await session.flush()
        await session.refresh(user)
        return user

    async def clear_customer_profile(self, *, session: AsyncSession, user: User) -> None:
        user.name = "Удалённый аккаунт"
        user.phone = f"+deleted_{user.id}"
        user.surname = user.patronymic = user.birth_date = user.city = None
        user.email = user.telegram_chat_id = user.password_hash = None
        user.is_email_verified = user.is_phone_verified = False
        user.phone_verified_at = user.agreed_to_privacy_at = None
        user.agreed_to_privacy = user.marketing_consent = False
        user.marketing_consent_at = user.marketing_consent_ip = None
        user.block_reason = user.unblock_reason = None
        user.assigned_pickup_point_id = None

        # Admin order details read the delivery address by ID, even after it leaves the profile.
        used_in_order = select(Order.id).where(Order.address_id == Address.id).exists()
        await session.execute(delete(Address).where(Address.user_id == user.id, ~used_in_order))
        await session.execute(
            update(Address)
            .where(Address.user_id == user.id, Address.is_deleted.is_(False))
            .values(is_deleted=True, is_default=False, deleted_at=user.deleted_at)
        )

        await session.execute(update(AppInstallation).where(AppInstallation.user_id == user.id).values(user_id=None))
        tokens = select(RefreshToken.id).where(RefreshToken.user_id == user.id)
        await session.execute(delete(PushDevice).where(PushDevice.refresh_id.in_(tokens)))
        for model in (Cart, Favorite, StockAlert, Notification, BadgeUnread, PushJob):
            await session.execute(delete(model).where(model.user_id == user.id))

    async def soft_delete(
        self,
        *,
        session: AsyncSession,
        user: User,
        deleted_at: datetime,
        deleted_by: int,
    ) -> User:
        user.is_active = False
        user.is_deleted = True
        user.deleted_at = deleted_at
        user.deleted_by = deleted_by
        user.updated_date = deleted_at
        session.add(user)
        await session.execute(delete(PushSubscription).where(PushSubscription.user_id == user.id))
        await session.flush()
        await session.refresh(user)
        return user

    async def block(
        self,
        *,
        session: AsyncSession,
        user: User,
        blocked_at: datetime,
        blocked_by: int,
        block_reason: str,
    ) -> User:
        user.is_blocked = True
        user.blocked_at = blocked_at
        user.blocked_by = blocked_by
        user.block_reason = block_reason
        user.updated_date = blocked_at
        session.add(user)
        await session.flush()
        await session.refresh(user)
        return user

    async def unblock(
        self,
        *,
        session: AsyncSession,
        user: User,
        unblocked_at: datetime,
        unblocked_by: int,
        unblock_reason: str,
    ) -> User:
        user.is_blocked = False
        user.unblocked_at = unblocked_at
        user.unblocked_by = unblocked_by
        user.unblock_reason = unblock_reason
        user.updated_date = unblocked_at
        session.add(user)
        await session.flush()
        await session.refresh(user)
        return user

    def _apply_admin_customer_filters(self, statement, *, query: AdminUserListQueryParams):
        statement = statement.where(User.role == UserRole.CUSTOMER)
        if query.q is not None:
            statement = statement.where(
                or_(
                    text_matches(User.name, query.q),
                    text_matches(User.phone, query.q),
                    text_matches(User.email, query.q),
                ),
            )
        if query.is_active is not None:
            statement = statement.where(User.is_active.is_(query.is_active))
        if query.is_blocked is not None:
            statement = statement.where(User.is_blocked.is_(query.is_blocked))
        if query.is_deleted is not None:
            statement = statement.where(User.is_deleted.is_(query.is_deleted))
        else:
            statement = statement.where(User.is_deleted.is_(False))
        if query.date_from is not None:
            statement = statement.where(User.created_date >= datetime.combine(query.date_from, time.min))
        if query.date_to is not None:
            statement = statement.where(User.created_date <= datetime.combine(query.date_to, time.max))
        return statement

    def _apply_admin_staff_filters(self, statement, *, query: AdminStaffListQueryParams):
        statement = statement.where(User.role.in_(STAFF_ROLES), User.is_deleted.is_(False))
        if query.assigned_pickup_point_id is not None:
            statement = statement.where(User.assigned_pickup_point_id == query.assigned_pickup_point_id)
        if query.q is not None:
            statement = statement.where(
                or_(
                    text_matches(User.name, query.q),
                    text_matches(User.phone, query.q),
                    text_matches(User.email, query.q),
                ),
            )
        if query.role is not None:
            statement = statement.where(User.role == query.role)
        if query.is_active is not None:
            statement = statement.where(User.is_active.is_(query.is_active))
        if query.is_blocked is not None:
            statement = statement.where(User.is_blocked.is_(query.is_blocked))
        return statement
