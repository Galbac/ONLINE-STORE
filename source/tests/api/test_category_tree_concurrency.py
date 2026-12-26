import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, or_
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from source.db.models.category import Category
from source.db.sa_commiter import SACommiter
from source.errors.category import CategoryCycleError, CategoryNotFoundError, CategoryHasActiveChildrenError
from source.repositories.category import CategoryRepository
from source.repositories.product import ProductRepository
from source.schemas.pydantic.admin_category import AdminCategoryCreateRequest, AdminCategorySortRequest, AdminCategoryUpdateRequest
from source.schemas.pydantic.one_c import OneCCategoryImportItem, OneCCategoryImportRequest
from source.services.one_c import CategorySyncService, IntegrationLogService, OneCImportService
from source.services.product_cache import ProductCacheService
from source.tests.unit.services.test_one_c_import_service import FakeIntegrationLogRepository
from source.services.admin_auth import AuditLogService, PermissionService
from source.services.admin_category import AdminCategoryService, CategoryTreeService
from source.services.admin_category_cache import AdminCategoryCacheService
from source.services.category_cache import CategoryCacheService
from source.tests.unit.services.test_admin_category_service import (
    FakeAuditLogRepository,
    FakeProductCacheService,
    FakeRedisService,
    FakeUploadRepository,
    build_user,
)


@pytest_asyncio.fixture
async def category_tree_database():
    url = os.environ.get('GROCERY_AUDIT_DATABASE_URL')
    if not url:
        pytest.skip('Requires an explicitly selected local grocery_audit database')
    parsed = make_url(url)
    assert parsed.host in {'localhost', '127.0.0.1'}
    assert parsed.database in {'grocery_audit', 'grocery_audit_concurrency_20261128'}
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    prefix = 'category-tree-regression-'+uuid4().hex
    ids = []
    try:
        async with factory() as session:
            categories = [Category(name='Tree regression '+str(index), slug=prefix+'-'+str(index), external_1c_id=prefix+'-'+str(index)) for index in range(2)]
            session.add_all(categories)
            await session.commit()
            ids = [category.id for category in categories]
        yield factory, ids, prefix
    finally:
        async with factory() as session:
            rows = (await session.scalars(select(Category).where(or_(Category.external_1c_id.startswith(prefix, autoescape=True), Category.slug.startswith(prefix, autoescape=True))))).all()
            assert all(category.slug.startswith(prefix) for category in rows)
            await session.execute(delete(Category).where(Category.id.in_([row.id for row in rows])))
            await session.commit()
        await engine.dispose()


class DelayedCategoryRepository(CategoryRepository):
    async def update(self, **kwargs):
        await asyncio.sleep(0.05)
        return await super().update(**kwargs)

    async def bulk_update(self, **kwargs):
        await asyncio.sleep(0.05)
        return await super().bulk_update(**kwargs)

    async def bulk_update_sort(self, **kwargs):
        await asyncio.sleep(0.05)
        return await super().bulk_update_sort(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['create', 'single', 'sort', 'one_c'])
async def test_parent_deletion_cannot_leave_an_active_child_in_real_postgres(category_tree_database, kind):
    factory, ids, prefix = category_tree_database
    checked = asyncio.Event()

    class DelayedDeleteGuard(CategoryRepository):
        async def has_active_children(self, **kwargs):
            result = await super().has_active_children(**kwargs)
            checked.set()
            await asyncio.sleep(0.05)
            return result

    def arguments(session, repository):
        return dict(
            session=session, redis_service=FakeRedisService(), user=build_user(),
            commiter=SACommiter(session), permission_service=PermissionService(),
            category_repository=repository, admin_audit_log_repository=FakeAuditLogRepository(),
            audit_log_service=AuditLogService(), category_cache_service=CategoryCacheService(),
            admin_category_cache_service=AdminCategoryCacheService(),
        )

    async def remove():
        async with factory() as session:
            try:
                await AdminCategoryService().delete_category(
                    category_id=ids[0], product_repository=ProductRepository(),
                    product_cache_service=FakeProductCacheService(),
                    **arguments(session, DelayedDeleteGuard()),
                )
                return 'deleted'
            except CategoryHasActiveChildrenError:
                await session.rollback()
                return 'children_conflict'

    async def attach():
        await asyncio.wait_for(checked.wait(), timeout=3)
        async with factory() as session:
            try:
                kwargs = arguments(session, CategoryRepository())
                if kind == 'create':
                    await AdminCategoryService().create_category(
                        data=AdminCategoryCreateRequest(name='Tree delete new child', slug=prefix+'-new', parent_id=ids[0]),
                        product_repository=ProductRepository(), upload_repository=FakeUploadRepository(), **kwargs,
                    )
                elif kind == 'single':
                    await AdminCategoryService().update_category(
                        category_id=ids[1], data=AdminCategoryUpdateRequest(parent_id=ids[0]),
                        product_repository=ProductRepository(), upload_repository=FakeUploadRepository(),
                        product_cache_service=FakeProductCacheService(), category_tree_service=CategoryTreeService(), **kwargs,
                    )
                elif kind == 'sort':
                    await AdminCategoryService().sort_categories(
                        data=AdminCategorySortRequest(items=[{'category_id': ids[1], 'parent_id': ids[0], 'sort_order': 0}]),
                        category_tree_service=CategoryTreeService(), **kwargs,
                    )
                else:
                    result = await OneCImportService().import_categories(
                        session=session, redis_service=FakeRedisService(),
                        data=OneCCategoryImportRequest(items=[OneCCategoryImportItem(
                            external_1c_id=prefix+'-1', name='Tree regression 1', parent_external_1c_id=prefix+'-0',
                        )]),
                        commiter=SACommiter(session), category_repository=CategoryRepository(),
                        integration_log_repository=FakeIntegrationLogRepository(), category_sync_service=CategorySyncService(),
                        integration_log_service=IntegrationLogService(), category_cache_service=CategoryCacheService(),
                        admin_category_cache_service=AdminCategoryCacheService(), product_cache_service=ProductCacheService(),
                    )
                    assert result.skipped == 1
                    assert len(result.errors) == 1
                    assert result.errors[0].field == 'parent_external_1c_id'
                    return 'parent_missing_skipped'
                return 'updated'
            except CategoryNotFoundError:
                await session.rollback()
                return 'parent_not_found'

    results = await asyncio.wait_for(asyncio.gather(remove(), attach()), timeout=8)
    async with factory() as session:
        parent = await session.get(Category, ids[0])
        children = (await session.scalars(select(Category).where(Category.parent_id == ids[0], Category.is_deleted.is_(False)))).all()
        assert not (parent.is_deleted and children)
    assert results[0] == 'deleted'
    assert results[1] == ('parent_missing_skipped' if kind == 'one_c' else 'parent_not_found')


@pytest.mark.asyncio
@pytest.mark.parametrize('kinds', [('single', 'single'), ('sort', 'single'), ('sort', 'sort'), ('one_c', 'single'), ('one_c', 'sort'), ('one_c', 'one_c')])
async def test_opposing_parent_changes_cannot_commit_a_cycle_in_real_postgres(category_tree_database, kinds):
    factory, ids, prefix = category_tree_database
    start = asyncio.Event()

    async def change(category_id, parent_id, kind):
        async with factory() as session:
            await start.wait()
            arguments = dict(
                session=session,
                redis_service=FakeRedisService(),
                user=build_user(),
                commiter=SACommiter(session),
                permission_service=PermissionService(),
                category_repository=DelayedCategoryRepository(),
                admin_audit_log_repository=FakeAuditLogRepository(),
                audit_log_service=AuditLogService(),
                category_tree_service=CategoryTreeService(),
                category_cache_service=CategoryCacheService(),
                admin_category_cache_service=AdminCategoryCacheService(),
            )
            try:
                if kind == 'one_c':
                    await OneCImportService().import_categories(
                        session=session,
                        redis_service=FakeRedisService(),
                        data=OneCCategoryImportRequest(items=[OneCCategoryImportItem(
                            external_1c_id=prefix+'-'+str(ids.index(category_id)),
                            name='Tree regression '+str(ids.index(category_id)),
                            parent_external_1c_id=prefix+'-'+str(ids.index(parent_id)),
                        )]),
                        commiter=SACommiter(session),
                        category_repository=DelayedCategoryRepository(),
                        integration_log_repository=FakeIntegrationLogRepository(),
                        category_sync_service=CategorySyncService(),
                        integration_log_service=IntegrationLogService(),
                        category_cache_service=CategoryCacheService(),
                        admin_category_cache_service=AdminCategoryCacheService(),
                        product_cache_service=ProductCacheService(),
                    )
                elif kind == 'sort':
                    await AdminCategoryService().sort_categories(
                        data=AdminCategorySortRequest(items=[{'category_id': category_id, 'parent_id': parent_id, 'sort_order': 0}]),
                        **arguments,
                    )
                else:
                    await AdminCategoryService().update_category(
                        category_id=category_id,
                        data=AdminCategoryUpdateRequest(parent_id=parent_id),
                        product_repository=ProductRepository(),
                        upload_repository=FakeUploadRepository(),
                        product_cache_service=FakeProductCacheService(),
                        **arguments,
                    )
                return 'updated'
            except CategoryCycleError:
                await session.rollback()
                return 'rejected'

    tasks = [asyncio.create_task(change(ids[0], ids[1], kinds[0])), asyncio.create_task(change(ids[1], ids[0], kinds[1]))]
    start.set()
    results = await asyncio.gather(*tasks)
    async with factory() as session:
        rows = (await session.scalars(select(Category).where(Category.id.in_(ids)))).all()
        parents = {row.id: row.parent_id for row in rows}
        assert not (parents[ids[0]] == ids[1] and parents[ids[1]] == ids[0])
    assert sorted(results) == ['rejected', 'updated']


@pytest.mark.asyncio
async def test_parallel_category_imports_keep_one_external_identity_in_real_postgres(category_tree_database):
    factory, _, prefix = category_tree_database
    external_id = prefix+'-fresh'
    data = OneCCategoryImportRequest(items=[OneCCategoryImportItem(external_1c_id=external_id, name='Concurrent root import', slug=external_id)])
    start = asyncio.Event()

    async def import_once():
        async with factory() as session:
            await start.wait()
            result = await CategorySyncService().upsert_categories_from_1c(
                session=session, data=data, category_repository=DelayedCategoryRepository(),
            )
            await session.commit()
            return result

    tasks = [asyncio.create_task(import_once()) for _ in range(2)]
    start.set()
    results = await asyncio.gather(*tasks)
    assert sum(result.created for result in results) == 1
    assert sum(result.updated for result in results) == 1
    assert all(result.skipped == 0 and result.errors == [] for result in results)
    async with factory() as session:
        ids = (await session.scalars(select(Category.id).where(Category.external_1c_id == external_id))).all()
        assert len(ids) == 1


@pytest.mark.asyncio
async def test_category_page_query_count_is_constant(category_tree_database):
    from sqlalchemy import event
    from source.schemas.pydantic.admin_category import AdminCategoryListQueryParams

    factory, _, prefix = category_tree_database
    async with factory() as session:
        connection = await session.connection()
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(connection.sync_connection, "before_cursor_execute", record)
        try:
            categories = await CategoryRepository().bulk_create(session=session, items=[
                {"name": f"{prefix} {i}", "slug": f"{prefix}-extra-{i}"} for i in range(50)
            ])
            assert len(statements) == 1
            statements.clear()
            await ProductRepository().bulk_create(session=session, items=[
                {"name": f"{prefix} {i}", "slug": f"{prefix}-prod-{i}", "price": 50, "unit": "шт", "category_id": cat.id}
                for i, cat in enumerate(categories)
            ])
            assert len(statements) == 1
            for size in (1, 50):
                statements.clear()
                result = await AdminCategoryService().get_categories(
                    session=session, redis_service=FakeRedisService(), user=build_user(),
                    query=AdminCategoryListQueryParams(limit=size, q=f"{prefix}-extra"),
                    permission_service=PermissionService(), category_repository=CategoryRepository(),
                    product_repository=ProductRepository(), admin_category_cache_service=AdminCategoryCacheService(),
                )
                assert len(result.items) == size
                assert all(item.products_count == 1 for item in result.items)
                assert len(statements) == 3
        finally:
            event.remove(connection.sync_connection, "before_cursor_execute", record)
