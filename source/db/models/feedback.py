from uuid import UUID

from sqlalchemy import Boolean, ForeignKey, LargeBinary, String, Text, UniqueConstraint, and_, select
from sqlalchemy.orm import Mapped, column_property, mapped_column, relationship

from source.db.models.base import Base
from source.db.models.mixins.create_update import CreateUpdateMixin
from source.db.models.mixins.id_int_pk import IdBigIntPkMixin
from source.db.models.order import Order


class Feedback(IdBigIntPkMixin, CreateUpdateMixin, Base):
    __tablename__ = "feedbacks"

    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id", ondelete="SET NULL"), nullable=True)
    order_number = column_property(
        select(Order.order_number)
        .where(Order.id == order_id, Order.user_id == user_id)
        .correlate_except(Order)
        .scalar_subquery()
    )
    status: Mapped[str] = mapped_column(String(50), default="new", server_default="new", nullable=False)
    attachments: Mapped[list["FeedbackAttachment"]] = relationship(
        primaryjoin=lambda: and_(Feedback.id == FeedbackAttachment.feedback_id, FeedbackAttachment.reply_id.is_(None)),
        cascade="all, delete-orphan", lazy="selectin", order_by="FeedbackAttachment.id",
    )
    replies: Mapped[list["FeedbackReply"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="FeedbackReply.id",
    )

    @property
    def can_reply_in_app(self) -> bool:
        return self.user_id is not None


class FeedbackReply(IdBigIntPkMixin, CreateUpdateMixin, Base):
    __tablename__ = "feedback_replies"
    __table_args__ = (
        UniqueConstraint("feedback_id", "from_support", "client_message_id", name="uq_feedback_reply_client_message"),
    )

    client_message_id: Mapped[UUID | None]

    feedback_id: Mapped[int] = mapped_column(ForeignKey("feedbacks.id", ondelete="CASCADE"), index=True)
    message: Mapped[str] = mapped_column(Text)
    from_support: Mapped[bool] = mapped_column(Boolean)
    attachments: Mapped[list["FeedbackAttachment"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="FeedbackAttachment.id",
    )


class FeedbackAttachment(IdBigIntPkMixin, Base):
    __tablename__ = "feedback_attachments"

    feedback_id: Mapped[int] = mapped_column(ForeignKey("feedbacks.id", ondelete="CASCADE"), index=True)
    reply_id: Mapped[int | None] = mapped_column(ForeignKey("feedback_replies.id", ondelete="CASCADE"), index=True)
    preview: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(100))
    size: Mapped[int]
    content: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
