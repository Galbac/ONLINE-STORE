from sqlalchemy import select

from source.db.models.user import User
from source.repositories.user import UserRepository
from source.schemas.pydantic.admin_staff import AdminStaffListQueryParams


def test_staff_list_excludes_soft_deleted_users():
    statement = UserRepository()._apply_admin_staff_filters(
        select(User), query=AdminStaffListQueryParams(),
    )
    assert 'users.is_deleted IS false' in str(statement)
