from decimal import Decimal, ROUND_HALF_UP


def normalize_promo_code(code: str) -> str:
    return code.strip().upper()


def calculate_promo_discount(*, discount_type: str, discount_value: Decimal, amount: Decimal, max_discount_amount: Decimal | None = None) -> Decimal:
    if discount_type == "percent":
        discount = amount * discount_value / Decimal("100")
    else:
        discount = min(discount_value, amount)
    if max_discount_amount is not None:
        discount = min(discount, max_discount_amount)
    return discount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
