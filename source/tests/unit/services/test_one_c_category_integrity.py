from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from source.api.api_v1.views.integration import import_one_c_categories
from source.errors.category import CategoryCycleError
from source.schemas.pydantic.one_c import OneCCategoryImportItem, OneCCategoryImportRequest
from source.tests.unit.services.test_one_c_import_service import (
    FakeCategoryRepository,
    FakeCommiter,
    FakeIntegrationLogRepository,
    build_category,
    import_categories,
)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['self', 'pair', 'existing'])
async def test_category_import_rejects_cycles_before_success_log_or_commit(kind):
    repository = FakeCategoryRepository()
    if kind == 'self':
        items = [OneCCategoryImportItem(external_1c_id='a', name='A', parent_external_1c_id='a')]
    elif kind == 'pair':
        items = [OneCCategoryImportItem(external_1c_id='a', name='A', parent_external_1c_id='b'), OneCCategoryImportItem(external_1c_id='b', name='B', parent_external_1c_id='a')]
    else:
        repository = FakeCategoryRepository([build_category(category_id=1, external_1c_id='a', name='A'), build_category(category_id=2, external_1c_id='b', name='B', parent_id=1)])
        items = [OneCCategoryImportItem(external_1c_id='a', name='A', parent_external_1c_id='b')]
    commiter = FakeCommiter()
    logs = FakeIntegrationLogRepository()
    with pytest.raises(CategoryCycleError):
        await import_categories(data=OneCCategoryImportRequest(items=items), repository=repository, commiter=commiter, integration_log_repository=logs)
    assert not commiter.committed
    assert logs.logs == []


@pytest.mark.asyncio
async def test_category_import_cycle_returns_400_and_rolls_back():
    commiter = FakeCommiter()
    service = SimpleNamespace(import_categories=AsyncMock(side_effect=CategoryCycleError))
    with pytest.raises(HTTPException) as raised:
        await import_one_c_categories.__dishka_orig_func__(
            body=OneCCategoryImportRequest(items=[OneCCategoryImportItem(external_1c_id='a', name='A')]),
            _token=None,
            config=SimpleNamespace(one_c=SimpleNamespace(import_max_batch_size=1000)),
            commiter=commiter,
            one_c_import_service=service,
        )
    assert raised.value.status_code == 400
    assert raised.value.detail == 'Циклическая вложенность запрещена'
    assert commiter.rolled_back
    assert not commiter.committed


@pytest.mark.parametrize('value', [-1, 2**31, 2**63])
def test_category_import_sort_order_rejects_invalid_database_values(value):
    with pytest.raises(ValidationError):
        OneCCategoryImportItem(external_1c_id='a', name='A', sort_order=value)


@pytest.mark.parametrize('value', [0, 1, 2**31-1])
def test_category_import_sort_order_accepts_boundaries(value):
    assert OneCCategoryImportItem(external_1c_id='a', name='A', sort_order=value).sort_order == value
