from types import SimpleNamespace
from unittest.mock import patch

import pytest

from source.config.settings import settings
from source.services.mobile_push import public_image, send_fcm


@pytest.mark.parametrize(
    "code,error,expected",
    [
        (200, None, "sent"),
        (429, None, "retry"),
        (503, None, "retry"),
        (401, None, "failed"),
        (400, "INVALID_ARGUMENT", "failed"),
        (404, None, "failed"),
        (404, "UNREGISTERED", "unregistered"),
    ],
)
def test_delivery_outcomes_and_native_message(code, error, expected, monkeypatch):
    job = SimpleNamespace(
        id=1,
        user_id=9,
        token="device",
        title="Акция",
        body="Тест",
        url="/product/apple",
        image="https://shop.test/fruit.png",
        kind="campaign",
        badge=5,
    )
    monkeypatch.setattr(settings.fcm, "project_id", "pobeda-test")
    with (
        patch("source.services.mobile_push.credentials"),
        patch("source.services.mobile_push.AuthorizedSession") as client,
    ):
        post = client.return_value.__enter__.return_value.post
        post.return_value.status_code = code
        post.return_value.json.return_value = {"error": {"details": [{"errorCode": error}]}}
        assert send_fcm(job) == expected
        assert post.call_args.args[0] == "https://fcm.googleapis.com/v1/projects/pobeda-test/messages:send"
        assert not post.call_args.kwargs["allow_redirects"]
        payload = post.call_args.kwargs["json"]["message"]
        assert payload["fid"] == "device" and payload["data"]["user_id"] == "9"
        assert payload["android"]["notification"]["image"] == payload["apns"]["fcm_options"]["image"] == job.image
        assert payload["apns"]["payload"]["aps"]["mutable-content"] == 1
        assert payload["apns"]["payload"]["aps"]["badge"] == 5
        assert payload["android"]["notification"]["notification_count"] == 5
        assert payload["data"]["badge"] == "5"


def test_photo_needs_https_and_has_no_credentials(monkeypatch):
    monkeypatch.setattr(settings.fcm, "media_origin", "https://shop.test")
    assert public_image("/media/image.png") == "https://shop.test/media/image.png"
    for url in ["//outside.test/a.png", "http://test/a.jpg", "https://user:pass@shop.test/a", "file:///tmp/x", None]:
        assert public_image(url) is None
