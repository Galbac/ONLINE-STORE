from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from source.db.models.base import Base
from source.db.models.mixins.create_update import CreateUpdateMixin
from source.db.models.mixins.id_int_pk import IdBigIntPkMixin


class AddressReview(IdBigIntPkMixin, CreateUpdateMixin, Base):
    __tablename__ = "address_reviews"

    key: Mapped[str] = mapped_column(String(400), unique=True)
    city: Mapped[str] = mapped_column(String(100))
    street: Mapped[str] = mapped_column(String(150))
    house: Mapped[str] = mapped_column(String(50))
    building: Mapped[str] = mapped_column(String(50))
    entrance: Mapped[str] = mapped_column(String(20))
    latitude: Mapped[float | None]
    longitude: Mapped[float | None]
    verified: Mapped[bool] = mapped_column(index=True)
    attempts: Mapped[int]
    deliveries: Mapped[int]
    reason: Mapped[str] = mapped_column(String(160))
