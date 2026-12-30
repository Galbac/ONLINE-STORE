from pathlib import Path
from uuid import uuid4

from fastapi import UploadFile

from source.errors.upload import (
    UploadFileMissingError,
    UploadFileTooLargeError,
    UploadInvalidImageError,
    UploadUnsupportedExtensionError,
    UploadUnsupportedFormatError,
)


_ALLOWED_EXTENSIONS_BY_MIME_TYPE = {
    "image/jpeg": {".jpg", ".jpeg"},
    "image/png": {".png"},
    "image/webp": {".webp"},
    "image/svg+xml": {".svg"},
}


def get_file_extension(filename: str | None) -> str:
    return Path(filename or "").suffix.lower()


def generate_safe_filename(*, extension: str, entity_type: str | None) -> str:
    directory = entity_type or "other"
    return f"{directory}/{uuid4().hex}{extension}"


def validate_file_extension(
    *,
    filename: str | None,
    content_type: str,
    allowed_extensions: set[str],
) -> str:
    if not filename or Path(filename).name != filename:
        raise UploadFileMissingError

    extension = get_file_extension(filename)
    if extension not in allowed_extensions:
        raise UploadUnsupportedExtensionError
    if extension not in _ALLOWED_EXTENSIONS_BY_MIME_TYPE.get(content_type, set()):
        raise UploadUnsupportedExtensionError
    return extension


def validate_file_size(*, content: bytes, max_size_bytes: int) -> None:
    if not content:
        raise UploadFileMissingError
    if len(content) > max_size_bytes:
        raise UploadFileTooLargeError


def detect_mime_type(content: bytes) -> str | None:
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"

    stripped = content[:500].strip().lower()
    if b"<svg" in stripped or (b"<?xml" in stripped and b"<svg" in content[:2048].lower()):
        return "image/svg+xml"

    return None


async def validate_image_file(
    *,
    file: UploadFile | None,
    allowed_mime_types: set[str],
    allowed_extensions: set[str] | None = None,
    max_size_bytes: int,
) -> bytes:
    if file is None or file.filename is None:
        raise UploadFileMissingError
    if file.content_type not in allowed_mime_types:
        raise UploadUnsupportedFormatError

    validate_file_extension(
        filename=file.filename,
        content_type=file.content_type,
        allowed_extensions=allowed_extensions or set().union(*_ALLOWED_EXTENSIONS_BY_MIME_TYPE.values()),
    )

    content = await file.read()
    validate_file_size(content=content, max_size_bytes=max_size_bytes)
    detected_mime_type = detect_mime_type(content)
    if detected_mime_type is None or detected_mime_type != file.content_type:
        raise UploadInvalidImageError
    return content


def convert_image_to_webp(
    content: bytes,
    original_content_type: str = "image/jpeg",
    quality: int = 82,
    max_dimension: int = 1920,
    *,
    method: int = 6,
) -> tuple[bytes, str, str]:
    """
    Конвертирует изображение в WebP с автоматическим сжатием и уменьшением разрешения.
    Исключения (критически важные форматы, которые нельзя преобразовывать в растровый WebP):
    - SVG (векторная графика: логотипы, иконки) -> сохраняется в оригинальном .svg;
    - Анимированные GIF -> сохраняются в .gif без потери кадров.
    Возвращает (optimized_bytes, mime_type, extension).
    """
    # 1. Критический формат: Векторные SVG нельзя переводить в растровый WebP
    if original_content_type == "image/svg+xml":
        return content, "image/svg+xml", ".svg"

    # 2. Растровые изображения (JPEG, PNG, WEBP): сжатие, ресайз и сохранение в WebP
    try:
        import io
        from PIL import Image, ImageOps

        image = Image.open(io.BytesIO(content))

        # Сохранение анимации, если передан многокадровый GIF
        if getattr(image, "is_animated", False) and getattr(image, "n_frames", 1) > 1:
            return content, "image/gif", ".gif"

        # Пока JPEG ещё не декодирован, Pillow может сразу прочитать его в меньшем размере.
        if max_dimension and max(image.size) > max_dimension:
            if image.format == "JPEG":
                ratio = max_dimension / max(image.size)
                image.draft(None, tuple(max(1, round(side * ratio)) for side in image.size))
            image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
        ImageOps.exif_transpose(image, in_place=True)

        # Обработка цветовых профилей и прозрачности
        if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
            image = image.convert("RGBA")
        elif image.mode != "RGB":
            image = image.convert("RGB")

        output = io.BytesIO()
        image.save(output, format="WEBP", quality=quality, method=method)
        return output.getvalue(), "image/webp", ".webp"
    except Exception as error:
        raise UploadInvalidImageError from error


STORY_MAX_BYTES = 20 * 1024 * 1024


async def validate_story_file(file: UploadFile | None) -> bytes:
    if not file or not file.filename:
        raise UploadFileMissingError
    if Path(file.filename).suffix.lower() != ".mp4":
        raise UploadUnsupportedExtensionError
    if file.content_type != "video/mp4":
        raise UploadUnsupportedFormatError
    content = await file.read(STORY_MAX_BYTES + 1)
    validate_file_size(content=content, max_size_bytes=STORY_MAX_BYTES)
    # Check container boundaries and a video track before publishing the file.
    offset = 0
    video = data = False
    while offset < len(content):
        if offset + 8 > len(content):
            raise UploadUnsupportedFormatError
        size = int.from_bytes(content[offset:offset + 4], "big")
        tag = content[offset + 4:offset + 8]
        if offset == 0 and (tag != b"ftyp" or size < 16):
            raise UploadUnsupportedFormatError
        if size == 1:
            size = int.from_bytes(content[offset + 8:offset + 16], "big")
            if size < 16:
                raise UploadUnsupportedFormatError
        elif size == 0:
            size = len(content) - offset
        if size < 8 or offset + size > len(content):
            raise UploadUnsupportedFormatError
        if tag == b"moov":
            metadata = content[offset + 8:offset + size]
            video = b"vide" in metadata and (b"avc1" in metadata or b"avc3" in metadata)
        if tag == b"mdat" and size > 8:
            data = True
        offset += size
    if not video or not data:
        raise UploadUnsupportedFormatError
    return content
