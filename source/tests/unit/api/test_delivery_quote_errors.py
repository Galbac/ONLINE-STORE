import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from source.api.api_v1.views.delivery import calculate_delivery
from source.api.api_v1.views.orders import create_order
from source.errors.delivery import DeliveryDisabledError, DeliveryMinOrderAmountError, DeliveryUnavailableError
from source.errors.auth import OrderMaintenanceError, OrderPaymentMethodUnavailableError
from source.schemas.pydantic.delivery import DeliveryCalculateRequest
from source.schemas.pydantic.order import OrderCreateRequest


@pytest.mark.asyncio
@pytest.mark.parametrize('minimum', [Decimal('100'), Decimal('2000'), Decimal('2500.50')])
async def test_quote_error_reports_the_configured_minimum_instead_of_a_fixed_thousand(minimum):
    service = AsyncMock()
    service.calculate.side_effect = DeliveryMinOrderAmountError(min_amount=minimum, current_amount=Decimal('50'))
    route = getattr(calculate_delivery, '__dishka_orig_func__', calculate_delivery)
    response = await route(body=DeliveryCalculateRequest(city='Москва', street='Контрольная', house='7', order_amount='50'), delivery_service=service)
    assert response.status_code == 400
    body = json.loads(response.body)
    assert str(minimum) in body['detail']
    assert body['code'] == 'MIN_ORDER_AMOUNT_NOT_MET'
    assert body['min_amount'] == str(minimum)
    assert body['current_amount'] == '50'


@pytest.mark.asyncio
async def test_disabled_pickup_error_does_not_claim_courier_delivery_was_selected():
    service = AsyncMock()
    service.calculate.side_effect = DeliveryDisabledError
    route = getattr(calculate_delivery, '__dishka_orig_func__', calculate_delivery)
    with pytest.raises(HTTPException) as error:
        await route(body=DeliveryCalculateRequest(delivery_type='pickup', pickup_point_id=1, order_amount='1500'), delivery_service=service)
    assert error.value.status_code == 409
    assert error.value.detail == 'Выбранный способ получения отключён'


@pytest.mark.asyncio
@pytest.mark.parametrize('error_class,expected_status', [
    (DeliveryDisabledError, 409), (DeliveryUnavailableError, 422),
    (OrderMaintenanceError, 503), (OrderPaymentMethodUnavailableError, 409),
])
async def test_order_endpoint_rejects_unavailable_methods_without_returning_success(error_class, expected_status):
    service = AsyncMock()
    service.create_order.side_effect = error_class
    route = getattr(create_order, '__dishka_orig_func__', create_order)
    with pytest.raises(HTTPException) as error:
        await route(request=Request({'type': 'http', 'headers': [], 'client': None}), body=OrderCreateRequest(delivery_type='pickup', pickup_point_id=1, payment_method='on_delivery', customer_name='Проверка доставки', customer_phone='+79990000003'), idempotency_key=None, current_user=SimpleNamespace(id=3), order_service=service)
    assert error.value.status_code == expected_status


@pytest.mark.asyncio
async def test_order_minimum_error_includes_current_configured_amounts():
    service = AsyncMock()
    service.create_order.side_effect = DeliveryMinOrderAmountError(min_amount=Decimal('2000'), current_amount=Decimal('1500'))
    route = getattr(create_order, '__dishka_orig_func__', create_order)
    response = await route(request=Request({'type': 'http', 'headers': [], 'client': None}), body=OrderCreateRequest(delivery_type='pickup', pickup_point_id=1, payment_method='on_delivery', customer_name='Проверка доставки', customer_phone='+79990000003'), idempotency_key=None, current_user=SimpleNamespace(id=3), order_service=service)
    assert response.status_code == 422
    assert json.loads(response.body) == {'code': 'MIN_ORDER_AMOUNT_NOT_MET', 'detail': 'Сумма заказа меньше минимальной для выбранного способа получения', 'min_amount': '2000', 'current_amount': '1500'}


@pytest.mark.asyncio
async def test_order_snapshot_conflict_explains_that_cart_contents_or_total_changed():
    from source.errors.auth import OrderPriceChangedError

    service = AsyncMock()
    service.create_order.side_effect = OrderPriceChangedError
    route = getattr(create_order, '__dishka_orig_func__', create_order)
    with pytest.raises(HTTPException) as error:
        await route(request=Request({'type': 'http', 'headers': [], 'client': None}), body=OrderCreateRequest(delivery_type='pickup', pickup_point_id=1, payment_method='on_delivery', customer_name='Проверка корзины', customer_phone='+79990000003'), idempotency_key=None, current_user=SimpleNamespace(id=3), order_service=service)
    assert error.value.status_code == 409
    assert error.value.detail == 'Состав или сумма корзины изменились. Обновите корзину и подтвердите заказ заново'


@pytest.mark.asyncio
async def test_invalid_order_promo_exposes_a_stable_code_for_checkout_recovery():
    from source.errors.auth import OrderPromoCodeInvalidError

    service = AsyncMock()
    service.create_order.side_effect = OrderPromoCodeInvalidError
    route = getattr(create_order, '__dishka_orig_func__', create_order)
    response = await route(request=Request({'type': 'http', 'headers': [], 'client': None}), body=OrderCreateRequest(delivery_type='pickup', pickup_point_id=1, payment_method='on_delivery', customer_name='Проверка промокода', customer_phone='+79990000003'), idempotency_key=None, current_user=SimpleNamespace(id=3), order_service=service)
    assert response.status_code == 409
    assert json.loads(response.body) == {'code': 'PROMO_CODE_INVALID', 'detail': 'Промокод больше недействителен'}
