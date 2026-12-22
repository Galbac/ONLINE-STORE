from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

ProductViewPeriod = Literal["today", "yesterday", "week", "month", "3m", "6m", "12m", "all", "custom"]


class ProductViewRequest(BaseModel):
    visitor_id: UUID


class ProductViewStats(BaseModel):
    date_from: date | None
    date_to: date
    total_views: int
    unique_visitors: int
