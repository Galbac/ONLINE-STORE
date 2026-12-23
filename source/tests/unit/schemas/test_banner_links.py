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


@pytest.mark.parametrize("schema", [BannerCreateRequest, BannerUpdateRequest])
@pytest.mark.parametrize("fields", [
    {"starts_at": "2026-12-24T11:00"},
    {"starts_at": "2026-12-24T12:00+03:00", "ends_at": "2026-12-24T09:00Z"},
    {"web_enabled": False, "hero_enabled": False, "stories_enabled": False, "feed_enabled": False},
    {"feed_enabled": None},
    {"stories_enabled": None},
])
def test_banner_publication_requires_placement_and_aware_ordered_dates(schema, fields):
    with pytest.raises(ValidationError):
        schema(title="Test", **fields)


def test_new_banners_require_an_explicit_opt_in_to_the_feed():
    assert not BannerCreateRequest(title="Акция").feed_enabled
    with pytest.raises(ValidationError):
        BannerCreateRequest(title="Акция", web_enabled=False, hero_enabled=False, stories_enabled=False)


@pytest.mark.parametrize("schema", [BannerCreateRequest, BannerUpdateRequest])
def test_story_video_link(schema):
    for url in ("/media/banner/abc.mp4", "https://cdn.example/video.MP4?version=2", None):
        assert schema(title="Акция", story_video_url=url).story_video_url == url
    for url in ("http://example.org/ad.mp4", "/media/../ad.mp4", "//example.org/ad.mp4",
                "https://user:pass@example.org/ad.mp4", "/media/image.jpg", "data:video/mp4"):
        with pytest.raises(ValidationError):
            schema(title="Акция", story_video_url=url)


@pytest.mark.parametrize("schema", [BannerCreateRequest, BannerUpdateRequest])
def test_story_frames_are_ordered_and_validated(schema):
    photos = [{"image_url": "/media/1.webp", "duration_seconds": 5}, {"video_url": "/media/2.mp4"}]
    data = schema(title="Акция", story_frames=photos, advertiser=" Магазин ", erid="abc123")
    assert data.advertiser == "Магазин"
    assert data.model_dump(exclude_unset=True)["story_frames"] == photos
    for values in (None, [{}], [{"video_url": "/media/a.png"}], [{"image_url": "javascript:alert(1)"}],
                   [{"image_url": "/media/a", "link": "//invalid"}], photos * 11,
                   [{"image_url": "/media/a", "duration_seconds": 0}]):
        with pytest.raises(ValidationError):
            schema(title="Акция", story_frames=values)


def test_story_patch_distinguishes_omitted_and_empty_frames():
    assert "story_frames" not in BannerUpdateRequest(title="Акция").model_dump(exclude_unset=True)
    assert BannerUpdateRequest(story_frames=[]).model_dump(exclude_unset=True) == {"story_frames": []}
