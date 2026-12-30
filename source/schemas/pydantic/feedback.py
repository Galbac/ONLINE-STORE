from datetime import datetime
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, EmailStr, Field, ValidationInfo, field_validator, model_validator
from source.schemas.pydantic.constraints import DatabaseId, PaginationLimit, PaginationPage


class FeedbackAttachmentRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    mime_type: str = Field(pattern="^image/(jpeg|png|webp)$")
    content_base64: str = Field(min_length=1, max_length=6990508)


class FeedbackAttachmentResponse(BaseModel):
    id: int
    filename: str
    mime_type: str
    size: int

    model_config = ConfigDict(from_attributes=True)


class FeedbackCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=255)
    email: EmailStr | None = Field(default=None, max_length=255)
    phone: str | None = Field(default=None, max_length=50)
    subject: str = Field(min_length=2, max_length=255)
    message: str = Field(min_length=5, max_length=3000)
    order_id: DatabaseId | None = Field(default=None, ge=1)
    attachments: list[FeedbackAttachmentRequest] = Field(default_factory=list, max_length=3)

    @field_validator("name", "subject", "message", mode="before")
    @classmethod
    def trim_required_text(cls, value):
        return value.strip() if isinstance(value, str) else value


class FeedbackReplyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    message: str
    from_support: bool
    created_date: datetime
    attachments: list[FeedbackAttachmentResponse] = Field(default_factory=list)


class FeedbackResponse(BaseModel):
    id: int
    name: str
    email: str | None = None
    phone: str | None = None
    subject: str
    message: str
    order_id: int | None = None
    order_number: str | None = None
    status: str = "new"
    created_date: datetime
    attachments: list[FeedbackAttachmentResponse] = Field(default_factory=list)
    replies: list[FeedbackReplyResponse] = Field(default_factory=list)
    can_reply_in_app: bool = False

    model_config = ConfigDict(from_attributes=True)


class FeedbackListResponse(BaseModel):
    items: list[FeedbackResponse]
    total: int
    page: int = 1
    limit: int = 20
    pages: int = 0
    status_counts: dict[str, int] = Field(default_factory=dict)
    subjects: list[str] = Field(default_factory=list)
    overall_total: int = 0


class FeedbackStatusUpdateRequest(BaseModel):
    status: str = Field(pattern="^(new|in_progress|resolved)$")


class FeedbackMessageRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    attachments: list[FeedbackAttachmentRequest] = Field(default_factory=list, max_length=3)
    message: str = Field(default="", max_length=5000, validate_default=True)
    client_message_id: UUID | None = None

    @field_validator("message")
    @classmethod
    def require_text_or_photos(cls, value: str, info: ValidationInfo) -> str:
        if len(value) < 2 and not info.data.get("attachments"):
            raise ValueError("Напишите сообщение или прикрепите фотографию")
        return value


class FeedbackReplyRequest(FeedbackMessageRequest):
    send_email: bool = True

    @model_validator(mode="after")
    def photos_stay_in_chat(self):
        if self.attachments:
            if self.send_email and "send_email" in self.model_fields_set:
                raise ValueError("Фото можно отправить только в чат. Отключите копию на почту.")
            self.send_email = False
        return self


class FeedbackFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: int = Field(strict=True, ge=1, le=2**53 - 1)
    support: str = Field(pattern="^(create|list|thread|reply|staff_list|staff_reply|staff_status)$")
    feedback_id: DatabaseId | None = None
    data: dict = Field(default_factory=dict)


class FeedbackPageRequest(BaseModel):
    page: PaginationPage = 1
    limit: PaginationLimit = 20


class StaffFeedbackPageRequest(FeedbackPageRequest):
    feedback_id: DatabaseId | None = None
    status: str | None = Field(default=None, pattern="^(new|in_progress|resolved)$")
    q: str | None = Field(default=None, max_length=300)
    subject: str | None = Field(default=None, max_length=255)
    date_from: AwareDatetime | None = None
    date_to: AwareDatetime | None = None
    with_photos: bool = False
