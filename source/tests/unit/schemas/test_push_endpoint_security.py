import pytest
from pydantic import ValidationError

from source.config.settings import settings
from source.schemas.pydantic.push_subscription import PushSubscriptionCreate
from source.utils.web_push import validate_push_endpoint


@pytest.mark.parametrize("endpoint", [
    "https://fcm.googleapis.com/wp/token",
    "https://android.googleapis.com/gcm/send/token",
    "https://updates.push.services.mozilla.com/wpush/v2/token",
    "https://web.push.apple.com/Qtoken",
    "https://wns2-am3p.notify.windows.com/w/?token=example",
    "https://FCM.GOOGLEAPIS.COM:443/wp/token",
])
def test_supported_browser_push_hosts_preserve_the_original_endpoint(endpoint):
    assert validate_push_endpoint(endpoint) == endpoint


@pytest.mark.parametrize("endpoint", [
    "http://127.0.0.1:19109/push/audit", "https://127.0.0.1/push", "https://[::1]/push",
    "https://169.254.169.254/latest/meta-data", "https://localhost/push", "https://internal.example/push",
    "file:///etc/passwd", "https://fcm.googleapis.com.attacker.test/push", "https://attackerpush.apple.com/push",
    "https://push.apple.com/push", "https://fcm.googleapis.com@127.0.0.1/push",
    "https://user:secret@fcm.googleapis.com/push", "https://fcm.googleapis.com:8443/push",
    "https://fcm.googleapis.com/push#fragment", "https://fcm.googleapis.com/push\nheader",
    " https://fcm.googleapis.com/push", "https://fcm.googleapis.com:invalid/push", "not-a-url",
])
def test_subscription_rejects_untrusted_destinations(endpoint):
    with pytest.raises(ValidationError, match="разрешённый push-сервис"):
        PushSubscriptionCreate(endpoint=endpoint, keys={"p256dh": "test-key", "auth": "test-auth"})


def test_operator_can_configure_an_additional_exact_provider_without_enabling_arbitrary_hosts(monkeypatch):
    monkeypatch.setattr(settings.web_push, "allowed_endpoint_hosts", "push.enterprise.example")
    assert validate_push_endpoint("https://push.enterprise.example/token")
    with pytest.raises(ValueError):
        validate_push_endpoint("https://push.enterprise.example.attacker.test/token")
    with pytest.raises(ValueError):
        validate_push_endpoint("http://push.enterprise.example/token")
