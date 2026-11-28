from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from source.db.models.product_stock import ProductStock


def product_session(products, *, store_id=None):
    stocks = [ProductStock(product_id=p.id, pickup_point_id=store_id,
                           stock_quantity=p.stock_quantity, reserved_quantity=Decimal('0'))
              for p in products] if store_id is not None else []

    async def execute(statement):
        entity = statement.column_descriptions[0].get('entity')
        result = MagicMock()
        result.scalars.return_value.all.return_value = stocks if entity is ProductStock else products
        return result

    return SimpleNamespace(info={'store_id': store_id}, execute=AsyncMock(side_effect=execute),
                           flush=AsyncMock(), refresh=AsyncMock(), add=MagicMock(), stocks=stocks)
