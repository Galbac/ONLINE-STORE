from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import IntegrityError

from source.errors.category import CategorySlugAlreadyExistsError
from source.tests.unit.services.test_admin_category_service import (
    FakeAuditLogRepository,
    FakeCommiter,
    FakeRedisService,
    build_category_repository,
    create_category,
    update_category,
)


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['create', 'update'])
@pytest.mark.parametrize(('sqlstate', 'constraint', 'expected'), [
    ('23505', 'ix_categories_slug', CategorySlugAlreadyExistsError),
    ('23505', 'unrelated_unique_constraint', IntegrityError),
    ('23503', 'ix_categories_slug', IntegrityError),
    (None, None, IntegrityError),
])
async def test_category_conflict_rolls_back_and_only_maps_slug_unique_violation(operation, sqlstate, constraint, expected):
    original = Exception('adapter error')
    original.sqlstate = sqlstate
    original.__cause__ = Exception('database error')
    original.__cause__.constraint_name = constraint
    error = IntegrityError('write category', {}, original)
    repository = build_category_repository()
    setattr(repository, operation, AsyncMock(side_effect=error))
    commiter = FakeCommiter()
    audit = FakeAuditLogRepository()
    redis = FakeRedisService()

    with pytest.raises(expected) as raised:
        await (create_category if operation == 'create' else update_category)(
            category_repository=repository,
            commiter=commiter,
            audit_log_repository=audit,
            redis_service=redis,
        )

    assert commiter.rolled_back
    assert not commiter.committed
    assert audit.logs == []
    assert redis.deleted_patterns == []
    if expected is IntegrityError:
        assert raised.value is error
    else:
        assert raised.value.__cause__ is error
