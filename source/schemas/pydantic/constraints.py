from decimal import Decimal
from typing import Annotated

from pydantic import Field


DatabaseId = Annotated[int, Field(ge=1, le=2**63 - 1)]
# OFFSET may be bound as int32; even the largest supported limit must fit.
PaginationPage = Annotated[int, Field(ge=1, le=(2**31 - 1) // 1000)]
PaginationLimit = Annotated[int, Field(ge=1, le=100)]
PaginationOffset = Annotated[int, Field(ge=0, le=2**31 - 1)]
LookbackDays = Annotated[int, Field(ge=1, le=365000)]
PriceFilter = Annotated[Decimal, Field(ge=0, le=Decimal("9999999999.99"))]
MoneyAmount = Annotated[Decimal, Field(max_digits=12, decimal_places=2)]
ProductQuantity = Annotated[Decimal, Field(max_digits=12, decimal_places=3)]
