import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
import requests
from sqlalchemy import delete
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from source.db.models.banner import Banner
from source.db.models.pickup_point import PickupPoint
from source.db.sa_commiter import SACommiter
from source.repositories.banner import BannerRepository
from source.schemas.pydantic.banner import BannerUpdateRequest
from source.services.banner import BannerPublicationError, BannerService
from source.tests.api import test_staff_operation_boundaries

staff_api = test_staff_operation_boundaries.staff_api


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


@pytest.mark.asyncio
async def test_clicks_count_unique_visitors_across_placements(banner_database):
    factory, banner_id = banner_database
    async with factory() as session:
        repo = BannerRepository()
        for placement, visitor in [("hero", "u:1"), ("hero", "u:1"), ("story", "u:1"), ("story", "u:2")]:
            assert await repo.track_click(session=session, banner_id=banner_id, visitor_key=visitor, placement=placement)
        assert not await repo.track_click(session=session, banner_id=banner_id, visitor_key="u:1", placement="feed")
        stats = await repo.click_stats(session, [banner_id])
        assert stats[banner_id] == {
            "total": 4, "unique": 2, "hero": 2, "hero_unique": 1,
            "web": 0, "web_unique": 0,
            "story": 2, "story_unique": 2, "feed": 0, "feed_unique": 0, "push": 0, "push_unique": 0,
        }


@pytest.mark.asyncio
async def test_push_copy_is_admin_only_and_cannot_be_requeued(banner_database):
    factory, banner_id = banner_database
    async with factory() as session:
        repo = BannerRepository()
        service = BannerService()
        data = BannerUpdateRequest(push_title="  Заголовок  ", push_body="Описание")
        banner = await service.update_banner(
            session=session, banner_repository=repo, commiter=SACommiter(session), banner_id=banner_id, data=data,
        )
        assert banner.push_title == "Заголовок" and not banner.push_sent
        public = await service.get_active_banners(session=session, banner_repository=repo, channel="app")
        assert "push_body" not in next(item for item in public.items if item.id == banner_id).model_dump()
        db_banner = await session.get(Banner, banner_id)
        db_banner.push_sent = True
        await session.flush()
        with pytest.raises(BannerPublicationError):
            await service.update_banner(
                session=session, banner_repository=repo, commiter=SACommiter(session), banner_id=banner_id, data=data,
            )


@pytest.mark.asyncio
async def test_banner_store_scope_and_clicks(banner_database):
    factory, banner_id = banner_database
    async with factory() as session:
        first, second = PickupPoint(name="First"), PickupPoint(name="Second")
        session.add_all([first, second])
        await session.flush()
        repo = BannerRepository()
        banner = await session.get(Banner, banner_id)
        await repo.update(session=session, banner=banner, store_id=first.id)
        for store_id, expected in ((None, False), (second.id, False), (first.id, True)):
            session.info["store_id"] = store_id
            for channel in ("web", "app"):
                items = await repo.get_active_banners(session=session, channel=channel)
                assert (banner in items) is expected
            assert await repo.track_click(
                session=session, banner_id=banner_id, visitor_key="g:test", placement="hero",
            ) is expected
        await repo.update(session=session, banner=banner, web_enabled=False)
        assert not await repo.track_click(session=session, banner_id=banner_id, visitor_key="g:test", placement="web")
        await repo.update(session=session, banner=banner, store_id=None, web_enabled=True)
        session.info.clear()
        assert banner in await repo.get_active_banners(session=session)


@pytest.mark.asyncio
async def test_admin_can_target_and_clear_store_over_api(banner_database, staff_api):
    factory, _ = banner_database
    api, token = staff_api
    headers = {"Authorization": f"Bearer {token}"}
    async with factory() as session:
        stores = [PickupPoint(name="A"), PickupPoint(name="B"), PickupPoint(name="Closed", is_active=False)]
        session.add_all(stores)
        await session.commit()
        a, b, closed = [store.id for store in stores]
        title = "Ad regression " + uuid4().hex
        try:
            async def request(method, path, status=200, **kwargs):
                result = await asyncio.to_thread(requests.request, method, api + "/api/" + path, timeout=10, **kwargs)
                assert result.status_code == status, result.text
                return result.json() if result.content else None

            async def create(store_id, status):
                return await request("POST", "admin/banners", status, headers=headers,
                                     json={"title": title, "store_id": store_id})

            await create(closed, 400)
            await create(0, 400)
            banner = await create(a, 201)
            assert banner["store_id"] == a
            listing = await request("GET", "admin/banners", params={"banner_id": banner["id"]}, headers=headers)
            assert listing["items"][0]["store_title"] == "A"
            path = f'admin/banners/{banner["id"]}'
            for channel in ("web", "app"):
                for store_id in (None, a, b):
                    result = await request("GET", f"banners?channel={channel}",
                                           headers={"X-Store-Id": str(store_id)} if store_id else {})
                    assert any(row["title"] == title for row in result["items"]) == (store_id == a)
            click = {"visitor_id": str(uuid4()), "placement": "hero"}
            for store_id, status in ((a, 204), (b, 404)):
                await request("POST", f'banners/{banner["id"]}/clicks', status,
                              headers={"X-Store-Id": str(store_id)}, json=click)
            click["placement"] = "web"
            for store_id, status in ((a, 204), (a, 204), (b, 404)):
                await request("POST", f'banners/{banner["id"]}/clicks', status,
                              headers={"X-Store-Id": str(store_id)}, json=click)
            result = await request("GET", "admin/banners", headers=headers, params={"banner_id": banner["id"]})
            clicks = result["items"][0]["clicks"]
            assert clicks["total"] == 3 and clicks["unique"] == 1
            assert clicks["web"] == 2 and clicks["web_unique"] == 1
            assert clicks["hero"] == 1 and clicks["hero_unique"] == 1
            updated = await request("PATCH", path, headers=headers, json={"sort_order": 1})
            assert updated["store_id"] == a
            await request("PATCH", path, headers=headers, json={"store_id": closed}, status=400)
            changed = await request("PATCH", path, headers=headers, json={"store_id": b})
            assert changed["store_id"] == b
            result = await request("GET", f"banners?store_id={b}")
            assert any(row["title"] == title for row in result["items"])
            changed = await request("PATCH", path, headers=headers, json={"store_id": None})
            assert changed["store_id"] is None
            assert any(row["title"] == title for row in (await request("GET", "banners"))["items"])
        finally:
            await session.execute(delete(Banner).where(Banner.title == title))
            await session.execute(delete(PickupPoint).where(PickupPoint.id.in_([a, b, closed])))
            await session.commit()


@pytest.mark.asyncio
async def test_banner_edits_are_versioned_between_phone_and_browser(banner_database, staff_api):
    _, banner_id = banner_database
    api, token = staff_api
    headers = {"Authorization": f"Bearer {token}"}
    url = api + "/api/admin/banners"

    async def read():
        result = await asyncio.to_thread(requests.get, url, params={"banner_id": banner_id}, headers=headers, timeout=10)
        assert result.status_code == 200, result.text
        body = result.json()
        assert body["total"] == 1 and body["items"][0]["id"] == banner_id
        return body["items"][0]

    async def edit(version, title):
        return await asyncio.to_thread(
            requests.patch, f"{url}/{banner_id}", headers=headers, timeout=10,
            json={"expected_updated_date": version, "title": title, "is_active": False},
        )

    current = await read()
    version = current["updated_date"]
    phone, desktop = await asyncio.gather(edit(version, "Утренняя акция"), edit(version, "Вечерняя акция"))
    assert sorted([phone.status_code, desktop.status_code]) == [200, 409]
    saved = phone.json() if phone.status_code == 200 else desktop.json()
    fresh = await read()
    assert fresh["title"] == saved["title"] and fresh["is_active"] is False
    assert fresh["updated_date"] == saved["updated_date"] != version
    assert (await edit(fresh["updated_date"], "Обновлённый баннер")).status_code == 200
