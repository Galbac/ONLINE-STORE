import pytest
from fastapi.routing import APIRoute
from pydantic import ValidationError

from source.api.api_v1.views import admin_dashboard
from source.schemas.pydantic.admin_product import ProductImageSortItemRequest
from source.schemas.pydantic.delivery import (
    AdminDeliveryZoneCreateRequest,
    AdminDeliveryZoneUpdateRequest,
    AdminPickupPointCreateRequest,
    AdminPickupPointUpdateRequest,
)


CASES = [
    (AdminDeliveryZoneCreateRequest, dict(name="Zone", city="City", delivery_price="100", min_order_amount="500")),
    (AdminDeliveryZoneUpdateRequest, {}),
    (AdminPickupPointCreateRequest, dict(name="Point", city="City", address="Street 1")),
    (AdminPickupPointUpdateRequest, {}),
    (ProductImageSortItemRequest, dict(image_id=1)),
]


@pytest.mark.parametrize("schema,payload", CASES)
@pytest.mark.parametrize("invalid", [2**31, 10**80])
def test_admin_sort_order_rejects_values_outside_storage(schema, payload, invalid):
    with pytest.raises(ValidationError):
        schema(**payload, sort_order=invalid)


@pytest.mark.parametrize("schema,payload", CASES)
def test_admin_sort_order_keeps_database_maximum(schema, payload):
    assert schema(**payload, sort_order=2**31 - 1).sort_order == 2**31 - 1


@pytest.mark.parametrize("value,invalid", [(-1, True), (0, False), (2**31 - 1, False), (2**31, True)])
def test_product_photo_upload_sort_validated_before_writing_a_file(value, invalid):
    route = next(route for route in admin_dashboard.router.routes if isinstance(route, APIRoute) and route.path == "/admin/products/{product_id}/images" and "POST" in route.methods)
    field = next(field for field in route.dependant.body_params if field.name == "sort_order")
    _, errors = field.validate(str(value), {}, loc=("body", "sort_order"))
    assert bool(errors) is invalid
