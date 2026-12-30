from datetime import datetime, time
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete

from source.config.settings import settings
from source.db.models.delivery_time_slot import DeliveryTimeSlot
from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.db.models.user import User
from source.tests.api.test_admin_export_filters import csv_ids
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["picker", "courier", "manager", "admin"])
async def test_assigned_staff_orders_are_limited_to_their_store(address_database, staff_api, role):
    factory, owner_id = address_database
    api, admin = staff_api
    marker = uuid4().hex[:12]
    point_ids = []
    order_ids = []
    staff_id = product_id = slot_id = None
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            product = Product(name=f"Товар {marker}", slug=f"stock-{marker}", price=50, unit="шт",
                              article=f"SKU-{marker}", preview_image_url=f"/media/{marker}.jpg",
                              stock_quantity=45, is_available=True)
            session.add(product)
            await session.flush()
            product_id = product.id
            method = 'delivery' if role == 'courier' else 'pickup'
            slot = DeliveryTimeSlot(delivery_type=method, start_time=time(12), end_time=time(15))
            session.add(slot)
            await session.flush()
            slot_id = slot.id
            for index in range(2):
                point = PickupPoint(name=f'Print boundary {marker} {index}', city='Audit', address='Test address')
                session.add(point)
                await session.flush()
                point_ids.append(point.id)
                session.add(ProductStock(product_id=product_id, pickup_point_id=point.id,
                                         stock_quantity=3 if index == 0 else 42, price=65 if index == 0 else 90))
                # Для менеджера товар куплен только в чужом магазине.
                has_item = index == 1 or role != "manager"
                order = Order(user_id=owner_id, order_number=f'PRINT-BOUNDARY-{marker}-{index}', status='assembled' if role == 'courier' else 'confirmed',
                    fulfilling_store_id=point.id, pickup_point_id=None if role == 'courier' else point.id,
                    delivery_type=method, payment_method='on_delivery', delivery_time_slot_id=slot_id,
                    delivery_date=datetime.now(settings.tz).date(),
                    payment_status='unpaid' if role == 'picker' else 'paid', customer_name=owner.name,
                    customer_phone=owner.phone, subtotal=5000, final_price=5000, items_count=int(has_item))
                session.add(order)
                await session.flush()
                order_ids.append(order.id)
                if not has_item:
                    continue
                session.add(OrderItem(
                    order_id=order.id, product_id=product.id, product_name="Название в момент покупки",
                    product_slug=product.slug, quantity=1, price=5000, total_price=5000, final_price=5000,
                    unit="шт", product_type="piece",
                ))
            await session.commit()
        login_phone = '+7994' + str(uuid4().int % 10**7).zfill(7)
        staff_path = '/api/admin/staff'
        create = {'name': f'Смена {marker}', 'phone': login_phone, 'password': 'AuditPicker123', 'role': role}
        assigned = 'assigned_pickup_point_id'
        status, staff = await call(api, staff_path, 'POST', {**create, assigned: point_ids[0]}, admin)
        assert status == 201, status
        staff_id = staff['id']
        detail = f'{staff_path}/{staff_id}'
        assert staff[assigned] == point_ids[0]
        status, staff = await call(api, detail, token=admin)
        assert status == 200 and staff[assigned] == point_ids[0]
        status, staff = await call(api, detail, 'PATCH', {'name': f'Сотрудник {marker}'}, admin)
        assert status == 200 and staff[assigned] == point_ids[0]
        status, users = await call(api, f'{staff_path}?q={marker}', token=admin)
        assert status == 200 and users['total'] == 1 and users['items'][0][assigned] == point_ids[0]
        other = f'{staff_path}?{assigned}={point_ids[1]}&q={marker}'
        status, empty = await call(api, other, token=admin)
        assert status == 200 and empty['total'] == 0
        status, login = await call(api, '/api/admin/auth/login', 'POST', {'login': login_phone, 'password': 'AuditPicker123'})
        assert status == 200
        token = login['access_token']
        assert login['user'][assigned] == point_ids[0]
        status, me = await call(api, '/api/admin/auth/me', token=token)
        assert status == 200 and me[assigned] == point_ids[0]
        if role in {"manager", "admin"}:
            assert (await call(api, other, token=token))[0] == 403
            status, users = await call(api, staff_path, token=token)
            assert status == 200 and [u['id'] for u in users['items']] == [staff_id]
            assert (await call(api, detail, 'PATCH', {assigned: None}, token))[0] == 403
            assert (await call(api, detail, 'PATCH', {assigned: point_ids[1]}, token))[0] == 403
            today = datetime.now(settings.tz).date().isoformat()
            sales = f"/api/admin/dashboard/sales?date_from={today}&date_to={today}"
            # Warm the network-wide cache before requesting the branch and check it again afterwards.
            assert (await call(api, "/api/admin/dashboard", token=admin))[0] == 200
            status, network_sales = await call(api, sales, token=admin)
            assert status == 200
            status, shift = await call(api, "/api/admin/dashboard", token=token)
            assert status == 200
            assert [item["id"] for item in shift["recent_orders"]] == [order_ids[0]]
            assert shift["orders"]["business_date"] == today
            assert shift["orders"]["store_id"] == point_ids[0]
            assert shift["orders"]["today_count"] == shift["orders"]["paid_today_count"] == 1
            assert Decimal(shift["sales"]["today_amount"]) == 5000
            status, sales_for_store = await call(api, sales, token=token)
            assert status == 200 and sales_for_store["orders_count"] == 1
            assert Decimal(sales_for_store["total_amount"]) == 5000
            status, report = await call(api, "/api/admin/dashboard/analytics?period=today", token=token)
            assert status == 200 and report["financial"]["orders_count"] == 1
            assert Decimal(report["financial"]["net_revenue"]) == 5000
            assert report["customers"]["repeat_customers"] == 0
            assert report["inventory"]["total_products"] == 1
            assert report["inventory"]["low_stock_count"] == 1
            assert Decimal(report["inventory"]["total_stock_value"]) == 195
            if role == "manager":
                assert [p["id"] for p in report["dead_stock"]] == [product_id]
                assert Decimal(report["dead_stock"][0]["price"]) == 65
            else:
                assert report["dead_stock"] == []
            assert (await call(api, sales, token=admin))[1] == network_sales
            for path in (f"/api/admin/orders?q={marker}", f"/api/admin/users/{owner_id}/orders"):
                status, all_orders = await call(api, path, token=admin)
                assert status == 200 and all_orders["total"] == 2
                status, scoped = await call(api, path, token=token)
                assert status == 200 and scoped["total"] == 1
                assert [item["id"] for item in scoped["items"]] == [order_ids[0]]
            export = f"/api/admin/orders/export?q={marker}&date_from={today}&date_to={today}"
            assert await csv_ids(api, export + "&status=confirmed", token) == [order_ids[0]]
            assert await csv_ids(api, export + "&status=new", token) == []
            assert await csv_ids(api, export + "&payment_status=unpaid", admin) == []
            own_path = f"/api/admin/orders/{order_ids[0]}"
            other_path = f"/api/admin/orders/{order_ids[1]}"
            status, detail = await call(api, own_path, token=token)
            assert status == 200
            if role == "admin":
                item = detail["items"][0]
                assert item["product_name"] == "Название в момент покупки" and Decimal(item["price"]) == 5000
                assert item["article"] == f"SKU-{marker}" and item["preview_image_url"] == f"/media/{marker}.jpg"
            assert (await call(api, other_path, token=admin))[0] == 200
            assert (await call(api, other_path, token=token))[0] == 404
            assert (await call(api, other_path, "PATCH", {"internal_comment": marker}, token))[0] == 404
            async with factory() as session:
                assert (await session.get(Order, order_ids[1])).internal_comment != marker
            return
        queue_path = '/api/admin/orders/' + ('courier/queue' if role == 'courier' else 'assembly')
        status, queue = await call(api, queue_path, token=token)
        assert status == 200 and [item['id'] for item in queue['items']] == [order_ids[0]]
        assert queue['items'][0]['delivery_time_slot_label'] == '12:00–15:00'
        status, dashboard = await call(api, '/api/admin/dashboard', token=token)
        assert status == 200
        assert dashboard['orders']['store_address'] == 'Test address'
        assert dashboard['orders']['assembly_count'] == (1 if role == 'picker' else None)
        assert dashboard['orders']['courier_count'] == (1 if role == 'courier' else None)
        status, found = await call(api, f'{queue_path}?q={marker.upper()}&limit=1', token=admin)
        assert status == 200 and found['total'] == 2 and found['pages'] == 2
        assert [item['id'] for item in found['items']] == [order_ids[0]]
        status, scoped = await call(api, f'{queue_path}?q={marker}-0', token=token)
        assert status == 200 and scoped['total'] == 1
        for query in (f'q={marker}-1', f'q={marker}-1&order_id={order_ids[0]}', 'q=%25', 'q=%5f'):
            status, empty = await call(api, f'{queue_path}?{query}', token=token)
            assert status == 200 and empty['total'] == 0 and empty['items'] == []
        assert (await call(api, f"{queue_path}?q={'x' * 101}", token=token))[0] == 400
        if role == "courier":
            assert (await call(api, detail, 'PATCH', {assigned: 2**63-1}, admin))[0] == 404
            status, staff = await call(api, detail, 'PATCH', {assigned: point_ids[1]}, admin)
            assert status == 200 and staff[assigned] == point_ids[1]
            status, me = await call(api, '/api/admin/auth/me', token=token)
            assert status == 200 and me[assigned] == point_ids[1]
            status, queue = await call(api, queue_path, token=token)
            assert status == 200 and [item['id'] for item in queue['items']] == [order_ids[1]]
            status, staff = await call(api, detail, 'PATCH', {assigned: None}, admin)
            assert status == 200 and staff[assigned] is None
            status, queue = await call(api, f'{queue_path}?q={marker}', token=token)
            assert status == 200 and queue['total'] == 2
            return
        status, own = await call(api, f'/api/admin/orders/{order_ids[0]}/print?format=json', token=token)
        assert status == 200 and own['order_number'] == f'PRINT-BOUNDARY-{marker}-0'
        assert own['items'][0]['article'] == f'SKU-{marker}'
        assert own['items'][0]['preview_image_url'] == f'/media/{marker}.jpg'
        assert own['items'][0]['name'] == 'Название в момент покупки'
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
            if slot_id:
                await session.execute(delete(DeliveryTimeSlot).where(DeliveryTimeSlot.id == slot_id))
            if staff_id:
                await session.execute(delete(User).where(User.id == staff_id))
            if product_id:
                await session.execute(delete(Product).where(Product.id == product_id))
            if point_ids:
                await session.execute(delete(PickupPoint).where(PickupPoint.id.in_(point_ids)))
            await session.commit()
