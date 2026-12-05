from decimal import Decimal
from uuid import uuid4
import pytest
from sqlalchemy import delete, select
from source.db.models.cart import Cart
from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
@pytest.mark.parametrize('kind,minimum,step', [('piece','3','1'),('weight','0.001','0.1')])
async def test_favorite_and_cart_use_the_actual_product_quantity_contract(address_database, staff_api, kind, minimum, step):
    factory, user_id = address_database
    api, _ = staff_api
    product_id = None
    try:
        async with factory() as session:
            owner = await session.get(User, user_id)
            point = await session.scalar(select(PickupPoint).where(PickupPoint.is_active.is_(True), PickupPoint.is_deleted.is_(False)).order_by(PickupPoint.sort_order, PickupPoint.id).limit(1))
            product = Product(name='Favorite quantity contract', slug='audit-favorite-quantity-'+uuid4().hex, article='FAVORITE-QUANTITY',
                price=1000, unit='шт' if kind == 'piece' else 'кг', product_type=kind, min_quantity=Decimal(minimum),
                quantity_step=Decimal(step), stock_quantity=10, is_halal=True)
            session.add(product)
            await session.flush()
            product_id = product.id
            session.add(ProductStock(product_id=product_id,pickup_point_id=point.id,price=1000,stock_quantity=10))
            await session.commit()
            token = AuthService().create_access_token(user_id=user_id, role=owner.role)
        query='?store_id='+str(point.id)
        assert (await call(api,f'/api/favorites/{product_id}'+query,'POST',token=token))[0] in {200,201}
        for _ in range(2):
            status, favorites = await call(api,'/api/favorites'+query,token=token)
            assert status == 200 and favorites['total'] == 1
            item = favorites['items'][0]
            assert Decimal(item['min_quantity']) == Decimal(minimum)
            assert Decimal(item['quantity_step']) == Decimal(step)
            assert item['is_halal'] is True and item['article'] == 'FAVORITE-QUANTITY'
        status, response = await call(api,'/api/cart/items'+query,'POST',{'product_id':product_id,'quantity':minimum},token)
        assert status == 201
        assert Decimal(response['cart']['items'][0]['quantity']) == Decimal(minimum)
    finally:
        async with factory() as session:
            await session.execute(delete(Cart).where(Cart.user_id == user_id))
            if product_id:
                await session.execute(delete(ProductStock).where(ProductStock.product_id == product_id))
                await session.execute(delete(Product).where(Product.id == product_id))
            await session.commit()
