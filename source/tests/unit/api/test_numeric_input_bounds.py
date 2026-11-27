import pytest
from fastapi.dependencies.utils import get_flat_params
from fastapi.routing import APIRoute

from source.api.api_v1.views import admin_dashboard, categories, products, profile, reviews


@pytest.mark.parametrize("module,path,name", [
    (products, "/products/{product_id}", "product_id"),
    (products, "/products", "page"),
    (products, "/products", "store_id"),
    (products, "/products", "min_price"),
    (products, "/products/new", "days"),
    (products, "/products/popular", "period_days"),
    (categories, "/categories", "offset"),
    (categories, "/categories/{category_id}", "category_id"),
    (profile, "/profile/orders", "offset"),
    (reviews, "/products/{product_id}/reviews", "product_id"),
    (admin_dashboard, "/admin/users/{user_id}", "user_id"),
    (admin_dashboard, "/admin/products/{product_id}", "product_id"),
])
def test_oversized_numeric_parameters_are_rejected_before_database_access(module, path, name):
    route = next(r for r in module.router.routes if isinstance(r, APIRoute) and r.path == path and "GET" in r.methods)
    field = next(f for f in get_flat_params(route.dependant) if f.name == name)
    _, errors = field.validate("9" * 80, {}, loc=("query", name))
    assert errors, (path, name)
    _, errors = field.validate("1", {}, loc=("query", name))
    assert not errors, (path, name)
