from uuid import uuid4
import pytest
from sqlalchemy import delete, select
from source.db.models.order import Order
from source.db.models.pickup_point import PickupPoint
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
async def test_assigned_picker_print_and_operations_do_not_expose_another_store_order(address_database, staff_api):
    factory, owner_id = address_database
    api, admin = staff_api
    marker = uuid4().hex[:12]
    point_ids = []
    order_ids = []
    picker_id = None
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            for index in range(2):
                point = PickupPoint(name=f'Print boundary {marker} {index}', city='Audit', address='Test address')
                session.add(point)
                await session.flush()
                point_ids.append(point.id)
                order = Order(user_id=owner_id, order_number=f'PRINT-BOUNDARY-{marker}-{index}', status='confirmed',
                    fulfilling_store_id=point.id, pickup_point_id=point.id, delivery_type='pickup', payment_method='on_delivery',
                    payment_status='unpaid', customer_name=owner.name, customer_phone=owner.phone, subtotal=5000, final_price=5000, items_count=0)
                session.add(order)
                await session.flush()
                order_ids.append(order.id)
            picker = User(name='Assigned print picker', phone='+7994'+str(uuid4().int % 10**7).zfill(7), role='picker',
                assigned_pickup_point_id=point_ids[0], password_hash=AuthService().hash_password('AuditPicker123'))
            session.add(picker)
            await session.flush()
            picker_id = picker.id
            login_phone = picker.phone
            await session.commit()
        status, login = await call(api, '/api/admin/auth/login', 'POST', {'login': login_phone, 'password': 'AuditPicker123'})
        assert status == 200
        token = login['access_token']
        status, queue = await call(api, '/api/admin/orders/assembly', token=token)
        assert status == 200 and [item['id'] for item in queue['items']] == [order_ids[0]]
        status, own = await call(api, f'/api/admin/orders/{order_ids[0]}/print?format=json', token=token)
        assert status == 200 and own['order_number'] == f'PRINT-BOUNDARY-{marker}-0'
        status, denied = await call(api, f'/api/admin/orders/{order_ids[1]}/print?format=json', token=token)
        assert status == 404
        assert marker not in str(denied) and owner.phone not in str(denied)
        status, _ = await call(api, f'/api/admin/orders/{order_ids[1]}/start-assembly', 'POST', {}, token)
        assert status == 403
        async with factory() as session:
            assert (await session.get(Order, order_ids[1])).status == 'confirmed'
        assert (await call(api, '/api/admin/orders/export', token=token))[0] == 403
        assert (await call(api, f'/api/admin/orders/{order_ids[1]}/print?format=json', token=admin))[0] == 200
    finally:
        async with factory() as session:
            if order_ids:
                await session.execute(delete(Order).where(Order.id.in_(order_ids)))
            if picker_id:
                await session.execute(delete(User).where(User.id == picker_id))
            if point_ids:
                await session.execute(delete(PickupPoint).where(PickupPoint.id.in_(point_ids)))
            await session.commit()
