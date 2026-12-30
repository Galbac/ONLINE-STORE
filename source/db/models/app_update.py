from datetime import datetime

from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from source.db.models.base import Base


class AppRelease(Base):
    __tablename__ = "app_releases"

    store: Mapped[str] = mapped_column(String(16), primary_key=True)
    revision: Mapped[int]
    policy: Mapped[dict] = mapped_column(JSON)


class AppInstallation(Base):
    __tablename__ = "app_installations"

    store: Mapped[str] = mapped_column(String(16), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    version: Mapped[str] = mapped_column(String(32))
    build: Mapped[int]
    first_build: Mapped[int]
    clicks: Mapped[int] = mapped_column(BigInteger)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
