from fastapi import FastAPI

from source.api.api_v1.views.admin_dashboard import router


def test_order_print_documents_both_validated_json_and_html_responses():
    app = FastAPI()
    app.include_router(router, prefix="/api")
    spec = app.openapi()
    content = spec["paths"]["/api/admin/orders/{order_id}/print"]["get"]["responses"]["200"]["content"]

    assert content["application/json"]["schema"]["$ref"] == "#/components/schemas/AdminOrderPrintResponse"
    assert content["text/html"]["schema"]["type"] == "string"
    properties = spec["components"]["schemas"]["AdminOrderPrintResponse"]["properties"]
    assert {"delivery_date", "delivery_time_slot_id", "delivery_time_slot_label", "final_price", "items"} <= properties.keys()
