from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from source.common.html import sanitize_legal_html


DOCUMENT_TITLES = {
    "offer": "Публичная оферта",
    "privacy": "Политика конфиденциальности",
    "personal-data-consent": "Согласие на обработку персональных данных",
    "cookies": "Политика использования cookie",
    "loyalty": "Правила программы лояльности",
}


class LegalDocumentMetadata(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    slug: str
    title: str
    description: str | None = None
    is_active: bool
    updated_date: datetime | None = None

    @field_validator("title")
    @classmethod
    def fixed_title(cls, value: str, info: ValidationInfo) -> str:
        return DOCUMENT_TITLES.get(info.data.get("slug"), value)


class LegalDocumentResponse(LegalDocumentMetadata):
    content_html: str

    @field_validator("content_html")
    @classmethod
    def sanitize_content(cls, value: str) -> str:
        return sanitize_legal_html(value)


class AdminLegalDocumentListItemResponse(LegalDocumentMetadata):
    pass


class AdminLegalDocumentUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_updated_date: datetime | None = None
    description: str | None = Field(default=None, max_length=500)
    content_html: str | None = None
    is_active: bool | None = None

    @field_validator("content_html")
    @classmethod
    def sanitize_content(cls, value: str | None) -> str | None:
        return sanitize_legal_html(value) if value is not None else None

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> "AdminLegalDocumentUpdateRequest":
        for field in ("content_html", "is_active"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} не может быть null")
        return self
