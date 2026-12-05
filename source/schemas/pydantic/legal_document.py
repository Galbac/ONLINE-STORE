from pydantic import field_validator, model_validator
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from source.common.html import sanitize_legal_html


class LegalDocumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    slug: str
    title: str
    description: str | None = None
    content_html: str
    is_active: bool
    updated_date: datetime | None = None

    @field_validator("content_html")
    @classmethod
    def sanitize_content(cls, value: str) -> str:
        return sanitize_legal_html(value)


class AdminLegalDocumentListItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    slug: str
    title: str
    description: str | None = None
    is_active: bool
    updated_date: datetime | None = None


class AdminLegalDocumentUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=500)
    content_html: str | None = None
    is_active: bool | None = None

    @field_validator("title", mode="before")
    @classmethod
    def trim_title(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("content_html")
    @classmethod
    def sanitize_content(cls, value: str | None) -> str | None:
        return sanitize_legal_html(value) if value is not None else None

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> "AdminLegalDocumentUpdateRequest":
        for field in ('title', 'content_html', 'is_active'):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} не может быть null")
        return self
