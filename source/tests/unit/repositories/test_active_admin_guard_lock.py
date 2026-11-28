from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from source.repositories.user import UserRepository


@pytest.mark.asyncio
async def test_active_admin_count_locks_rows_in_stable_order_until_commit():
    statements = []

    async def execute(statement):
        statements.append(str(statement.compile(dialect=postgresql.dialect())))
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [1, 2]))

    assert await UserRepository().count_active_admins(session=SimpleNamespace(execute=execute)) == 2
    assert 'ORDER BY users.id FOR UPDATE' in statements[0]
    for predicate in ['users.is_active IS true', 'users.is_deleted IS false', 'users.is_blocked IS false']:
        assert predicate in statements[0]
