from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from source.db.models.product import Product
from source.db.models.product_image import ProductImage
from source.repositories.product import ProductRepository
from source.schemas.pydantic.product import ProductShortResponse, ProductDetailResponse

from source.db.models.product_stock import ProductStock
from source.utils.product import build_stock_display, calculate_discount_percent


class StoreCatalogService:
    async def get_stocks(self, *, session: AsyncSession, product_ids: list[int], store_id: int, for_update: bool = False) -> dict[int, ProductStock]:
        statement = select(ProductStock).where(
            ProductStock.product_id.in_(product_ids),
            ProductStock.pickup_point_id == store_id,
        ).order_by(ProductStock.product_id)
        if for_update:
            statement = statement.with_for_update()
        result = await session.execute(statement)
        return {stock.product_id: stock for stock in result.scalars().all()}

    async def scope_products(self, *, session: AsyncSession, products: list[Product], store_id: int | None, for_update: bool = False) -> list[Product] | list[SimpleNamespace]:
        if not products or not hasattr(session, "execute"):
            return products
        product_ids = [product.id for product in products]
        stocks = {} if store_id is None else await self.get_stocks(
            session=session, product_ids=product_ids,
            store_id=store_id, for_update=for_update,
        )
        prices = await ProductRepository().get_public_prices(session=session, product_ids=product_ids, store_id=store_id)
        if store_id is None and not prices:
            return products
        scoped = []
        for product in products:
            stock = stocks.get(product.id)
            values = {column.key: getattr(product, column.key) for column in product.__mapper__.columns}
            if store_id is not None:
                values["stock_quantity"] = stock.stock_quantity if stock else Decimal("0")
                values["is_available"] = bool(product.is_available and stock and stock.stock_quantity > 0)
            if product.id in prices:
                values["price"], values["old_price"], _ = prices[product.id]
            scoped.append(SimpleNamespace(**values))
        return scoped

    async def scope_responses(self, *, session: AsyncSession, items: list[ProductShortResponse] | list[ProductDetailResponse], store_id: int | None) -> list[ProductShortResponse] | list[ProductDetailResponse]:
        if not items or not hasattr(session, "execute"):
            return items
        product_ids = [item.id for item in items]
        stocks = {} if store_id is None else await self.get_stocks(
            session=session, product_ids=product_ids, store_id=store_id,
        )
        prices = await ProductRepository().get_public_prices(session=session, product_ids=product_ids, store_id=store_id)
        galleries: dict[int, list[str]] = {}
        images = await session.execute(
            select(ProductImage.product_id, ProductImage.url)
            .where(ProductImage.product_id.in_(product_ids), ProductImage.is_deleted.is_(False))
            .order_by(ProductImage.product_id, ProductImage.is_main.desc(), ProductImage.sort_order, ProductImage.id)
        )
        for product_id, url in images:
            galleries.setdefault(product_id, []).append(url)
        scoped = []
        for item in items:
            price, old_price, active = prices.get(item.id, (item.price, item.old_price, False))
            pricing = {
                "gallery_urls": galleries.get(item.id, []),
                "price": price,
                "old_price": old_price,
                "discount_percent": calculate_discount_percent(price=price, old_price=old_price),
            }
            if store_id is None:
                scoped.append(item.model_copy(update=pricing))
                continue
            stock = stocks.get(item.id)
            quantity = stock.stock_quantity if stock else Decimal("0")
            available = quantity > 0 and active
            scoped.append(item.model_copy(update={
                **pricing,
                "stock_quantity": quantity,
                "store_stock_quantity": quantity,
                "store_is_available": available,
                "is_available": available,
                "stock_display": build_stock_display(is_available=available, stock_quantity=quantity, unit=item.unit),
            }))
        return scoped
