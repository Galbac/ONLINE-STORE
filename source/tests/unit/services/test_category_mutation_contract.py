import pytest
from pydantic import ValidationError

from source.schemas.pydantic.admin_category import AdminCategoryCreateRequest, AdminCategoryUpdateRequest
from source.schemas.pydantic.product import ProductListQueryParams
from source.tests.unit.services.test_admin_category_service import (
    build_category_repository,
    create_category,
    get_category_detail,
    update_category,
)


@pytest.mark.parametrize('schema', [AdminCategoryCreateRequest, AdminCategoryUpdateRequest])
@pytest.mark.parametrize('name', ['   ', '\t\n', '\u2003\u2003'])
def test_category_rejects_blank_name_after_normalization(schema, name):
    with pytest.raises(ValidationError):
        schema(name=name, slug='valid-category')


@pytest.mark.parametrize('value', [None, '', '   '])
def test_nested_seo_update_preserves_explicit_clear(value):
    request = AdminCategoryUpdateRequest(seo={'meta_title': value, 'meta_description': value})
    assert request.model_dump(exclude_unset=True, exclude={'seo'}) == {'meta_title': None, 'meta_description': None}


def test_partial_nested_seo_does_not_clear_missing_description():
    request = AdminCategoryUpdateRequest(seo={'meta_title': None})
    assert request.model_dump(exclude_unset=True, exclude={'seo'}) == {'meta_title': None}


def test_explicit_flat_seo_clear_has_priority_over_nested_value():
    request = AdminCategoryUpdateRequest(meta_title=None, seo={'meta_title': 'Nested fallback'})
    assert request.meta_title is None


@pytest.mark.parametrize('length', [2, 150, 151, 200])
def test_public_product_category_slug_accepts_admin_slug_boundaries(length):
    assert ProductListQueryParams(category_slug='a'*length).category_slug == 'a'*length


def test_public_product_category_slug_rejects_over_admin_boundary():
    with pytest.raises(ValidationError):
        ProductListQueryParams(category_slug='a'*201)


@pytest.mark.asyncio
async def test_category_create_returns_persisted_seo_and_image():
    response = await create_category()
    assert response.seo.meta_title == 'Фрукты купить онлайн'
    assert response.seo.meta_description == 'Свежие фрукты с доставкой'
    assert response.image.id == 1001
    assert response.image_url == response.image.url
    assert response.products_count == 0


@pytest.mark.asyncio
async def test_category_update_returns_same_detail_values_as_reload():
    repository = build_category_repository()
    response = await update_category(category_repository=repository)
    loaded = await get_category_detail(category_repository=repository)
    for field in ['name', 'slug', 'description', 'parent_id', 'children', 'image', 'image_url', 'seo', 'products_count']:
        assert getattr(response, field) == getattr(loaded, field), field
    assert response.products_count == 120
