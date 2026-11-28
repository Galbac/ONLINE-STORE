import asyncio
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, delete, or_

from source.db.models.category import Category
from source.db.models.product import Product
from source.db.sa_commiter import SACommiter
from source.errors.category import CategoryNotFoundError
from source.repositories.category import CategoryRepository
from source.repositories.product import ProductRepository
from source.schemas.pydantic.admin_product import AdminProductCreateRequest, AdminProductUpdateRequest
from source.schemas.pydantic.one_c import OneCProductImportItem, OneCProductImportRequest
from source.services.admin_category import AdminCategoryService
from source.services.admin_product import AdminProductService
from source.services.admin_auth import PermissionService, AuditLogService
from source.services.category_cache import CategoryCacheService
from source.services.admin_category_cache import AdminCategoryCacheService
from source.services.admin_product_cache import AdminProductCacheService
from source.services.one_c import ProductSyncService, SlugService
from source.tests.api.test_category_tree_concurrency import category_tree_database
from source.tests.unit.services.test_admin_product_service import FakeRedisService, FakeAuditLogRepository, FakeProductCacheService
from source.tests.unit.services.test_admin_category_service import build_user


@pytest_asyncio.fixture
async def product_category_database(category_tree_database):
    factory, ids, prefix = category_tree_database
    try:
        async with factory() as session:
            product = Product(name=prefix+' existing', slug=prefix+'-existing', category_id=ids[1], price=Decimal('10'), unit='шт', product_type='piece', quantity_step=Decimal('1'), min_quantity=Decimal('1'), stock_quantity=Decimal('10'))
            session.add(product)
            await session.commit()
            product_id = product.id
        yield factory, ids, prefix, product_id
    finally:
        async with factory() as session:
            products = (await session.scalars(select(Product).where(or_(Product.slug.startswith(prefix, autoescape=True), Product.external_1c_id.startswith(prefix, autoescape=True))))).all()
            assert all(product.name.startswith(prefix) for product in products)
            await session.execute(delete(Product).where(Product.id.in_([product.id for product in products])))
            await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['create', 'update', 'one_c'])
async def test_category_deletion_cannot_race_a_product_assignment_in_real_postgres(product_category_database, kind):
    factory, ids, prefix, product_id = product_category_database
    checked = asyncio.Event()

    class DelayedProductGuard(ProductRepository):
        async def exists_by_category_id(self, **kwargs):
            result = await super().exists_by_category_id(**kwargs)
            checked.set()
            await asyncio.sleep(0.05)
            return result

    def arguments(session):
        return dict(session=session, redis_service=FakeRedisService(), user=build_user(), commiter=SACommiter(session), permission_service=PermissionService(), category_repository=CategoryRepository(), admin_audit_log_repository=FakeAuditLogRepository(), product_cache_service=FakeProductCacheService(), admin_category_cache_service=AdminCategoryCacheService())

    async def remove():
        async with factory() as session:
            await AdminCategoryService().delete_category(category_id=ids[0], product_repository=DelayedProductGuard(), audit_log_service=AuditLogService(), category_cache_service=CategoryCacheService(), **arguments(session))
            return 'deleted'

    async def assign():
        await asyncio.wait_for(checked.wait(), timeout=3)
        async with factory() as session:
            try:
                if kind == 'one_c':
                    result = await ProductSyncService().upsert_products_from_1c(session=session, data=OneCProductImportRequest(items=[OneCProductImportItem(external_1c_id=prefix+'-import', name=prefix+' imported', category_external_1c_id=prefix+'-0', unit='шт', product_type='piece', quantity_step=1, min_quantity=1)]), product_repository=ProductRepository(), category_repository=CategoryRepository(), slug_service=SlugService())
                    await session.commit()
                    assert result.created == 0
                    assert result.updated == 0
                    assert result.skipped == 1
                    assert len(result.errors) == 1
                    assert result.errors[0].field == 'category_external_1c_id'
                    return 'deleted_category_skipped'
                if kind == 'create':
                    await AdminProductService().create_product(data=AdminProductCreateRequest(name=prefix+' created', slug=prefix+'-created', category_id=ids[0], price=10, unit='шт', product_type='piece', quantity_step=1, min_quantity=1, stock_quantity=10, low_stock_threshold=1), product_repository=ProductRepository(), admin_product_cache_service=AdminProductCacheService(), category_cache_service=CategoryCacheService(), **arguments(session))
                else:
                    await AdminProductService().update_product(product_id=product_id, data=AdminProductUpdateRequest(category_id=ids[0]), product_repository=ProductRepository(), admin_product_cache_service=AdminProductCacheService(), **arguments(session))
                return 'assigned'
            except CategoryNotFoundError:
                await session.rollback()
                return 'category_not_found'

    result = await asyncio.wait_for(asyncio.gather(remove(), assign()), timeout=8)
    async with factory() as session:
        category = await session.get(Category, ids[0])
        products = (await session.scalars(select(Product).where(Product.category_id == ids[0], Product.is_deleted.is_(False)))).all()
        assert category.is_deleted is True
        assert products == []
        assert (await session.get(Product, product_id)).category_id == ids[1]
    assert result == ['deleted', 'deleted_category_skipped' if kind == 'one_c' else 'category_not_found']
