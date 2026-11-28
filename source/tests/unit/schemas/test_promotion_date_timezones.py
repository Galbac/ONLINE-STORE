from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from source.config.settings import settings
from source.schemas.pydantic.discount import AdminDiscountCreateRequest, AdminDiscountUpdateRequest
from source.schemas.pydantic.promo_code import AdminPromoCodeCreateRequest, AdminPromoCodeUpdateRequest


MODELS = [AdminDiscountCreateRequest, AdminDiscountUpdateRequest, AdminPromoCodeCreateRequest, AdminPromoCodeUpdateRequest]


def payload_for(model):
    if model is AdminDiscountCreateRequest:
        return {"name": "Timezone regression", "type": "product", "product_ids": [1], "discount_type": "percent", "discount_value": "10"}
    if model is AdminPromoCodeCreateRequest:
        return {"code": "TIMEZONE", "name": "Timezone regression", "discount_type": "percent", "discount_value": "10"}
    return {}


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("start,end", [
    ("2026-12-01T10:00:00", "2026-12-01T08:00:00Z"),
    ("2026-12-01T06:00:00Z", "2026-12-01T10:00:00"),
    ("2026-12-01T10:00:00", "2026-12-01T11:00:00"),
    ("2026-12-01T10:00:00+05:00", "2026-12-01T08:00:00Z"),
])
def test_promotion_dates_compare_actual_instants_with_moscow_for_unspecified_timezone(model, start, end):
    parsed = model.model_validate({**payload_for(model), "starts_at": start, "ends_at": end})
    expected_start, expected_end = datetime.fromisoformat(start), datetime.fromisoformat(end)
    if expected_start.tzinfo is None:
        expected_start = expected_start.replace(tzinfo=settings.tz)
    if expected_end.tzinfo is None:
        expected_end = expected_end.replace(tzinfo=settings.tz)
    assert parsed.starts_at.tzinfo is not None and parsed.ends_at.tzinfo is not None
    assert parsed.starts_at == expected_start
    assert parsed.ends_at == expected_end
    assert parsed.starts_at < parsed.ends_at
    if start.endswith("+05:00"):
        assert parsed.starts_at.utcoffset() == timedelta(hours=5)


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("end", ["2026-12-01T07:00:00Z", "2026-12-01T06:59:59Z"])
def test_promotion_dates_reject_equal_or_reversed_instants_as_validation_error(model, end):
    with pytest.raises(ValidationError, match="Дата начала"):
        model.model_validate({**payload_for(model), "starts_at": "2026-12-01T10:00:00", "ends_at": end})


@pytest.mark.parametrize("model", MODELS)
def test_optional_promotion_dates_allow_null_and_normalize_single_naive_boundary(model):
    parsed = model.model_validate({**payload_for(model), "starts_at": "2026-12-01T10:00:00", "ends_at": None})
    assert parsed.starts_at.tzinfo == settings.tz
    assert parsed.ends_at is None
