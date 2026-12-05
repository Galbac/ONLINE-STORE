import pytest
from pydantic import ValidationError

from source.schemas.pydantic.admin_product import AdminProductCreateRequest, AdminProductUpdateRequest


CREATE = dict(name="Яблоки", slug="apples", category_id=1, price=10, unit="шт",
    product_type="piece", quantity_step=1, min_quantity=1, low_stock_threshold=0)


@pytest.mark.parametrize("schema", [AdminProductCreateRequest, AdminProductUpdateRequest])
@pytest.mark.parametrize("field,value", [
    ("name", "  "), ("name", " а "), ("slug", "  "), ("slug", " а "),
    ("unit", " \t "), ("sku", "  "), ("barcode", "  "),
])
def test_product_text_constraints_apply_after_trimming(schema, field, value):
    data = CREATE | {field: value} if schema is AdminProductCreateRequest else {field: value}
    with pytest.raises(ValidationError) as error:
        schema(**data)
    assert field in {item["loc"][0] for item in error.value.errors()}


@pytest.mark.parametrize("schema", [AdminProductCreateRequest, AdminProductUpdateRequest])
def test_product_text_keeps_accepted_values_without_surrounding_whitespace(schema):
    data = {"name": " Яблоки ", "slug": " apples ", "unit": " шт ", "sku": " SKU ", "barcode": " 123 "}
    result = schema(**(CREATE | data if schema is AdminProductCreateRequest else data))
    for field, value in data.items():
        assert getattr(result, field) == value.strip()
