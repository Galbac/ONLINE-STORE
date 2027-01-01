from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from source.db.models.base import Base
from source.db.models.mixins.id_int_pk import IdBigIntPkMixin


class BadgeUnread(IdBigIntPkMixin, Base):
    __tablename__ = "badge_unread"
    __table_args__ = (CheckConstraint("num_nonnulls(ticket_id, order_id)=1", name="one_source"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(Text)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("feedbacks.id", ondelete="CASCADE"), index=True)
    reply_id: Mapped[int | None] = mapped_column(ForeignKey("feedback_replies.id", ondelete="CASCADE"))
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)


class PushDevice(IdBigIntPkMixin, Base):
    store_id: Mapped[int | None] = mapped_column(ForeignKey("pickup_points.id", ondelete="SET NULL"), index=True)
    refresh_id: Mapped[int] = mapped_column(ForeignKey("refresh_tokens.id", ondelete="CASCADE"), unique=True)
    installation: Mapped[str] = mapped_column(String(64), unique=True)
    token: Mapped[str] = mapped_column(String(128), unique=True)
    platform: Mapped[str] = mapped_column(String(10))
    allowed: Mapped[bool]


class PushPolicy(Base):
    __tablename__ = "push_policy"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    cart_minutes: Mapped[int]
    prices: Mapped[bool]
    stock: Mapped[bool]
    loyalty: Mapped[bool]
    support: Mapped[bool]
    coupons: Mapped[bool]


class PushJob(IdBigIntPkMixin, Base):
    __table_args__ = (
        UniqueConstraint("event", "device_id"),
        UniqueConstraint("event", "subscription_id"),
        Index("ix_push_due", "status", "due"),
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    device_id: Mapped[int | None] = mapped_column(ForeignKey("push_devices.id", ondelete="CASCADE"))
    subscription_id: Mapped[int | None] = mapped_column(ForeignKey("push_subscriptions.id", ondelete="CASCADE"))
    event: Mapped[str]
    kind: Mapped[str]
    title: Mapped[str]
    body: Mapped[str]
    url: Mapped[str]
    image: Mapped[str | None]
    status: Mapped[str] = mapped_column(server_default="pending")
    attempts: Mapped[int] = mapped_column(server_default="0")
    due: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default="now()")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default="now()")
