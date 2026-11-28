import pytest

from main import app


def test_openapi_operation_ids_are_unique_for_each_http_operation():
    operations = [operation["operationId"]
                  for methods in app.openapi()["paths"].values()
                  for method, operation in methods.items()
                  if method in {"get", "post", "put", "patch", "delete", "head", "options"}]
    assert len(operations) == len(set(operations))


@pytest.mark.parametrize("path,mime", [
    ("/api/admin/orders/export", "text/csv"),
    ("/api/admin/products/export", "text/csv"),
    ("/metrics", "text/plain"),
])
def test_openapi_download_response_mime_matches_the_public_contract(path, mime):
    content = app.openapi()["paths"][path]["get"]["responses"]["200"]["content"]
    assert set(content) == {mime}
    assert content[mime]["schema"]["type"] == "string"


@pytest.mark.parametrize("path,method", [
    ("/api/products", "get"),
    ("/api/products/{product_id}", "get"),
    ("/api/auth/login", "post"),
])
def test_openapi_documents_validation_as_400(path, method):
    responses = app.openapi()["paths"][path][method]["responses"]
    assert "400" in responses
    assert "422" not in responses


def test_openapi_has_no_automatic_422_validation_models():
    for path in app.openapi()["paths"].values():
        for operation in path.values():
            if not isinstance(operation, dict):
                continue
            response = operation.get("responses", {}).get("422", {})
            schema = response.get("content", {}).get("application/json", {}).get("schema", {})
            assert schema.get("$ref") != "#/components/schemas/HTTPValidationError"


def test_openapi_preserves_order_delivery_business_error_422():
    responses = app.openapi()["paths"]["/api/orders"]["post"]["responses"]
    assert "400" in responses
    response = responses["422"]
    assert "достав" in response["description"].lower()
    assert response.get("content", {}).get("application/json", {}).get("schema", {}).get("$ref") != "#/components/schemas/HTTPValidationError"
