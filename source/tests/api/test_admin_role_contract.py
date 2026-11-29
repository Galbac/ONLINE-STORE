import asyncio
import json
from datetime import timedelta
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from source.db.models.choises.enum import UserRole
from source.db.models.user import User
from source.services.admin_auth import ADMIN_PERMISSIONS_BY_ROLE
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api


def read_roles(api, token):
    request = Request(api + "/api/admin/roles", headers={"Authorization": token} if token else {})
    try:
        with urlopen(request, timeout=15) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", list(UserRole))
@pytest.mark.parametrize("account_state", ["active", "inactive", "blocked", "deleted"])
async def test_role_metadata_and_access_are_consistent_with_cached_catalog(address_database, staff_api, role, account_state):
    factory, user_id = address_database
    api, admin_token = staff_api
    warm_status, warmed = await asyncio.to_thread(read_roles, api, "Bearer " + admin_token)
    assert warm_status == 200
    async with factory() as session:
        user = await session.get(User, user_id)
        user.role = role
        user.is_active = account_state != "inactive"
        user.is_blocked = account_state == "blocked"
        user.is_deleted = account_state == "deleted"
        await session.commit()
    token = AuthService().create_access_token(user_id=user_id, role=role)
    expected = 401 if account_state != "active" else (200 if role in {UserRole.ADMIN, UserRole.MANAGER} else 403)
    for _ in range(2):
        status, body = await asyncio.to_thread(read_roles, api, "Bearer " + token)
        assert status == expected
        if expected != 200:
            assert set(body) == {"detail"} and isinstance(body["detail"], str)
            assert "Traceback" not in body["detail"]
        else:
            assert body == warmed
            assert set(body) == {"items"}
            assert [item["code"] for item in body["items"]] == ["admin", "manager", "content_manager", "picker", "courier"]
            for item in body["items"]:
                assert set(item) == {"code", "name", "description", "permissions"}
                assert item["name"] and item["description"]
                assert item["permissions"] == ADMIN_PERMISSIONS_BY_ROLE[UserRole(item["code"])]
                assert len(item["permissions"]) == len(set(item["permissions"]))


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", ["missing", "malformed", "wrong_scheme", "expired", "refresh"])
async def test_role_catalog_rejects_invalid_credentials_even_when_cached(address_database, staff_api, credential):
    _, user_id = address_database
    api, admin_token = staff_api
    assert (await asyncio.to_thread(read_roles, api, "Bearer " + admin_token))[0] == 200
    service = AuthService()
    token = {
        "missing": None,
        "malformed": "Bearer invalid-audit-token",
        "wrong_scheme": "Basic invalid-audit-token",
        "expired": "Bearer " + service._create_token(user_id=user_id, role=UserRole.ADMIN,
            token_type="access", expires_delta=timedelta(seconds=-10)),
        "refresh": "Bearer " + service.create_refresh_token(user_id=user_id, role=UserRole.ADMIN),
    }[credential]
    status, body = await asyncio.to_thread(read_roles, api, token)
    assert status == 401 and isinstance(body["detail"], str)
