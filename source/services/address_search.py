import asyncio
from datetime import date, datetime, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

import aiohttp
from redis.asyncio import Redis

from source.config.settings import settings
from source.schemas.pydantic.address_search import (
    PROVIDERS, Channel, ChannelUsage, CheckResult, DailyUsage, Provider, ProviderState, ReversePoint,
    SearchCheck, SearchOverview, SearchPreferences, SearchQuery, SearchResult,
)
from source.services.address_quality import compare
from source.services.address_providers import configured, lookup, prepare_request, requested_house, reverse_lookup

MOSCOW = ZoneInfo("Europe/Moscow")
HEDGE_SECONDS = 0.5


def day_key(day: date | None = None) -> str:
    return f"address-search:{day or datetime.now(MOSCOW).date()}"


async def count(redis: Redis, counts: dict[str, int]) -> None:
    key = day_key()
    async with redis.pipeline() as pipe:
        for name, value in counts.items():
            pipe.hincrby(key, name, value)
        pipe.expire(key, 32 * 86400)
        await pipe.execute()


async def refresh_dadata_quota(redis: Redis) -> None:
    config = settings.address_search
    if not config.dadata_token or not config.dadata_secret:
        return
    if not await redis.set("address-search:quota-lock", "1", ex=60, nx=True):
        return
    headers = {"Authorization": f"Token {config.dadata_token}", "X-Secret": config.dadata_secret,
               "Accept": "application/json", "Content-Type": "application/json"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as client:
            async with client.get("https://dadata.ru/api/v2/stat/daily", headers=headers, allow_redirects=False) as response:
                response.raise_for_status()
                body = await response.json()
        now = datetime.now(MOSCOW)
        used = body["services"]["suggestions"]
        remaining = body["remaining"]["suggestions"]
        if date.fromisoformat(body["date"]) != now.date() or any(type(n) is not int or n < 0 for n in (used, remaining)):
            raise ValueError
        data = {"quota:used": used, "quota:remaining": remaining, "quota:time": int(now.timestamp()), "quota:error": 0}
    except (aiohttp.ClientError, TimeoutError, KeyError, TypeError, ValueError):
        now = datetime.now(MOSCOW)
        data = {"quota:error": 1}
    key = day_key(now.date())
    async with redis.pipeline() as pipe:
        pipe.hset(key, mapping=data)
        pipe.expire(key, 32 * 86400)
        await pipe.execute()


async def run_provider(
    client: aiohttp.ClientSession, provider: Provider, query: SearchQuery | ReversePoint, redis: Redis,
) -> CheckResult:
    start = monotonic()
    if not configured(provider):
        return CheckResult(provider=provider, status="unconfigured", elapsed_ms=0)
    items, candidates = [], []
    try:
        if isinstance(query, ReversePoint):
            items = await reverse_lookup(client, provider, query)
        else:
            items = await lookup(client, provider, query, candidates)
        if items:
            status = "hint" if items[0].requires_confirmation else "ok"
        else:
            status = "filtered" if candidates else "empty"
    except TimeoutError:
        status = "timeout"
    except aiohttp.ClientResponseError as error:
        status = "limit" if error.status == 429 else "error"
    except (aiohttp.ClientError, KeyError, TypeError, ValueError, AttributeError, IndexError):
        status = "error"
    elapsed = round((monotonic() - start) * 1000)
    await count(redis, {provider: 1, f"{provider}:ms": elapsed, f"{provider}:measured": 1,
                        f"{provider}:success": int(bool(items)),
                        f"{provider}:rejected": sum(c.decision == "rejected" for c in candidates)})
    return CheckResult(provider=provider, items=items, status=status,
                       candidates=candidates if isinstance(query, SearchCheck) else [], elapsed_ms=elapsed)


async def search(
    query: SearchQuery | ReversePoint, channel: Channel, preferences: SearchPreferences, redis: Redis,
) -> SearchResult:
    start = monotonic()
    if isinstance(query, SearchQuery):
        query = prepare_request(query)
    route = getattr(preferences, channel)
    remaining = [(i, p) for i, p in enumerate(route.chain()) if configured(p)]
    counts = {f"{channel}:searches": 1}
    if isinstance(query, SearchQuery) and query.kind == "address" and requested_house(query.query)[0]:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as client:
            results = await asyncio.gather(*(run_provider(client, p, query, redis) for _, p in remaining))
        result = compare(results)
        for (index, provider), response in zip(remaining, results):
            counts[f"{channel}:attempt:{index}"] = 1
            if provider == result.provider:
                counts[f"{channel}:hit:{index}"] = 1
            if not response.items:
                reason = "house" if response.status in ("empty", "filtered") else response.status
                key = f"{channel}:reason:{reason}"
                counts[key] = counts.get(key, 0) + 1
        counts[f"{channel}:misses"] = int(not result.items)
        counts[f"{channel}:ms"] = round((monotonic() - start) * 1000)
        await count(redis, counts)
        return result
    pending = {}
    result = SearchResult()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as client:
        try:
            while remaining or pending:
                if remaining:
                    index, provider = remaining.pop(0)
                    counts[f"{channel}:attempt:{index}"] = 1
                    pending[asyncio.create_task(run_provider(client, provider, query, redis))] = index
                done, _ = await asyncio.wait(
                    pending, timeout=HEDGE_SECONDS if remaining else None, return_when=asyncio.FIRST_COMPLETED,
                )
                reason = "slow"
                for task in sorted(done, key=pending.get):
                    position = pending.pop(task)
                    response = task.result()
                    if response.items:
                        counts[f"{channel}:hit:{position}"] = 1
                        result = SearchResult(provider=response.provider, items=response.items)
                        break
                    reason = response.status
                if result.items:
                    break
                if remaining:
                    key = f"{channel}:reason:{reason}"
                    counts[key] = counts.get(key, 0) + 1
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
    counts[f"{channel}:misses"] = int(not result.items)
    counts[f"{channel}:ms"] = round((monotonic() - start) * 1000)
    await count(redis, counts)
    return result


async def check(query: SearchCheck, redis: Redis) -> list[CheckResult]:
    providers = [query.provider] if query.provider else PROVIDERS
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as client:
        results = await asyncio.gather(*(run_provider(client, p, query, redis) for p in providers))
    for result in results:
        state = ProviderState(configured=configured(result.provider), status=result.status,
                              checked_at=datetime.now(MOSCOW), elapsed_ms=result.elapsed_ms)
        await redis.set(f"address-check:{result.provider}", state.model_dump_json(), ex=30 * 86400)
    return results


async def overview(preferences: SearchPreferences, days: int, redis: Redis, *, history_days: int = 0) -> SearchOverview:
    today = datetime.now(MOSCOW).date()
    dates = [today - timedelta(days=i) for i in range(max(days, history_days + 1))]
    async with redis.pipeline(transaction=False) as pipe:
        for day in dates:
            pipe.hgetall(day_key(day))
        for provider in PROVIDERS:
            pipe.get(f"address-check:{provider}")
        rows = await pipe.execute()
    counts = {}
    daily = []
    quota_status = "pending"
    for i, day in enumerate(dates):
        values = {(k.decode() if isinstance(k, bytes) else k): int(v) for k, v in rows[i].items()}
        if i < days:
            for name, value in values.items():
                counts[name] = counts.get(name, 0) + value
        if i == 0:
            if not configured("dadata") or not settings.address_search.dadata_secret:
                quota_status = "unconfigured"
            elif values.get("quota:error"):
                quota_status = "error"
            elif "quota:time" in values:
                quota_status = "ok"
        daily.append(DailyUsage(
            day=day, requests={p: values.get(p, 0) for p in PROVIDERS} if values else {},
            dadata_used=values.get("quota:used"), dadata_remaining=values.get("quota:remaining"),
            synced_at=datetime.fromtimestamp(values["quota:time"], MOSCOW) if "quota:time" in values else None,
        ))
    providers = {}
    for provider, raw in zip(PROVIDERS, rows[len(dates):]):
        state = ProviderState.model_validate_json(raw) if raw else ProviderState(configured=False)
        state.configured = configured(provider)
        state.requests = counts.get(provider, 0)
        state.measured = counts.get(f"{provider}:measured", 0)
        state.successful = counts.get(f"{provider}:success", 0)
        state.rejected = counts.get(f"{provider}:rejected", 0)
        state.average_ms = round(counts.get(f"{provider}:ms", 0) / max(state.measured, 1))
        providers[provider] = state
    channels = {}
    for channel in ("website", "admin"):
        total = counts.get(f"{channel}:searches", 0)
        channels[channel] = ChannelUsage(
            searches=total, misses=counts.get(f"{channel}:misses", 0),
            attempts=[counts.get(f"{channel}:attempt:{i}", 0) for i in range(3)],
            hits=[counts.get(f"{channel}:hit:{i}", 0) for i in range(3)],
            average_ms=round(counts.get(f"{channel}:ms", 0) / total) if total else 0,
            reasons={key.split(":")[-1]: value for key, value in counts.items()
                     if key.startswith(f"{channel}:reason:")},
        )
    return SearchOverview(preferences=preferences, providers=providers, channels=channels,
                          daily=daily, quota_status=quota_status)
