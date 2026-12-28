import inspect
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from source.api.api_v1.views.uploads import delete_upload, upload_image
from source.db.models.choises.enum import UserRole
from source.services.admin_auth import PermissionService


@pytest.mark.asyncio
@pytest.mark.parametrize("handler,allowed_roles", [
    (upload_image, {UserRole.ADMIN, UserRole.CONTENT_MANAGER}),
    (delete_upload, {UserRole.ADMIN}),
])
@pytest.mark.parametrize("role", list(UserRole))
async def test_legacy_upload_routes_enforce_media_permissions(handler, allowed_roles, role):
    dependency = inspect.signature(handler).parameters["current_user"].default.dependency
    dependency = getattr(dependency, "__dishka_orig_func__", dependency)
    user = SimpleNamespace(role=role)
    if role in allowed_roles:
        assert await dependency(current_user=user, permission_service=PermissionService()) is user
    else:
        with pytest.raises(HTTPException) as error:
            await dependency(current_user=user, permission_service=PermissionService())
        assert error.value.status_code == 403
