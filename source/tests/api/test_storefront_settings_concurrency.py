import asyncio
from uuid import uuid4

import pytest

from source.tests.api.test_staff_operation_boundaries import send, staff_api


@pytest.mark.asyncio
async def test_two_staff_cannot_overwrite_the_same_storefront_version(staff_api):
    api, token = staff_api

    async def settings(body=None):
        return await asyncio.to_thread(send, api, "/api/admin/settings", token, body, "PATCH" if body else "GET")

    status, before = await settings()
    assert status == 200 and before["updated_at"]
    initial = before["mobile_home"]
    titles = [f"Подборки {uuid4().hex[:8]}" for _ in range(2)]
    try:
        replies = await asyncio.gather(*(
            settings({"expected_updated_at": before["updated_at"], "mobile_home": {"collections_title": title}})
            for title in titles
        ))
        assert sorted(code for code, _ in replies) == [200, 409]
        index = next(i for i, (code, _) in enumerate(replies) if code == 200)
        updated = replies[index][1]
        assert updated["updated_at"] != before["updated_at"]
        assert updated["mobile_home"] == {**initial, "collections_title": titles[index]}
        assert "изменились" in replies[1 - index][1]["detail"]
        status, current = await settings()
        assert status == 200
        assert current["mobile_home"] == updated["mobile_home"]
        assert current["updated_at"] == updated["updated_at"]
        assert (await settings({"expected_updated_at": updated["updated_at"]}))[0] == 400
    finally:
        status, restored = await settings({"mobile_home": {"collections_title": initial["collections_title"]}})
        assert status == 200 and restored["mobile_home"] == initial


@pytest.mark.asyncio
async def test_document_publisher_cannot_overwrite_newer_text_from_another_device(staff_api):
    api, token = staff_api

    async def document(body=None):
        return await asyncio.to_thread(
            send, api, "/api/admin/legal-documents/offer", token, body, "PATCH" if body else "GET",
        )

    status, before = await document()
    assert status == 200 and before["updated_date"]
    version = {"expected_updated_date": before["updated_date"]}
    texts = [f"<p>Предложение {uuid4().hex[:10]}</p>" for _ in range(2)]
    try:
        assert (await document(version))[0] == 400
        replies = await asyncio.gather(*(document({**version, "content_html": text}) for text in texts))
        assert sorted(code for code, _ in replies) == [200, 409]
        index = next(i for i, (code, _) in enumerate(replies) if code == 200)
        current = replies[index][1]
        assert current["updated_date"] != before["updated_date"]
        assert current["content_html"] == texts[index]
        assert (await document({"expected_updated_date": None, "is_active": False}))[0] == 409
        assert (await document())[1] == current
        status, saved = await document({"expected_updated_date": current["updated_date"], "description": "Новая версия"})
        assert status == 200 and saved["description"] == "Новая версия"
        assert saved["content_html"] == texts[index]
    finally:
        assert (await document({key: before[key] for key in ("content_html", "description", "is_active")}))[0] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("push", [False, True], ids=["channels", "push"])
async def test_two_staff_cannot_overwrite_notification_rules(staff_api, push):
    api, token = staff_api
    path = "/api/admin/notifications/" + ("push" if push else "settings")

    async def call(body=None):
        return await asyncio.to_thread(send, api, path, token, body, "PATCH" if body else "GET")

    status, current = await call()
    assert status == 200
    if push:
        original = current["options"]
        version = {"expected_options": original}
        changes = [dict(original, cart_minutes=(original["cart_minutes"] + n) % 10081) for n in (1, 2)]
    else:
        original = {"admin_order_sound_volume": current["admin_order_sound_volume"]}
        version = {"expected_updated_at": current["updated_at"]}
        changes = [{"admin_order_sound_volume": n} for n in (0.35, 0.55, 0.85) if n != original["admin_order_sound_volume"]][:2]
    try:
        replies = await asyncio.gather(*(call({**version, **change}) for change in changes))
        assert sorted(code for code, _ in replies) == [200, 409]
        index = next(i for i, (code, _) in enumerate(replies) if code == 200)
        status, latest = await call()
        assert status == 200
        saved = latest["options"] if push else latest
        assert saved == replies[index][1]
        assert changes[index].items() <= saved.items()
        retry_version = {"expected_options": saved} if push else {"expected_updated_at": saved["updated_at"]}
        assert (await call({**retry_version, **changes[1 - index]}))[0] == 200
    finally:
        assert (await call(original))[0] == 200
