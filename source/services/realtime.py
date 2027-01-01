"""One PostgreSQL subscription per API process, independent of the number of sockets."""
import asyncio
import json
from contextlib import suppress
from dataclasses import dataclass, field

import asyncpg
from sqlalchemy.engine import make_url

from source.config.logging import logger
from source.config.settings import settings
from source.db.models.choises.enum import UserRole

PUBLIC = frozenset({"catalog", "banners", "coupons", "delivery", "settings", "reviews"})
PERSONAL = frozenset({"badge", "support", "orders", "cart", "favorites", "notifications", "loyalty", "account", "addresses"})


@dataclass(frozen=True)
class Audience:
    user_id: int | None = None
    role: UserRole | None = None
    store: int | None = None

    def topics(self, topic, owner, branch):
        if topic in PUBLIC:
            return {topic}
        result = set()
        if self.user_id is not None and owner == self.user_id:
            if topic in PERSONAL:
                result.add(topic)
            if topic == "moderation":
                result.add("reviews")
        if self.role in (UserRole.ADMIN, UserRole.MANAGER):
            if topic in ("orders", "support", "account", "moderation"):
                result.add(f"staff-{topic}")
            if topic == "integration":
                result.add(topic)
        if self.role in (UserRole.ADMIN, UserRole.CONTENT_MANAGER) and topic == "uploads":
            result.add("staff-uploads")
        if self.role == UserRole.ADMIN and topic == "staff-settings":
            result.add(topic)
        if self.role in (UserRole.PICKER, UserRole.COURIER) and topic == "orders":
            if self.store is None or branch == self.store:
                result.add("staff-orders")
        return result


@dataclass(eq=False)
class Subscriber:
    audience: Audience
    pending: set[str] = field(default_factory=set)
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    def signal(self, topics):
        if topics:
            self.pending.update(topics)
            self.changed.set()


class RealtimeHub:
    def __init__(self):
        self.clients: set[Subscriber] = set()
        self.connected = asyncio.Event()

    def notify(self, _conn, _pid, _channel, payload):
        topic, owner, branch = json.loads(payload)
        for client in self.clients:
            client.signal(client.audience.topics(topic, owner, branch))

    async def run(self):
        url = make_url(str(settings.db.url)).set(drivername="postgresql")
        while True:
            connection = None
            try:
                connection = await asyncpg.connect(url.render_as_string(hide_password=False), timeout=5)
                lost = asyncio.Event()
                connection.add_termination_listener(lambda _: lost.set())
                await connection.add_listener("grocery_live", self.notify)
                if not await connection.fetchval("SELECT to_regprocedure('grocery_live_event()') IS NOT NULL"):
                    raise RuntimeError("Missing realtime migration")
                self.connected.set()
                await lost.wait()
            except Exception as error:
                logger.warning("Realtime listener unavailable: %s", type(error).__name__)
            finally:
                self.connected.clear()
                for client in self.clients:
                    client.signal({"disconnect"})
                if connection is not None:
                    with suppress(Exception):
                        await connection.close(timeout=3)
            await asyncio.sleep(2)
