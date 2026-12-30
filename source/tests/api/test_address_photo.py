import asyncio
import base64
import json
from io import BytesIO
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from PIL import Image
from sqlalchemy import delete

from source.db.models.address import Address
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
async def test_owner_can_preview_only_the_saved_photo_of_the_current_entrance(address_database, staff_api):
    factory, owner_id = address_database
    api, admin = staff_api
    password = "Ya7-" + uuid4().hex
    async with factory() as session:
        owner = await session.get(User, owner_id)
        owner.password_hash = AuthService().hash_password(password)
        owner.is_phone_verified = True
        await session.commit()
    result, login = await call(api, "/api/auth/login", "POST", {"login": owner.phone, "password": password})
    assert result == 200
    token = login["access_token"]
    content = BytesIO()
    Image.new("RGB", (31, 25), "blue").save(content, "PNG")
    photo = base64.b64encode(content.getvalue()).decode("ascii")
    root = "/api/profile/addresses"
    try:
        result, saved = await call(api, root, "POST", {
            "city": "Кизляр", "street": "Тестовая", "house": "5",
            "entrance": "2", "entrance_photo": photo,
        }, token)
        assert result in (200, 201) and saved["has_photo"] is True
        assert "entrance_photo" not in saved
        path = root + "/" + str(saved["id"])
        preview = path + "/entrance-photo"
        assert (await call(api, preview))[0] == 401
        assert (await call(api, preview, token=admin))[0] == 404

        def get_photo():
            request = Request(api.rstrip("/") + preview, headers={"Authorization": "Bearer " + token})
            with urlopen(request, timeout=10) as response:
                assert response.headers["Cache-Control"] == "private, no-store"
                return base64.b64decode(json.load(response)["jpeg"], validate=True)

        with Image.open(BytesIO(await asyncio.to_thread(get_photo))) as image:
            assert image.format == "JPEG" and image.size == (31, 25)
        result, changed = await call(api, path, "PATCH", {"entrance": "3"}, token)
        assert result == 200 and changed["has_photo"] is False
        assert (await call(api, preview, token=token))[0] == 404
        assert (await call(api, path, "PATCH", {"entrance_photo": photo}, token))[0] == 200
        assert (await call(api, path, "DELETE", token=token))[0] == 200
        assert (await call(api, preview, token=token))[0] == 404
    finally:
        async with factory() as session:
            await session.execute(delete(Address).where(Address.user_id == owner_id))
            await session.commit()
