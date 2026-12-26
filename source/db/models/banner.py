from datetime import datetime

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String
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

    store_id: Mapped[int | None] = mapped_column(ForeignKey("pickup_points.id", ondelete="RESTRICT"), index=True)
    push_title: Mapped[str | None] = mapped_column(String(65))
    push_body: Mapped[str | None] = mapped_column(String(180))
    push_sent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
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


class BannerClick(Base):
    __tablename__ = "banner_clicks"

    banner_id: Mapped[int] = mapped_column(ForeignKey("banners.id", ondelete="CASCADE"), primary_key=True)
    placement: Mapped[str] = mapped_column(String(8), primary_key=True)
    visitor_key: Mapped[str] = mapped_column(String(34), primary_key=True)
    click_count: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="1")
