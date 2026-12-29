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
@pytest.mark.parametrize("role", ["picker", "manager", "admin"])
async def test_assigned_staff_orders_are_limited_to_their_store(address_database, staff_api, role):
    factory, owner_id = address_database
    api, admin = staff_api
    marker = uuid4().hex[:12]
    point_ids = []
    order_ids = []
    staff_id = None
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
            staff = User(name='Assigned staff', phone='+7994'+str(uuid4().int % 10**7).zfill(7), role=role,
                assigned_pickup_point_id=point_ids[0], password_hash=AuthService().hash_password('AuditPicker123'))
            session.add(staff)
            await session.flush()
            staff_id = staff.id
            login_phone = staff.phone
            await session.commit()
        status, login = await call(api, '/api/admin/auth/login', 'POST', {'login': login_phone, 'password': 'AuditPicker123'})
        assert status == 200
        token = login['access_token']
        if role in {"manager", "admin"}:
            for path in (f"/api/admin/orders?q={marker}", f"/api/admin/users/{owner_id}/orders"):
                status, all_orders = await call(api, path, token=admin)
                assert status == 200 and all_orders["total"] == 2
                status, scoped = await call(api, path, token=token)
                assert status == 200 and scoped["total"] == 1
                assert [item["id"] for item in scoped["items"]] == [order_ids[0]]
            own_path = f"/api/admin/orders/{order_ids[0]}"
            other_path = f"/api/admin/orders/{order_ids[1]}"
            assert (await call(api, own_path, token=token))[0] == 200
            assert (await call(api, other_path, token=admin))[0] == 200
            assert (await call(api, other_path, token=token))[0] == 404
            assert (await call(api, other_path, "PATCH", {"internal_comment": marker}, token))[0] == 404
            async with factory() as session:
                assert (await session.get(Order, order_ids[1])).internal_comment != marker
            return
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
            if staff_id:
                await session.execute(delete(User).where(User.id == staff_id))
            if point_ids:
                await session.execute(delete(PickupPoint).where(PickupPoint.id.in_(point_ids)))
            await session.commit()
