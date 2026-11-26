from fastapi.routing import APIRoute

from source.api.api_v1.views.admin_dashboard import router


def test_admin_routes_do_not_exclude_required_response_fields():
    for route in router.routes:
        if not isinstance(route, APIRoute) or not hasattr(route.response_model, "model_fields"):
            continue
        excluded = route.response_model_exclude or set()
        required = {
            name for name, field in route.response_model.model_fields.items()
            if field.is_required()
        }
        assert not required.intersection(excluded), route.path
