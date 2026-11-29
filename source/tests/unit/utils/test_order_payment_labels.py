import pytest

from source.utils.order import get_payment_status_label


@pytest.mark.parametrize("status", ["authorized", "waiting_for_capture"])
def test_reserved_payment_is_not_presented_as_paid_or_provider_code(status):
    assert get_payment_status_label(status) == "Средства зарезервированы"


def test_missing_payment_status_stays_unknown():
    assert get_payment_status_label(None) is None
