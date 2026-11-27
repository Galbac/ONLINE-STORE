import pytest

from source.db.models.choises.enum import UserRole
from source.errors.auth import AdminUserNotFoundError
from source.schemas.pydantic.user import AdminUserUpdateRequest
from source.tests.unit.services import test_admin_user_service as fixtures
from source.tests.unit.services import test_admin_staff_service as staff
from source.tests.unit.services import test_user_service as customers
from source.schemas.pydantic.admin_staff import AdminStaffUpdateRequest
from source.schemas.pydantic.user import UserMeUpdateRequest


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get_user_detail", "get_user_orders", "update_user", "block_user", "unblock_user"])
@pytest.mark.parametrize("target_role", [UserRole.ADMIN, UserRole.MANAGER, UserRole.COURIER, UserRole.PICKER, UserRole.CONTENT_MANAGER])
async def test_customer_endpoints_cannot_read_or_mutate_staff(operation, target_role):
    target = fixtures.build_user(user_id=1, role=target_role)
    with pytest.raises(AdminUserNotFoundError):
        await getattr(fixtures, operation)(users=[target], role=UserRole.MANAGER)
    assert target.role == target_role
    assert target.is_active is True
    assert target.is_blocked is False


@pytest.mark.asyncio
async def test_admin_phone_change_requires_verification_of_the_new_number():
    target = fixtures.build_user(user_id=1)
    assert target.is_phone_verified is True
    await fixtures.update_user(users=[target], data=AdminUserUpdateRequest(phone="+79991112233"))
    assert target.is_phone_verified is False
    assert target.phone_verified_at is None


@pytest.mark.asyncio
async def test_admin_saving_the_same_phone_keeps_verification():
    target = fixtures.build_user(user_id=1)
    verified_at = target.phone_verified_at
    await fixtures.update_user(users=[target], data=AdminUserUpdateRequest(phone=target.phone))
    assert target.is_phone_verified is True
    assert target.phone_verified_at == verified_at


@pytest.mark.asyncio
async def test_staff_phone_change_resets_verification():
    target = staff.build_user(user_id=1)
    await staff.update_staff(users=[target], data=AdminStaffUpdateRequest(phone="+79991112233"))
    assert target.is_phone_verified is False
    assert target.phone_verified_at is None


@pytest.mark.asyncio
async def test_customer_changing_own_phone_resets_verification():
    target = customers.build_user()
    target.is_phone_verified = True
    target.phone_verified_at = target.created_date
    response = await customers.execute_update_current_user_profile(
        session=customers.FakeSession([target, None]), data=UserMeUpdateRequest(phone="+79991112233"),
    )
    assert response.is_phone_verified is False
    assert response.phone_verified_at is None
