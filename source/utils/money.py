from decimal import Decimal

from source.errors.auth import CalculatedAmountLimitError


def validate_calculated_amount(amount: Decimal) -> Decimal:
    if not amount.is_finite() or abs(amount) > Decimal("9999999999.99"):
        raise CalculatedAmountLimitError
    return amount
