from decimal import Decimal, ROUND_HALF_UP


def public_old_price(price: Decimal, regular_price: Decimal, old_price: Decimal | None) -> Decimal | None:
    before_discount = max(regular_price, old_price) if old_price is not None else regular_price
    return before_discount if before_discount > price else None


def calculate_discount_percent(*, price: Decimal, old_price: Decimal | None) -> int | None:
    if old_price is None or old_price <= price or old_price <= 0:
        return None
    discount = ((old_price - price) / old_price * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(discount)


def build_stock_display(*, is_available: bool, stock_quantity: Decimal, unit: str = "шт") -> str:
    return build_detailed_stock_display(is_available=is_available, stock_quantity=stock_quantity, unit=unit)


def build_detailed_stock_display(*, is_available: bool, stock_quantity: Decimal, unit: str) -> str:
    if not is_available or stock_quantity <= 0:
        return "Нет в наличии"
    if stock_quantity <= 3:
        normalized_quantity = stock_quantity.normalize()
        return f"Осталось {normalized_quantity} {unit}"
    return "В наличии"
