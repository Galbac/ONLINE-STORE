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
