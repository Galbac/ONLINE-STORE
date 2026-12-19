import asyncio
import json
import os
from urllib.parse import urlparse
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from source.db.models.choises.enum import UserRole
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database


@pytest.fixture
def account_state_api():
    api = os.environ.get("GROCERY_AUDIT_SESSION_STATE_API_URL") or os.environ.get("GROCERY_AUDIT_API_URL")
    if not api:
        pytest.skip("Requires dedicated local API")
    parsed = urlparse(api)
    assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
    assert parsed.port in {18019, 18023} and parsed.path in {"", "/"}
    return api.rstrip("/")


def request(api, path, token=None, body=None):
    req = Request(api + path, data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})})
    try:
        with urlopen(req, timeout=15) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["login", "me"])
async def test_blocked_active_staff_cannot_authenticate(address_database, account_state_api, operation):
    factory, user_id = address_database
    api = account_state_api
    async with factory() as session:
        user = await session.get(User, user_id)
        user.role = UserRole.MANAGER
        user.is_blocked = True
        user.password_hash = AuthService().hash_password("StrongPassword123")
        await session.commit()
    if operation == "login":
        status, body = await asyncio.to_thread(request, api, "/api/admin/auth/login", None,
            {"login": user.phone, "password": "StrongPassword123"})
    else:
        token = AuthService().create_access_token(user_id=user_id, role=UserRole.MANAGER)
        status, body = await asyncio.to_thread(request, api, "/api/admin/auth/me", token)
    assert status == 403 and isinstance(body["detail"], str)


@pytest.mark.asyncio
@pytest.mark.parametrize("change,expected", [("inactive", 403), ("blocked", 403), ("deleted", 403), ("customer", 403), ("picker", 200), ("profile", 200)])
async def test_admin_identity_cache_cannot_override_current_sql_identity(address_database, account_state_api, change, expected):
    factory, user_id = address_database
    api = account_state_api
    async with factory() as session:
        user = await session.get(User, user_id)
        user.role = UserRole.MANAGER
        await session.commit()
    token = AuthService().create_access_token(user_id=user_id, role=UserRole.MANAGER)
    status, original = await asyncio.to_thread(request, api, "/api/admin/auth/me", token)
    assert status == 200 and original["role"] == "manager"
    async with factory() as session:
        user = await session.get(User, user_id)
        if change == "inactive":
            user.is_active = False
        elif change == "blocked":
            user.is_blocked = True
        elif change == "deleted":
            user.is_deleted = True
        elif change in {"customer", "picker"}:
            user.role = UserRole(change)
        else:
            user.name = "Изменённое имя сотрудника"
            user.email = f"admin-state-{user_id}@example.com"
        await session.commit()
    # A committed identity change must win even if an older cache publication survives invalidation.
    for _ in range(2):
        status, body = await asyncio.to_thread(request, api, "/api/admin/auth/me", token)
        assert status == expected
        if expected != 200:
            assert isinstance(body["detail"], str)
        elif change == "picker":
            assert body["role"] == "picker" and "admin:staff:read" not in body["permissions"]
        else:
            assert body["name"] == user.name and body["email"] == user.email


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [UserRole.MANAGER, UserRole.CUSTOMER])
async def test_logout_revokes_only_current_session(address_database, account_state_api, role):
    factory, user_id = address_database
    api = account_state_api
    async with factory() as session:
        user = await session.get(User, user_id)
        user.role = role
        user.password_hash = AuthService().hash_password("StrongPassword123")
        await session.commit()

    prefix = "/api/admin/auth" if role == UserRole.MANAGER else "/api/auth"
    login = {"login": user.phone, "password": "StrongPassword123"}
    status, first = await asyncio.to_thread(request, api, prefix + "/login", None, login)
    assert status == 200
    status, second = await asyncio.to_thread(request, api, prefix + "/login", None, login)
    assert status == 200

    token = first["access_token"]
    refresh = {"refresh_token": first["refresh_token"]}
    status, _ = await asyncio.to_thread(request, api, prefix + "/me", token)
    assert status == 200
    status, _ = await asyncio.to_thread(request, api, prefix + "/logout", token, refresh)
    assert status == 200
    status, _ = await asyncio.to_thread(request, api, prefix + "/me", token)
    assert status == 401
    status, _ = await asyncio.to_thread(request, api, "/api/auth/refresh", None, refresh)
    assert status == 401
    status, other = await asyncio.to_thread(request, api, prefix + "/me", second["access_token"])
    assert status == 200 and other["id"] == user_id
