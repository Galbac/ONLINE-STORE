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


@pytest.mark.parametrize("path,method,scheme", [
    ("/api/cart", "get", "AccessToken"),
    ("/api/admin/settings", "patch", "AccessToken"),
    ("/api/uploads/{file_id}", "delete", "AccessToken"),
    ("/api/admin/integration/1c/status", "get", "AccessToken"),
    ("/api/integration/1c/stocks", "post", "OneCToken"),
])
def test_openapi_documents_required_credentials(path, method, scheme):
    schema = app.openapi()
    operation = schema["paths"][path][method]
    assert operation["security"] == [{scheme: []}]
    assert schema["components"]["securitySchemes"][scheme]["scheme"] == "bearer"
    assert "401" in operation["responses"]
    if path.startswith("/api/admin/"):
        assert "403" in operation["responses"]
    assert all(p["name"].lower() != "authorization" for p in operation.get("parameters", []))


def test_openapi_preserves_guest_access_and_other_parameters():
    paths = app.openapi()["paths"]
    for path, method in [("/api/settings", "get"), ("/api/admin/auth/login", "post"), ("/api/products", "get")]:
        assert not paths[path][method].get("security")
    for path, method in [
        ("/api/delivery/calculate", "post"), ("/api/promo-codes/check", "post"), ("/api/uploads/{file_id}", "get"),
    ]:
        assert paths[path][method]["security"] == [{}, {"AccessToken": []}]
    assert any(p["name"] == "file_id" for p in paths["/api/uploads/{file_id}"]["get"]["parameters"])
    assert any(p["name"] == "X-Payment-Signature" for p in paths["/api/payments/webhook"]["post"]["parameters"])


@pytest.mark.parametrize("protected", [False, True])
def test_openapi_health_access_follows_configuration(monkeypatch, protected):
    from source.config.settings import settings

    monkeypatch.setattr(settings.app, "health_protect_internal_endpoints", protected)
    monkeypatch.setattr(app, "openapi_schema", None)
    schema = app.openapi()
    assert not schema["paths"]["/api/health"]["get"].get("security")
    for check in ("db", "storage", "1c", "redis"):
        operation = schema["paths"][f"/api/health/{check}"]["get"]
        assert "503" in operation["responses"]
        if protected:
            assert operation["security"] == [{"HealthToken": []}, {"HealthBearer": []}]
            assert "401" in operation["responses"]
            assert schema["components"]["securitySchemes"]["HealthToken"]["name"] == "X-Internal-Token"
        else:
            assert not operation.get("security")


def test_openapi_specifies_redis_and_private_attachment_responses():
    paths = app.openapi()["paths"]
    redis = paths["/api/health/redis"]["get"]["responses"]
    assert redis["200"]["content"]["application/json"]["schema"]["$ref"].endswith("/HealthRedisResponse")
    for scope in ("profile", "admin"):
        download = paths[f"/api/{scope}/feedback/{{feedback_id}}/attachments/{{attachment_id}}"]["get"]["responses"]
        assert download["200"]["content"] == {"image/webp": {"schema": {"type": "string", "format": "binary"}}}
        assert "404" in download


@pytest.mark.parametrize("path,method,codes", [
    ("/api/admin/auth/login", "post", [400, 401, 403, 429]),
    ("/api/admin/products/{product_id}", "delete", [401, 403, 404]),
    ("/api/admin/orders/{order_id}/complete-assembly", "post", [401, 403, 404, 409]),
    ("/api/orders", "post", [400, 401, 403, 404, 409, 422, 503]),
    ("/api/payments/webhook", "get", [400, 401, 413, 503]),
    ("/api/payments/webhook", "post", [400, 401, 413, 503]),
    ("/api/payments/{payment_id}/refund", "post", [400, 401, 403, 404, 409, 503]),
    ("/api/notifications/test-email", "post", [401, 409, 502]),
    ("/api/promo-codes/check", "post", [400, 404, 409]),
])
def test_openapi_describes_business_errors_and_validation_payloads(path, method, codes):
    schema = app.openapi()
    responses = schema["paths"][path][method]["responses"]
    for code in codes:
        response = responses[str(code)]
        assert response["description"]
        ref = response["content"]["application/json"]["schema"]["$ref"]
        model = schema["components"]["schemas"][ref.split("/")[-1]]
        assert "detail" in model["required"]
        detail = model["properties"]["detail"]
        if code == 400:
            assert {option["type"] for option in detail["anyOf"]} == {"string", "array"}
        else:
            assert detail["type"] == "string"
    if path == "/api/orders":
        assert "invalidPromo" in responses["409"]["content"]["application/json"]["examples"]
