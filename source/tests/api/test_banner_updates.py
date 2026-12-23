import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from source.db.models.banner import Banner
from source.db.sa_commiter import SACommiter
from source.repositories.banner import BannerRepository
from source.schemas.pydantic.banner import BannerUpdateRequest
from source.services.banner import BannerPublicationError, BannerService


@pytest_asyncio.fixture
async def banner_database():
    url = os.environ.get("GROCERY_AUDIT_DATABASE_URL")
    if not url:
        pytest.skip("Requires an explicitly selected local grocery_audit database")
    parsed = make_url(url)
    assert parsed.host in {"localhost", "127.0.0.1"}
    assert parsed.database in {"grocery_audit", "grocery_audit_concurrency_20261128"}
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    banner_id = None
    try:
        async with factory() as session:
            banner = Banner(
                title="Banner regression " + uuid4().hex,
                subtitle="Subtitle",
                badge="Badge",
                button_text="К товарам",
                story_video_url="/media/banner/story.mp4",
                mobile_image_url="/media/banner/mobile.png",
                image_url="/images/banner.png",
                link="/catalog",
                sort_order=5,
                is_active=True,
            )
            session.add(banner)
            await session.commit()
            banner_id = banner.id
        yield factory, banner_id
    finally:
        if banner_id is not None:
            async with factory() as session:
                await session.execute(delete(Banner).where(Banner.id == banner_id))
                await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["subtitle", "badge", "image_url", "link", "mobile_image_url", "story_video_url", "button_text"])
async def test_banner_patch_can_clear_nullable_field_in_real_postgres(banner_database, field):
    factory, banner_id = banner_database
    async with factory() as session:
        result = await BannerService().update_banner(
            session=session,
            banner_repository=BannerRepository(),
            commiter=SACommiter(session),
            banner_id=banner_id,
            data=BannerUpdateRequest(**{field: None}),
        )
        assert getattr(result, field) is None
    async with factory() as session:
        stored = await session.get(Banner, banner_id)
        assert getattr(stored, field) is None
        assert stored.title.startswith("Banner regression ")
        assert stored.sort_order == 5
        assert stored.is_active is True


@pytest.mark.asyncio
async def test_publication_filters_and_partial_updates(banner_database):
    factory, banner_id = banner_database
    async with factory() as session:
        service, repo = BannerService(), BannerRepository()

        async def edit(**changes):
            return await service.update_banner(
                session=session, banner_repository=repo, commiter=SACommiter(session),
                banner_id=banner_id, data=BannerUpdateRequest(**changes),
            )

        async def visible(channel):
            result = await service.get_active_banners(session=session, banner_repository=repo, channel=channel)
            assert result.total == len(result.items)
            return any(row.id == banner_id for row in result.items)

        now = datetime.now(UTC)
        assert await visible("web") and await visible("app")
        await edit(web_enabled=False, hero_enabled=False, image_url=None)
        assert not await visible("web") and await visible("app")
        _, count = await repo.get_all(session=session, q=(await session.get(Banner, banner_id)).title,
                                     page=1, limit=1, has_image=True)
        assert count == 1
        with pytest.raises(BannerPublicationError):
            await edit(stories_enabled=False)
        await edit(starts_at=now + timedelta(days=1))
        assert not await visible("app")
        with pytest.raises(BannerPublicationError):
            await edit(ends_at=now)
        await edit(starts_at=None, ends_at=now - timedelta(minutes=1))
        assert not await visible("app")
        await edit(ends_at=None, stories_enabled=False, web_enabled=True)
        assert await visible("web") and not await visible("app")
        await edit(feed_enabled=True)
        await edit(web_enabled=False, hero_enabled=False, stories_enabled=False)
        assert await visible("app") and not await visible("web")
        with pytest.raises(BannerPublicationError):
            await edit(feed_enabled=False)
        await edit(is_active=False)
        assert not await visible("web") and not await visible("app")


@pytest.mark.asyncio
async def test_banner_patch_preserves_omitted_fields_and_saves_false_and_zero(banner_database):
    factory, banner_id = banner_database
    async with factory() as session:
        result = await BannerService().update_banner(
            session=session,
            banner_repository=BannerRepository(),
            commiter=SACommiter(session),
            banner_id=banner_id,
            data=BannerUpdateRequest(sort_order=0, is_active=False),
        )
        assert result.sort_order == 0
        assert result.is_active is False
    async with factory() as session:
        stored = await session.get(Banner, banner_id)
        assert stored.sort_order == 0
        assert stored.is_active is False
        assert stored.subtitle == "Subtitle"
        assert stored.badge == "Badge"
        assert stored.image_url == "/images/banner.png"
        assert stored.link == "/catalog"


@pytest.mark.asyncio
async def test_frame_media_and_partial_edits(banner_database):
    from source.repositories.upload import UploadRepository

    factory, banner_id = banner_database
    async with factory() as session:
        async def edit(**changes):
            return await BannerService().update_banner(
                session=session, banner_repository=BannerRepository(), commiter=SACommiter(session),
                banner_id=banner_id, data=BannerUpdateRequest(**changes),
            )

        image = f"/media/banner/{uuid4().hex}.webp"
        video = f"/media/banner/{uuid4().hex}.mp4"
        await edit(story_frames=[{"image_url": image}, {"video_url": f"https://shop.test{video}?v=1"}])
        response = await edit(title="Правка обложки")
        assert response.story_frames[0].image_url == image
        uploads = UploadRepository()
        for path in (image, video):
            assert await uploads.used_in_banner(session=session, url=path)
        await edit(story_frames=[])
        assert not await uploads.used_in_banner(session=session, url=video)
