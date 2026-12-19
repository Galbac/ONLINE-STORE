import base64
import io
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from pydantic import ValidationError

from source.errors.upload import UploadFileMissingError, UploadInvalidImageError, UploadUnsupportedExtensionError
from source.schemas.pydantic.feedback import FeedbackCreateRequest
from source.services.feedback import FeedbackService


def payload(content=None, **overrides):
    if content is None:
        buffer = io.BytesIO()
        Image.new("RGB", (12, 8), "green").save(buffer, "PNG")
        content = buffer.getvalue()
    return FeedbackCreateRequest(name="Клиент", subject="Фотография", message="Проверьте фотографию", attachments=[{
        "filename": "чек.png", "mime_type": "image/png", "content_base64": base64.b64encode(content).decode(), **overrides,
    }])


def test_valid_attachment_is_decoded_compressed_and_stored_privately():
    attachment, = FeedbackService().prepare_attachments(payload())
    assert attachment.filename == "чек.webp"
    assert attachment.mime_type == "image/webp"
    assert attachment.size == len(attachment.content)
    with Image.open(io.BytesIO(attachment.content)) as image:
        assert image.size == (12, 8)
        assert image.format == "WEBP"


@pytest.mark.parametrize("content,overrides,error", [
    (b"\x89PNG\r\n\x1a\nmalformed", {}, UploadInvalidImageError),
    (b"<svg onload='alert(1)'/>", {}, UploadInvalidImageError),
    (None, {"content_base64":"!invalid!"}, UploadInvalidImageError),
    (None, {"filename":"../secret.png"}, UploadFileMissingError),
    (None, {"mime_type":"image/jpeg"}, UploadUnsupportedExtensionError),
])
def test_attachment_rejects_forged_content_and_paths(content, overrides, error):
    with pytest.raises(error):
        FeedbackService().prepare_attachments(payload(content, **overrides))


def test_attachment_count_and_encoded_size_are_bounded():
    data = payload().model_dump()
    data["attachments"] *= 4
    with pytest.raises(ValidationError): FeedbackCreateRequest(**data)
    with pytest.raises(ValidationError): payload(content_base64="A" * 6990509)


@pytest.mark.asyncio
async def test_invalid_second_file_does_not_create_partial_feedback():
    data = payload()
    data.attachments.append(payload(b"\x89PNG\r\n\x1a\nbad").attachments[0])
    repository, commiter = AsyncMock(), AsyncMock()
    with pytest.raises(UploadInvalidImageError):
        await FeedbackService().create_feedback(session=AsyncMock(), feedback_repository=repository, commiter=commiter, data=data)
    repository.create.assert_not_called()
    commiter.commit.assert_not_called()


def test_maximum_png_name_still_fits_after_webp_conversion():
    attachment, = FeedbackService().prepare_attachments(payload(filename="а" * 251 + ".png"))
    assert attachment.filename == "а" * 250 + ".webp"
