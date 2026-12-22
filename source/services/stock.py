from decimal import Decimal
from datetime import datetime

from source.config.settings import settings
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.db.models.order_item import OrderItem
from sqlalchemy import func, select, update
from source.errors.auth import (
    CartInsufficientStockError,
    CartPieceQuantityMustBeIntegerError,
    CartQuantityBelowMinimumError,
    CartQuantityStepError,
    OrderItemsNotFoundError,
    OrderUnavailableItemsError,
)
from source.utils.cart import is_quantity_valid_for_step
from source.services.store_catalog import StoreCatalogService


class StockService:
    def calculate_new_stock(
        self,
        *,
        current_stock: Decimal,
        quantity: Decimal,
        operation: str,
    ) -> Decimal:
        match operation:
            case "set":
                new_stock = quantity
            case "increase":
                new_stock = current_stock + quantity
            case "decrease":
                new_stock = current_stock - quantity
            case _:
                raise ValueError("Некорректная операция изменения остатка")
        if new_stock < 0:
            raise ValueError("Количество остатка не может быть отрицательным")
        if new_stock > Decimal("999999999.999"):
            raise ValueError("Количество остатка превышает допустимый предел")
        return new_stock

    def validate_stock_quantity(self, *, product: Product, stock_quantity: Decimal) -> None:
        if stock_quantity < 0:
            raise ValueError("Количество остатка не может быть отрицательным")
        if (
            settings.products.piece_stock_integer_required
            and product.product_type == "piece"
            and stock_quantity != stock_quantity.to_integral_value()
        ):
            raise ValueError("Количество остатка для штучных товаров должно быть целым числом")

    def validate_quantity(self, *, product: Product, quantity: Decimal) -> None:
        if product.product_type == "piece" and quantity != quantity.to_integral_value():
            raise CartPieceQuantityMustBeIntegerError
        if quantity < product.min_quantity:
            raise CartQuantityBelowMinimumError
        if not is_quantity_valid_for_step(quantity=quantity, quantity_step=product.quantity_step, min_quantity=product.min_quantity):
            raise CartQuantityStepError

    def check_available_stock(self, *, product: Product, quantity: Decimal) -> None:
        if product.stock_quantity < quantity:
            raise CartInsufficientStockError(
                available_quantity=product.stock_quantity,
                requested_quantity=quantity,
                unit=product.unit,
                product_name=product.name,
            )

    def validate_order_items(self, *, cart_items: list, products_by_id: dict[int, Product]) -> list[dict]:
        unavailable_items: list[dict] = []
        for item in cart_items:
            product = products_by_id.get(item.product_id)
            if product is None or not product.is_active or product.is_deleted or not product.is_available:
                unavailable_items.append(
                    {
                        "product_id": item.product_id,
                        "name": product.name if product is not None else item.name,
                        "reason": "Нет в наличии в выбранном магазине",
                        "requested_quantity": item.quantity,
                        "available_quantity": Decimal("0"),
                    },
                )
                continue
            if product.stock_quantity < item.quantity:
                unavailable_items.append(
                    {
                        "product_id": product.id,
                        "name": product.name,
                        "reason": "Недостаточно товара в магазине",
                        "requested_quantity": item.quantity,
                        "available_quantity": product.stock_quantity,
                    },
                )
        return unavailable_items

    async def complete_order_reservation(self, *, session, order) -> None:
        if order.fulfilling_store_id is None:
            return
        result = await session.execute(
            select(OrderItem.product_id, func.sum(OrderItem.quantity))
            .where(OrderItem.order_id == order.id).group_by(OrderItem.product_id)
        )
        for product_id, quantity in result.all():
            await session.execute(
                update(ProductStock).where(
                    ProductStock.product_id == product_id,
                    ProductStock.pickup_point_id == order.fulfilling_store_id,
                ).values(reserved_quantity=func.greatest(0, ProductStock.reserved_quantity - quantity))
            )

    async def reserve_items(self, *, products_by_id: dict[int, Product], cart_items: list, session=None, store_id=None) -> None:
        if store_id is not None:
            stocks = await StoreCatalogService().get_stocks(
                session=session, product_ids=list(products_by_id), store_id=store_id, for_update=True,
            )
            for item in cart_items:
                stock = stocks.get(item.product_id)
                if stock is None or stock.stock_quantity < item.quantity:
                    raise OrderUnavailableItemsError([{
                        "product_id": item.product_id, "name": item.name,
                        "reason": "Недостаточно остатка в выбранном магазине",
                        "requested_quantity": item.quantity,
                        "available_quantity": stock.stock_quantity if stock else Decimal("0"),
                    }])
                stock.stock_quantity -= item.quantity
                stock.reserved_quantity += item.quantity
                stock.stock_updated_at = datetime.now(settings.tz)
        for item in cart_items:
            product = products_by_id[item.product_id]
            product.stock_quantity = max(Decimal("0"), product.stock_quantity - item.quantity) if store_id is not None else product.stock_quantity - item.quantity

    async def release_reserved_items(self, *, product_repository, session, products_by_id: dict[int, Product], order_items: list, store_id=None):
        if store_id is not None:
            stocks = await StoreCatalogService().get_stocks(
                session=session, product_ids=list(products_by_id), store_id=store_id, for_update=True,
            )
            for item in order_items:
                stock = stocks.get(item.product_id)
                if stock is None:
                    raise ValueError("Остаток магазина для отменяемого заказа не найден")
                stock.stock_quantity += item.quantity
                stock.reserved_quantity = max(Decimal("0"), stock.reserved_quantity - item.quantity)
                stock.stock_updated_at = datetime.now(settings.tz)
        return await product_repository.release_stock(
            session=session,
            products_by_id=products_by_id,
            order_items=order_items,
        )

    async def validate_order_reserve(self, *, session, order_items: list, product_repository) -> None:
        if not order_items:
            raise OrderItemsNotFoundError

        products = await product_repository.get_by_ids(
            session=session,
            product_ids=[item.product_id for item in order_items],
        )
        products_by_id = {product.id: product for product in products}
        unavailable_items = []
        for item in order_items:
            product = products_by_id.get(item.product_id)
            if product is None or not product.is_active or product.is_deleted or not product.is_available:
                unavailable_items.append(
                    {
                        "product_id": item.product_id,
                        "name": item.product_name,
                        "reason": "Товар недоступен",
                        "requested_quantity": item.quantity,
                        "available_quantity": Decimal("0"),
                    },
                )
                continue
            if product.stock_quantity < 0:
                unavailable_items.append(
                    {
                        "product_id": product.id,
                        "name": product.name,
                        "reason": "Проблемы с резервом",
                        "requested_quantity": item.quantity,
                        "available_quantity": product.stock_quantity,
                    },
                )
        if unavailable_items:
            raise OrderUnavailableItemsError(unavailable_items)


class StockMovementService:
    async def create_bulk(
        self,
        *,
        session,
        stock_movement_repository,
        items: list[dict],
    ):
        return await stock_movement_repository.bulk_create(session=session, items=items)

    async def create_log(
        self,
        *,
        session,
        stock_movement_repository,
        product_id: int,
        user_id: int,
        operation: str,
        quantity: Decimal,
        previous_stock_quantity: Decimal,
        new_stock_quantity: Decimal,
        low_stock_threshold: Decimal,
        reason: str | None,
    ):
        return await stock_movement_repository.create(
            session=session,
            product_id=product_id,
            user_id=user_id,
            operation=operation,
            quantity=quantity,
            previous_stock_quantity=previous_stock_quantity,
            new_stock_quantity=new_stock_quantity,
            low_stock_threshold=low_stock_threshold,
            reason=reason,
        )
