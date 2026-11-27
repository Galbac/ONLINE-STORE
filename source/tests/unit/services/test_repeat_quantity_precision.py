from decimal import Decimal

import pytest

from source.services.stock import StockService
from source.tests.unit.services import test_order_service as orders
from source.tests.unit.services import test_profile_service as profile
from source.utils.cart import validate_product_quantity


@pytest.mark.parametrize("requested,available,minimum,expected", [
    ("1.005", "10", "1.005", "1.005"),
    ("1.005", "1.004", "1.005", "0"),
    ("2.005", "1.15", "1.005", "1.105"),
    ("2.010", "10", "1.005", "2.005"),
    ("2.1", "10", "1.005", "2.1"),
    ("0.1", "10", "0.1", "0.1"),
])
def test_repeat_quantity_respects_minimum_and_step(requested, available, minimum, expected):
    quantity = validate_product_quantity(
        quantity=Decimal(requested), available_quantity=Decimal(available),
        quantity_step=Decimal("0.1"), min_quantity=Decimal(minimum),
    )
    assert quantity == Decimal(expected)
    assert quantity <= min(Decimal(requested), Decimal(available))
    if quantity:
        product = orders.build_product(quantity_step=Decimal("0.1"))
        product.min_quantity = Decimal(minimum)
        StockService().validate_quantity(product=product, quantity=quantity)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing,expected", [("0", "1.005"), ("1.005", "2.005")])
async def test_order_repeat_preserves_grams_and_adds_a_valid_cart_total(existing, expected):
    product = orders.build_product(quantity_step=Decimal("0.1"))
    product.min_quantity = Decimal("1.005")
    item = orders.build_order_item()
    item.quantity = Decimal("1.005")
    result = await orders.execute_repeat_order(
        products=[product], order_items=[item],
        cart_items=[orders.build_cart_item(quantity=Decimal(existing))] if Decimal(existing) else [],
    )
    assert result.response.cart.items[0].quantity == Decimal(expected)
    StockService().validate_quantity(product=product, quantity=result.response.cart.items[0].quantity)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing,expected", [("0", "1.005"), ("1.005", "2.005")])
async def test_profile_repeat_preserves_grams_and_adds_a_valid_cart_total(existing, expected):
    product = profile.build_product(product_id=55, price=Decimal("10"), stock_quantity=Decimal("10"), quantity_step=Decimal("0.1"))
    product.min_quantity = Decimal("1.005")
    cart_items = profile.FakeCartItemRepository()
    if Decimal(existing):
        cart_items.items = [orders.build_cart_item(quantity=Decimal(existing))]
    result = await profile.execute_repeat_order(
        user_repository=profile.FakeUserRepository(profile.build_user()),
        product_repository=profile.FakeProductRepository(products={55: product}),
        order_item_repository=profile.FakeOrderItemRepository(order_items=[
            profile.build_order_item(product_id=55, quantity=Decimal("1.005"), price=Decimal("10")),
        ]),
        cart_item_repository=cart_items,
    )
    assert result.cart.items[0].quantity == Decimal(expected)
    StockService().validate_quantity(product=product, quantity=result.cart.items[0].quantity)
