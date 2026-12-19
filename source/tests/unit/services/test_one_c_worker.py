from unittest.mock import Mock

import pytest

from scripts.sync_one_c_bridge import ExchangeClient, sync_catalog, sync_orders


def test_worker_retries_order_after_lost_ack_without_changing_payload():
    payload = {"id": 1, "status": "new", "sync_status": "pending"}
    backend = Mock()
    backend.request.side_effect = [{"items": [payload]}, TimeoutError()]
    bridge = Mock()
    bridge.request.return_value = {"external_1c_id": "doc-id", "status": "reserved"}
    with pytest.raises(TimeoutError):
        sync_orders(backend, bridge)
    bridge.request.assert_called_once_with("/orders", payload)
    assert backend.request.call_args.args[0] == "/orders/1/mark-synced"


def test_worker_never_acknowledges_rejected_order():
    payload = {"id": 1, "status": "cancelled", "sync_status": "pending_cancel", "updated_at": "2026-03-01T10:00:01Z"}
    backend = Mock()
    backend.request.side_effect = [{"items": [payload]}, {}, {"items": []}]
    bridge = Mock()
    bridge.request.return_value = {"external_1c_id": "doc-id", "status": "reserved"}
    sync_orders(backend, bridge)
    paths = [call.args[0] for call in backend.request.call_args_list]
    assert "/orders/1/sync-error" in paths
    assert backend.request.call_args_list[1].args[1]["source_updated_at"] == payload["updated_at"]
    assert "/orders/1/mark-synced" not in paths


def test_worker_confirms_the_version_it_actually_sent():
    payload = {"id": 7, "status": "new", "sync_status": "pending", "updated_at": "2026-03-01T10:00:00Z"}
    backend = Mock()
    backend.request.side_effect = [{"items": [payload]}, {}, {"items": []}]
    bridge = Mock()
    bridge.request.return_value = {"external_1c_id": "doc-7", "status": "reserved"}
    sync_orders(backend, bridge)
    acknowledgement = backend.request.call_args_list[1].args
    assert acknowledgement[0] == "/orders/7/mark-synced"
    assert acknowledgement[1]["source_updated_at"] == payload["updated_at"]


def test_worker_validates_every_snapshot_before_importing_anything():
    backend, bridge = Mock(), Mock()
    bridge.request.side_effect = [{"items": []}, {"items": [{"invalid": True}]}]
    with pytest.raises(ValueError):
        sync_catalog(backend, bridge)
    backend.request.assert_not_called()


def test_worker_stops_after_partial_import_error():
    backend, bridge = Mock(), Mock()
    product = {"external_1c_id": "x", "name": "Товар", "unit": "шт", "product_type": "piece",
               "quantity_step": "1", "min_quantity": "1"}
    bridge.request.side_effect = [{"items": [product]}, {"items": []}, {"items": []}]
    backend.request.return_value = {"errors": [{"message": "unknown store"}]}
    with pytest.raises(ValueError):
        sync_catalog(backend, bridge)
    assert backend.request.call_count == 1


def test_worker_refuses_plaintext_remote_tokens():
    with pytest.raises(ValueError):
        ExchangeClient("http://remote.example/api", "token")
    with pytest.raises(ValueError):
        ExchangeClient("https://user:password@example.com", "token")
