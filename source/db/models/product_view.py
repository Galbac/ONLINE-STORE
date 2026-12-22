from datetime import date

from sqlalchemy import BigInteger, Date, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from source.db.models.base import Base


class ProductView(Base):
    __tablename__ = "product_views"

    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    view_date: Mapped[date] = mapped_column(Date, primary_key=True)
    visitor_key: Mapped[str] = mapped_column(String(34), primary_key=True)
    view_count: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="1")
