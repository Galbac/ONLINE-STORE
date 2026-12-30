import io

from PIL import Image

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import pytest

from source.config.settings import MediaSettings, settings
from source.db.models.choises.enum import UserRole
from source.errors.auth import AdminAuthAccessDeniedError
from source.errors.upload import (
    UploadFileMissingError,
    UploadFileTooLargeError,
    UploadInUseError,
    UploadNotFoundError,
    UploadUnsupportedExtensionError,
    UploadUnsupportedFormatError,
)
from source.services.admin_auth import AuditLogService, PermissionService
from source.services.admin_upload import AdminUploadService
from source.services.storage import StorageService
from source.services.upload_cache import UploadCacheService

def image_bytes(format):
    buffer = io.BytesIO()
    Image.new("RGB", (4, 3), "green").save(buffer, format=format)
    return buffer.getvalue()


PNG_BYTES = image_bytes("PNG")
WEBP_BYTES = image_bytes("WEBP")


class FakeUploadFile:
    def __init__(self, *, filename: str | None, content_type: str, content: bytes) -> None:
        self.filename = filename
        self.content_type = content_type
        self._content = content

    async def read(self) -> bytes:
        return self._content


class FakeLocalProvider:
    def __init__(self) -> None:
        self.saved: list[tuple[str, bytes]] = []
        self.deleted: list[str] = []

    async def save(self, *, stored_filename: str, content: bytes) -> str:
        self.saved.append((stored_filename, content))
        return f"/media/{stored_filename}"

    async def delete(self, *, stored_filename: str) -> None:
        self.deleted.append(stored_filename)


class FakeExternalProvider:
    def __init__(self) -> None:
        self.saved: list[tuple[str, bytes]] = []
        self.deleted: list[str] = []

    async def save(self, *, stored_filename: str, content: bytes) -> str:
        self.saved.append((stored_filename, content))
        return f"https://cdn.example.com/{stored_filename}"

    async def delete(self, *, stored_filename: str) -> None:
        self.deleted.append(stored_filename)


class FakeUploadRepository:
    def __init__(self, upload=None) -> None:
        self.created_payload: dict | None = None
        self.upload = upload
        self.soft_deleted = False

    async def create(self, **kwargs):
        self.created_payload = kwargs
        return SimpleNamespace(
            id=1001,
            original_filename=kwargs["original_filename"],
            stored_filename=kwargs["stored_filename"],
            mime_type=kwargs["mime_type"],
            size=kwargs["size"],
            storage_type=kwargs["storage_type"],
            url=kwargs["url"],
            entity_type=kwargs["entity_type"],
            uploaded_by=kwargs["uploaded_by"],
            is_deleted=False,
            created_date=datetime(2026, 5, 12, 10, 0, tzinfo=settings.tz),
        )

    async def get_by_id(self, *, session, file_id: int):
        if self.upload is not None and self.upload.id == file_id:
            return self.upload
        return None

    async def used_in_banner(self, *, session, url: str) -> bool:
        return False

    async def campaign_image_ids(self, *, session, file_ids):
        return set()

    async def soft_delete(self, *, session, upload, deleted_by: int, deleted_at: datetime):
        upload.is_deleted = True
        upload.deleted_by = deleted_by
        upload.deleted_at = deleted_at
        self.soft_deleted = True
        return upload


class FakeAuditLogRepository:
    def __init__(self) -> None:
        self.created_payload: dict | None = None

    async def create(self, *, session, **data):
        self.created_payload = data
        return SimpleNamespace(**data)


class FakeRedisService:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def delete(self, key: str) -> None:
        self.deleted.append(key)


class FakeProductImageRepository:
    def __init__(self, in_use: bool = False) -> None:
        self.in_use = in_use

    async def exists_by_file_id(self, *, session, file_id: int) -> bool:
        return self.in_use


class FakeCategoryRepository:
    def __init__(self, in_use: bool = False) -> None:
        self.in_use = in_use

    async def exists_by_image_file_id(self, *, session, file_id: int) -> bool:
        return self.in_use


def build_media_settings(*, storage: str = "local", max_image_size_mb: int = 5) -> MediaSettings:
    return MediaSettings().model_copy(
        update={
            "storage": storage,
            "root": Path("/tmp/media"),
            "url": "/media",
            "max_image_size_mb": max_image_size_mb,
            "allowed_image_types": "image/jpeg,image/png,image/webp",
            "allowed_image_extensions": ".jpg,.jpeg,.png,.webp",
            "base_url": "https://cdn.example.com",
        },
    )


def build_user(*, role=UserRole.ADMIN):
    return SimpleNamespace(
        id=1,
        role=role,
        email="admin@example.com",
        phone=None,
        is_active=True,
        is_deleted=False,
        is_blocked=False,
    )


def build_upload(
    *,
    file_id: int = 1001,
    stored_filename: str = "product/safe.png",
    storage_type: str = "local",
    is_deleted: bool = False,
):
    return SimpleNamespace(
        id=file_id,
        original_filename="apple.png",
        stored_filename=stored_filename,
        mime_type="image/png",
        size=10,
        storage_type=storage_type,
        url=f"/media/{stored_filename}",
        entity_type="product",
        uploaded_by=1,
        is_deleted=is_deleted,
        deleted_by=None,
        deleted_at=None,
        created_date=datetime(2026, 5, 12, 10, 0, tzinfo=settings.tz),
    )


async def upload_admin_image(
    *,
    file=None,
    storage: str = "local",
    max_image_size_mb: int = 5,
    user=None,
    upload_repository=None,
    audit_log_repository=None,
    local_provider=None,
    external_provider=None,
):
    media_settings = build_media_settings(storage=storage, max_image_size_mb=max_image_size_mb)
    return await AdminUploadService().upload_image(
        session=object(),
        user=user or build_user(),
        file=file,
        entity_type="product",
        media_settings=media_settings,
        storage_service=StorageService(
            media_settings,
            local_provider=local_provider or FakeLocalProvider(),
            external_provider=external_provider,
        ),
        upload_repository=upload_repository or FakeUploadRepository(),
        permission_service=PermissionService(),
        audit_log_service=AuditLogService(),
        admin_audit_log_repository=audit_log_repository or FakeAuditLogRepository(),
    )


async def delete_admin_upload(
    *,
    confirm_campaign_image=False,
    upload=None,
    user=None,
    storage: str = "local",
    local_provider=None,
    external_provider=None,
    product_image_repository=None,
    category_repository=None,
    redis_service=None,
    upload_repository=None,
    audit_log_repository=None,
):
    media_settings = build_media_settings(storage=storage)
    return await AdminUploadService().delete_file(
        confirm_campaign_image=confirm_campaign_image,
        session=object(),
        redis_service=redis_service or FakeRedisService(),
        user=user or build_user(),
        file_id=1001,
        storage_service=StorageService(
            media_settings,
            local_provider=local_provider or FakeLocalProvider(),
            external_provider=external_provider,
        ),
        permission_service=PermissionService(),
        upload_repository=upload_repository or FakeUploadRepository(upload or build_upload(storage_type=storage)),
        product_image_repository=product_image_repository or FakeProductImageRepository(),
        category_repository=category_repository or FakeCategoryRepository(),
        upload_cache_service=UploadCacheService(),
        audit_log_service=AuditLogService(),
        admin_audit_log_repository=audit_log_repository or FakeAuditLogRepository(),
    )


@pytest.mark.asyncio
async def test_admin_upload_image_local_success_creates_record() -> None:
    repository = FakeUploadRepository()
    local_provider = FakeLocalProvider()

    response = await upload_admin_image(
        file=FakeUploadFile(filename="apple.png", content_type="image/png", content=PNG_BYTES),
        upload_repository=repository,
        local_provider=local_provider,
    )

    assert response.id == 1001
    assert response.stored_filename.startswith("product/")
    assert response.stored_filename.endswith(".webp")
    assert response.original_filename == "apple.png"
    assert repository.created_payload["storage_type"] == "local"
    assert repository.created_payload["uploaded_by"] == 1
    assert local_provider.saved


@pytest.mark.asyncio
async def test_admin_upload_image_external_success() -> None:
    external_provider = FakeExternalProvider()

    response = await upload_admin_image(
        storage="external",
        file=FakeUploadFile(filename="apple.webp", content_type="image/webp", content=WEBP_BYTES),
        external_provider=external_provider,
    )

    assert response.storage_type == "external"
    assert response.url.startswith("https://cdn.example.com/product/")
    assert external_provider.saved


@pytest.mark.asyncio
async def test_admin_upload_image_missing_file_error() -> None:
    with pytest.raises(UploadFileMissingError):
        await upload_admin_image(file=None)


@pytest.mark.asyncio
async def test_admin_upload_image_unsupported_mime_type_error() -> None:
    with pytest.raises(UploadUnsupportedFormatError):
        await upload_admin_image(file=FakeUploadFile(filename="file.gif", content_type="image/gif", content=b"GIF89a"))


@pytest.mark.asyncio
async def test_admin_upload_image_unsupported_extension_error() -> None:
    with pytest.raises(UploadUnsupportedExtensionError):
        await upload_admin_image(file=FakeUploadFile(filename="apple.gif", content_type="image/png", content=PNG_BYTES))


@pytest.mark.asyncio
async def test_admin_upload_image_too_large_error() -> None:
    with pytest.raises(UploadFileTooLargeError):
        await upload_admin_image(
            max_image_size_mb=0,
            file=FakeUploadFile(filename="apple.png", content_type="image/png", content=PNG_BYTES),
        )


@pytest.mark.asyncio
async def test_admin_upload_image_user_without_permission_error() -> None:
    with pytest.raises(AdminAuthAccessDeniedError):
        await upload_admin_image(
            user=build_user(role=UserRole.MANAGER),
            file=FakeUploadFile(filename="apple.png", content_type="image/png", content=PNG_BYTES),
        )


@pytest.mark.asyncio
async def test_admin_upload_image_response_does_not_return_physical_path() -> None:
    response = await upload_admin_image(file=FakeUploadFile(filename="apple.png", content_type="image/png", content=PNG_BYTES))

    assert "/tmp/media" not in response.model_dump_json()


@pytest.mark.asyncio
async def test_admin_upload_image_audit_log_created() -> None:
    audit_log_repository = FakeAuditLogRepository()

    await upload_admin_image(
        file=FakeUploadFile(filename="apple.png", content_type="image/png", content=PNG_BYTES),
        audit_log_repository=audit_log_repository,
    )

    assert audit_log_repository.created_payload["event"] == "admin_upload_image_create"
    assert audit_log_repository.created_payload["details"]["file_id"] == 1001


@pytest.mark.asyncio
async def test_admin_delete_upload_local_success_soft_deletes_record() -> None:
    local_provider = FakeLocalProvider()
    upload = build_upload(storage_type="local")
    repository = FakeUploadRepository(upload)

    await delete_admin_upload(
        upload=upload,
        upload_repository=repository,
        local_provider=local_provider,
    )

    assert local_provider.deleted == ["product/safe.png"]
    assert repository.soft_deleted is True
    assert upload.is_deleted is True
    assert upload.deleted_by == 1


@pytest.mark.asyncio
async def test_admin_delete_upload_external_success() -> None:
    external_provider = FakeExternalProvider()

    await delete_admin_upload(
        storage="external",
        upload=build_upload(storage_type="external"),
        external_provider=external_provider,
    )

    assert external_provider.deleted == ["product/safe.png"]


@pytest.mark.asyncio
async def test_admin_delete_upload_not_found_error() -> None:
    with pytest.raises(UploadNotFoundError):
        await delete_admin_upload(upload_repository=FakeUploadRepository(upload=None))


@pytest.mark.asyncio
async def test_admin_delete_upload_already_deleted_error() -> None:
    with pytest.raises(UploadNotFoundError):
        await delete_admin_upload(upload=build_upload(is_deleted=True))


@pytest.mark.asyncio
async def test_admin_delete_upload_product_in_use_error() -> None:
    with pytest.raises(UploadInUseError):
        await delete_admin_upload(product_image_repository=FakeProductImageRepository(in_use=True))


@pytest.mark.asyncio
async def test_admin_delete_upload_category_in_use_error() -> None:
    with pytest.raises(UploadInUseError):
        await delete_admin_upload(category_repository=FakeCategoryRepository(in_use=True))


@pytest.mark.asyncio
async def test_admin_delete_upload_in_banner_keeps_file() -> None:
    upload = build_upload()
    repository = FakeUploadRepository(upload)
    repository.used_in_banner = AsyncMock(return_value=True)
    provider = FakeLocalProvider()
    with pytest.raises(UploadInUseError):
        await delete_admin_upload(upload_repository=repository, local_provider=provider)
    repository.used_in_banner.assert_awaited_once_with(session=ANY, url=upload.url)
    assert not repository.soft_deleted
    assert not provider.deleted


@pytest.mark.asyncio
async def test_campaign_image_requires_explicit_confirmation_before_removing_file():
    repository = FakeUploadRepository(build_upload())
    repository.campaign_image_ids = AsyncMock(return_value={1001})
    provider = FakeLocalProvider()
    with pytest.raises(UploadInUseError, match="рассылк"):
        await delete_admin_upload(upload_repository=repository, local_provider=provider)
    assert not repository.soft_deleted and not provider.deleted
    await delete_admin_upload(upload_repository=repository, local_provider=provider, confirm_campaign_image=True)
    assert repository.soft_deleted and len(provider.deleted) == 1


@pytest.mark.asyncio
async def test_media_library_returns_paged_images_and_batch_usage() -> None:
    repository = AsyncMock()
    session = object()
    repository.list_images.return_value = ([build_upload()], 11)
    repository.image_usage.return_value = {1001: ["Товар «Яблоки»"]}
    repository.campaign_image_ids.return_value = {1001}
    result = await AdminUploadService().list_images(
        session=session, upload_repository=repository, page=2, limit=10, q="apple", entity_type="product",
    )
    repository.list_images.assert_awaited_once_with(
        session=session, page=2, limit=10, q="apple", entity_type="product", kind=None, file_id=None,
    )
    repository.image_usage.assert_awaited_once_with(session=session, file_ids=[1001])
    assert (result.page, result.pages, result.total) == (2, 2, 11)
    assert result.items[0].used_by == ["Товар «Яблоки»"]
    assert result.items[0].in_campaign
    assert "stored_filename" not in result.items[0].model_dump()


@pytest.mark.asyncio
async def test_admin_delete_upload_without_permission_error() -> None:
    with pytest.raises(AdminAuthAccessDeniedError):
        await delete_admin_upload(user=build_user(role=UserRole.MANAGER))


@pytest.mark.asyncio
async def test_admin_delete_upload_audit_log_created() -> None:
    audit_log_repository = FakeAuditLogRepository()

    await delete_admin_upload(audit_log_repository=audit_log_repository)

    assert audit_log_repository.created_payload["event"] == "admin_upload_file_delete"
    assert audit_log_repository.created_payload["details"]["file_id"] == 1001


@pytest.mark.asyncio
async def test_story_video_permissions_and_container():
    from starlette.datastructures import Headers, UploadFile

    def box(tag, data):
        return (len(data) + 8).to_bytes(4, "big") + tag + data

    content = box(b"ftyp", b"isom0000") + box(b"moov", b"vide-avc1") + box(b"mdat", b"payload")
    storage = FakeLocalProvider()

    async def send(data, role=UserRole.ADMIN, name="story.mp4"):
        return await AdminUploadService().upload_story_video(
            session=object(), user=build_user(role=role),
            file=UploadFile(io.BytesIO(data), filename=name, headers=Headers({"content-type": "video/mp4"})),
            storage_service=StorageService(build_media_settings(), local_provider=storage),
            permission_service=PermissionService(), upload_repository=FakeUploadRepository(),
            audit_log_service=AuditLogService(), admin_audit_log_repository=FakeAuditLogRepository(),
        )

    with pytest.raises(AdminAuthAccessDeniedError):
        await send(content, role=UserRole.MANAGER)
    with pytest.raises(UploadUnsupportedExtensionError):
        await send(content, name="ad.html")
    for invalid in (PNG_BYTES, content[:-1], content.replace(b"vide", b"soun")):
        with pytest.raises(UploadUnsupportedFormatError):
            await send(invalid)
    with pytest.raises(UploadFileTooLargeError):
        await send(b"x" * (20 * 1024 * 1024 + 1))
    uploaded = await send(content)
    assert uploaded.mime_type == "video/mp4"
    assert uploaded.stored_filename.startswith("banner/")
    assert uploaded.stored_filename.endswith(".mp4")
    assert uploaded.size == len(content)
