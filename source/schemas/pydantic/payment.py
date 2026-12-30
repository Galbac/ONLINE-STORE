from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field
from source.schemas.pydantic.constraints import DatabaseId, MoneyAmount


class PaymentCreateRequest(BaseModel):
    order_id: DatabaseId = Field(gt=0)


class PaymentConfirmRequest(BaseModel):
    amount: MoneyAmount | None = Field(default=None, gt=0)


class PaymentCancelRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class PaymentCreateResponse(BaseModel):
    id: int
    order_id: int
    order_number: str
    amount: Decimal
    currency: str
    status: str
    provider: str
    payment_url: str | None = None
    created_at: datetime


class PaymentDetailResponse(BaseModel):
    id: int
    order_id: int
    order_number: str
    amount: Decimal
    currency: str
    status: str
    provider: str
    payment_url: str | None = None
    paid_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class PaymentConfirmResponse(BaseModel):
    id: int
    order_id: int
    status: str
    amount: Decimal
    currency: str
    paid_at: datetime | None = None


class PaymentWebhookResponse(BaseModel):
    message: str


class PaymentCancelPaymentResponse(BaseModel):
    id: int
    order_id: int
    status: str
    amount: Decimal
    currency: str
    cancelled_at: datetime | None = None


class PaymentCancelResponse(BaseModel):
    message: str
    payment: PaymentCancelPaymentResponse


class PaymentRefundRequest(BaseModel):
    expected_available: MoneyAmount | None = Field(default=None, gt=0)
    amount: MoneyAmount | None = Field(default=None, gt=0)
    reason: str | None = Field(default=None, max_length=500)


class RefundResponse(BaseModel):
    id: int
    payment_id: int
    order_id: int
    amount: Decimal
    currency: str
    status: str
    reason: str | None = None
    created_at: datetime


class PaymentRefundResponse(BaseModel):
    message: str
    refund: RefundResponse
