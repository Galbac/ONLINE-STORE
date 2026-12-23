from datetime import datetime

from sqlalchemy import column, func, literal, select, union_all
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from source.db.models.banner import Banner
from source.db.models.category import Category
from source.db.models.product import Product
from source.db.models.product_image import ProductImage
from source.db.models.upload import Upload


def _banner_matches(url):
    # Local uploads store a path, while the copied banner link includes the site origin.
    def matches(field):
        link = func.regexp_replace(field, "[?#].*$", "")
        return (link == url) | (func.regexp_replace(link, "^https?://[^/]+", "") == url)

    frames = func.jsonb_array_elements(Banner.story_frames).table_valued(column("value", JSONB))
    frame = frames.c.value
    in_series = (
        select(1).select_from(frames)
        .where(matches(frame["image_url"].astext) | matches(frame["video_url"].astext))
        .correlate(Banner, Upload).exists()
    )
    return matches(Banner.image_url) | matches(Banner.mobile_image_url) | matches(Banner.story_video_url) | in_series


def public_image_filters():
    return (Upload.is_deleted.is_(False), Upload.is_public.is_(True), Upload.mime_type.like("image/%"))


class UploadRepository:
    async def list_images(
        self, *, session: AsyncSession, page: int, limit: int, entity_type: str | None, q: str | None,
    ) -> tuple[list[Upload], int]:
        filters = [
            Upload.is_deleted.is_(False), Upload.is_public.is_(True),
            Upload.mime_type.like("image/%") | ((Upload.entity_type == "banner") & (Upload.mime_type == "video/mp4")),
        ]
        if entity_type == "other":
            filters.append((Upload.entity_type == "other") | Upload.entity_type.is_(None))
        elif entity_type:
            filters.append(Upload.entity_type == entity_type)
        if q and q.strip():
            filters.append(Upload.original_filename.icontains(q.strip(), autoescape=True))
        total = await session.scalar(select(func.count(Upload.id)).where(*filters)) or 0
        stmt = select(Upload).where(*filters).order_by(Upload.created_date.desc(), Upload.id.desc())
        result = await session.scalars(stmt.offset((page - 1) * limit).limit(limit))
        return list(result), total

    async def image_usage(self, *, session: AsyncSession, file_ids: list[int]) -> dict[int, list[str]]:
        if not file_ids:
            return {}
        stmt = union_all(
            select(Category.image_file_id, literal("Категория"), Category.name)
            .where(Category.image_file_id.in_(file_ids)),
            select(ProductImage.file_id, literal("Товар"), Product.name)
            .join(Product, Product.id == ProductImage.product_id)
            .where(ProductImage.file_id.in_(file_ids), ProductImage.is_deleted.is_(False)),
            select(Upload.id, literal("Баннер"), Banner.title)
            .join(Banner, _banner_matches(Upload.url))
            .where(Upload.id.in_(file_ids)),
        )
        usage: dict[int, list[str]] = {}
        for file_id, kind, name in await session.execute(stmt):
            usage.setdefault(file_id, []).append(f"{kind} «{name}»")
        return usage

    async def used_in_banner(self, *, session: AsyncSession, url: str) -> bool:
        return bool(await session.scalar(select(Banner.id).where(_banner_matches(url)).limit(1)))

    async def create(
        self,
        *,
        session: AsyncSession,
        original_filename: str,
        stored_filename: str,
        mime_type: str,
        size: int,
        storage_type: str,
        url: str,
        entity_type: str | None,
        uploaded_by: int | None,
    ) -> Upload:
        upload = Upload(
            original_filename=original_filename,
            stored_filename=stored_filename,
            mime_type=mime_type,
            size=size,
            storage_type=storage_type,
            url=url,
            entity_type=entity_type,
            uploaded_by=uploaded_by,
        )
        session.add(upload)
        await session.flush()
        return upload

    async def get_by_id(self, *, session: AsyncSession, file_id: int) -> Upload | None:
        result = await session.execute(select(Upload).where(Upload.id == file_id))
        return result.scalar_one_or_none()

    async def soft_delete(
        self,
        *,
        session: AsyncSession,
        upload: Upload,
        deleted_by: int,
        deleted_at: datetime,
    ) -> Upload:
        upload.is_deleted = True
        upload.deleted_by = deleted_by
        upload.deleted_at = deleted_at
        session.add(upload)
        await session.flush()
        return upload
