from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from source.db.models.base import Base
from source.db.models.mixins.create_update import CreateUpdateMixin
from source.db.models.mixins.id_int_pk import IdBigIntPkMixin


class Banner(IdBigIntPkMixin, CreateUpdateMixin, Base):
    __tablename__ = "banners"
    __table_args__ = (
        CheckConstraint("starts_at < ends_at", name="banner_period"),
        CheckConstraint("web_enabled OR hero_enabled OR stories_enabled OR feed_enabled", name="banner_placement"),
    )

    title: Mapped[str] = mapped_column(String(255), nullable=False)
    subtitle: Mapped[str | None] = mapped_column(String(255), nullable=True)
    badge: Mapped[str | None] = mapped_column(String(100), nullable=True)
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    mobile_image_url: Mapped[str | None] = mapped_column(String(500))
    story_video_url: Mapped[str | None] = mapped_column(String(500))
    story_frames: Mapped[list[dict]] = mapped_column(JSONB, default=list, server_default="[]")
    advertiser: Mapped[str | None] = mapped_column(String(255))
    erid: Mapped[str | None] = mapped_column(String(100))
    button_text: Mapped[str | None] = mapped_column(String(32))
    link: Mapped[str | None] = mapped_column(String(500), nullable=True)
    bg_color: Mapped[str] = mapped_column(String(50), default="#059669", server_default="#059669", nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    web_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    hero_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    stories_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    feed_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
