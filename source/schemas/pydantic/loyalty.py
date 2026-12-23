from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

LoyaltyDirection = Literal["all", "credit", "debit"]


class LoyaltyTransactionResponse(BaseModel):
    id: int
    amount: int
    transaction_type: str
    description: str
    order_id: int | None = None
    created_date: datetime

    model_config = ConfigDict(from_attributes=True)


class LoyaltyResponse(BaseModel):
    balance: int
    level: str = "Базовый"
    cashback_percent: int = 5
    transactions: list[LoyaltyTransactionResponse]
    total: int = 0
    page: int = 1
    limit: int = 20
    pages: int = 0
