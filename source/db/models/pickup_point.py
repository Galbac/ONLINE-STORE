from decimal import Decimal
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, JSON, Numeric, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from source.db.models.base import Base
from source.db.models.mixins.create_update import CreateUpdateMixin
from source.db.models.mixins.id_int_pk import IdBigIntPkMixin


class PickupPoint(IdBigIntPkMixin, CreateUpdateMixin, Base):
    __table_args__ = (
        Index("uq_active_pickup_point_1c", "external_1c_id", unique=True,
              postgresql_where=text("external_1c_id IS NOT NULL AND is_deleted = false")),
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    city: Mapped[str] = mapped_column(String(100), default="", server_default="", index=True, nullable=False)
    address: Mapped[str] = mapped_column(String(500), default="", server_default="", nullable=False)
    working_hours: Mapped[str | None] = mapped_column(String(255))
    schedule: Mapped[list[dict] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32))
    description: Mapped[str | None] = mapped_column(Text)
    latitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    longitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    external_1c_id: Mapped[str | None] = mapped_column(String(100), index=True, nullable=True)
    is_warehouse: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
