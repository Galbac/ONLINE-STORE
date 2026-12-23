import pytest

from source.db.models.choises.enum import UserRole
from source.services.realtime import Audience, PERSONAL, PUBLIC, RealtimeHub, Subscriber


@pytest.mark.parametrize("topic", sorted(PERSONAL))
def test_only_owner_gets_personal_topics(topic):
    assert topic in Audience(1, UserRole.CUSTOMER).topics(topic, 1, None)
    assert not Audience().topics(topic, None, None)
    assert not Audience(2, UserRole.CUSTOMER).topics(topic, 1, None)
    assert topic not in Audience(3, UserRole.ADMIN).topics(topic, 1, None)


@pytest.mark.parametrize("role", [UserRole.PICKER, UserRole.COURIER])
def test_order_queue_scoped_to_store(role):
    staff = Audience(2, role, 4)
    assert staff.topics("orders", 1, 4) == {"staff-orders"}
    assert not staff.topics("orders", 1, 5)
    assert not staff.topics("support", 1, 4)


def test_batched_topics_have_no_identifiers():
    hub = RealtimeHub()
    operator = Subscriber(Audience(3, UserRole.MANAGER))
    guest = Subscriber(Audience())
    hub.clients.update([operator, guest])
    for event in ('["support",1,null]', '["support",2,null]', '["orders",2,3]', '["integration",null,null]'):
        hub.notify(None, None, None, event)
    assert operator.pending == {"staff-support", "staff-orders", "integration"}
    assert not guest.changed.is_set()
    for topic in PUBLIC:
        assert guest.audience.topics(topic, None, None) == {topic}
