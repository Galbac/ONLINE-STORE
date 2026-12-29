import pytest

from source.db.models.category import Category
from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.repositories.category import CategoryRepository
from source.schemas.pydantic.category import CategoryListQueryParams
from source.tests.api.test_category_tree_concurrency import category_tree_database


@pytest.mark.asyncio
async def test_category_cover_uses_only_available_products_from_the_selected_store(category_tree_database):
    factory, (parent_id, category_id), prefix = category_tree_database
    repo = CategoryRepository()
    async with factory() as session:
        category = await session.get(Category, category_id)
        category.parent_id = parent_id
        first, second = PickupPoint(name="First"), PickupPoint(name="Second")
        items = [
            Product(
                category_id=category_id, name=key, slug=f"{prefix}-{key}", unit="шт", price=100,
                stock_quantity=3, is_available=key != "disabled", preview_image_url=f"/media/{key}.png",
            )
            for key in ("disabled", "other", "stockless", "visible")
        ]
        session.add_all([first, second, *items])
        await session.flush()
        for item, store, qty in zip(items, (first, second, first, first), (3, 3, 0, 2), strict=True):
            session.add(ProductStock(product_id=item.id, pickup_point_id=store.id, stock_quantity=qty))
        await session.flush()

        async def check_cover(store, expected, count):
            session.info["store_id"] = store.id
            query = CategoryListQueryParams(parent_id=parent_id, store_id=store.id, include_empty=True)
            listing = await repo.get_active_list(session=session, query=query)
            tree = await repo.get_active_all(session=session)
            children = await repo.get_active_children(session=session, parent_id=parent_id)
            for result in (listing, tree, children):
                entry = next(row for row in result if row.id == category_id)
                assert entry.image_url == expected
                assert entry.products_count == count

        await check_cover(first, "/media/visible.png", 1)
        await check_cover(second, "/media/other.png", 1)
        assert category.image_url is None
        category.image_url = "/media/custom.png"
        await session.flush()
        await check_cover(first, "/media/custom.png", 1)
        category.image_url = None
        items[-1].is_deleted = True
        await session.flush()
        await check_cover(first, None, 0)
