import pytest
from pydantic import ValidationError

from source.schemas.pydantic.push_subscription import PushSubscriptionCreate


@pytest.mark.parametrize('field,limit', [('p256dh', 255), ('auth', 255), ('user_agent', 500), ('endpoint', 2048)])
def test_push_subscription_rejects_values_larger_than_storage(field, limit):
    data = {'endpoint': 'https://push.example.com/audit', 'keys': {'p256dh': 'test-key', 'auth': 'test-auth'}}
    if field in ('p256dh', 'auth'):
        data['keys'][field] = 'x' * (limit + 1)
    else:
        data[field] = 'x' * (limit + 1)
    with pytest.raises(ValidationError):
        PushSubscriptionCreate.model_validate(data)
