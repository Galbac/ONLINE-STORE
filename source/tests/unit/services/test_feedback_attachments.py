import base64
import io
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageOps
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


def test_chat_photo_rotates_by_camera_orientation_and_removes_metadata():
    original = Image.new("RGBA", (900, 480), (0, 170, 90, 128))
    exif = Image.Exif()
    exif[274] = 6
    exif[315] = "Camera owner"
    raw = io.BytesIO()
    original.save(raw, "WEBP", exif=exif)
    item, = FeedbackService().prepare_attachments(payload(raw.getvalue(), filename="pic.webp", mime_type="image/webp"))
    with Image.open(io.BytesIO(item.content)) as stored:
        assert stored.size == (480, 900)
        assert stored.getpixel((0, 0))[3] == 128
        assert not stored.getexif()
        assert "xmp" not in stored.info


def test_large_camera_photo_is_scaled_before_rotation(monkeypatch):
    exif = Image.Exif()
    exif[274] = 6
    raw = io.BytesIO()
    with Image.new("RGB", (2560, 1440), "green") as image:
        image.save(raw, "JPEG", exif=exif)

    dimensions = []
    transpose = ImageOps.exif_transpose

    def track_rotation(image, **kwargs):
        dimensions.append(image.size)
        return transpose(image, **kwargs)

    monkeypatch.setattr(ImageOps, "exif_transpose", track_rotation)
    attachment, = FeedbackService().prepare_attachments(payload(raw.getvalue(), filename="photo.jpg", mime_type="image/jpeg"))
    assert dimensions and all(max(size) <= 1920 for size in dimensions)
    with Image.open(io.BytesIO(attachment.content)) as stored:
        assert stored.size == (1080, 1920)
        assert not stored.getexif()


@pytest.mark.parametrize(("fmt", "size"), [("PNG", (5200, 3100)), ("WEBP", (3200, 2100))])
def test_small_file_with_excessive_pixel_count_is_rejected_before_conversion(fmt, size, monkeypatch):
    raw = io.BytesIO()
    with Image.new("1" if fmt == "PNG" else "RGB", size) as image:
        image.save(raw, fmt, lossless=True, method=0)

    def unexpected_conversion(*args, **kwargs):
        pytest.fail("The full image must not be decoded")

    monkeypatch.setattr("source.services.feedback.convert_image_to_webp", unexpected_conversion)
    with pytest.raises(UploadInvalidImageError):
        FeedbackService().prepare_attachments(
            payload(raw.getvalue(), filename=f"photo.{fmt.lower()}", mime_type=f"image/{fmt.lower()}")
        )


def test_bad_png_checksum_is_a_validation_error():
    raw = io.BytesIO()
    Image.new("RGB", (12, 8), "red").save(raw, "PNG")
    photo = bytearray(raw.getvalue())
    photo[photo.index(b"IDAT") + 5] ^= 1
    with pytest.raises(UploadInvalidImageError):
        FeedbackService().prepare_attachments(payload(photo))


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
