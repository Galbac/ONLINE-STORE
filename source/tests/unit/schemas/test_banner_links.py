import pytest
from pydantic import ValidationError

from source.schemas.pydantic.banner import BannerCreateRequest, BannerUpdateRequest


@pytest.mark.parametrize("schema", [BannerCreateRequest, BannerUpdateRequest])
@pytest.mark.parametrize("field", ["link", "image_url", "mobile_image_url"])
@pytest.mark.parametrize("value", ["javascript:alert(1)", "JaVaScRiPt:alert(1)", "java\nscript:alert(1)", "data:text/html,test", "file:///etc/hosts", "//example.com/test", "https://", "https://user:password@example.com/test"])
def test_banner_rejects_unusable_or_unsafe_urls(schema, field, value):
    with pytest.raises(ValidationError):
        schema(title="Test", **{field: value})


@pytest.mark.parametrize("schema", [BannerCreateRequest, BannerUpdateRequest])
@pytest.mark.parametrize("value", ["/catalog?category=1", "https://example.com/promotion", "http://localhost:3000/media/banner.png", None])
def test_banner_preserves_valid_public_or_local_links(schema, value):
    result = schema(title="Test", link=value, image_url=value)
    assert result.link == result.image_url == value


@pytest.mark.parametrize("schema", [BannerCreateRequest, BannerUpdateRequest])
def test_banner_rejects_whitespace_only_title(schema):
    with pytest.raises(ValidationError):
        schema(title=" \t ")


@pytest.mark.parametrize("schema", [BannerCreateRequest, BannerUpdateRequest])
def test_banner_sort_order_fits_database_integer(schema):
    assert schema(title="Test", sort_order=2**31 - 1).sort_order == 2**31 - 1
    with pytest.raises(ValidationError):
        schema(title="Test", sort_order=2**31)


@pytest.mark.parametrize("schema", [BannerCreateRequest, BannerUpdateRequest])
def test_mobile_button_is_trimmed_and_bounded(schema):
    assert schema(title="Test", button_text=" К товарам ").button_text == "К товарам"
    for text in ("  ", "а" * 33):
        with pytest.raises(ValidationError):
            schema(title="Test", button_text=text)
