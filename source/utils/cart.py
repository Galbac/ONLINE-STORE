from decimal import Decimal


def validate_product_quantity(*, quantity: Decimal, available_quantity: Decimal, quantity_step: Decimal, min_quantity: Decimal = Decimal("0")) -> Decimal:
    quantity_to_add = min(quantity, available_quantity)
    if quantity_to_add <= 0 or quantity_to_add < min_quantity:
        return Decimal("0")

    if quantity_step <= 0:
        return quantity_to_add

    from_zero = (quantity_to_add // quantity_step) * quantity_step
    from_minimum = min_quantity + ((quantity_to_add - min_quantity) // quantity_step) * quantity_step
    result = max(from_zero, from_minimum)
    return result if result >= min_quantity else Decimal("0")


def is_quantity_valid_for_step(*, quantity: Decimal, quantity_step: Decimal, min_quantity: Decimal | None = None) -> bool:
    if quantity_step <= 0:
        return True
    if quantity % quantity_step == 0:
        return True
    if min_quantity is not None and (quantity - min_quantity) % quantity_step == 0:
        return True
    return False


def calculate_cart_totals(items) -> tuple[Decimal, Decimal, Decimal]:
    total_price = sum((item.total_price for item in items), Decimal("0"))
    discount_amount = Decimal("0")
    final_price = total_price - discount_amount
    return total_price, discount_amount, final_price
