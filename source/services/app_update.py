import re
from datetime import UTC, datetime
from hashlib import sha256
from typing import get_args

from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from source.db.models.admin_audit_log import AdminAuditLog
from source.db.models.app_update import AppInstallation, AppRelease
from source.db.models.user import User
from source.schemas.pydantic.app_update import (
    Policy, Releases, ReleaseView, Report, Store, UpdateRequest, VersionCount,
)

_STORE_URLS = {
    "app_store": r"https://apps\.apple\.com/(?:[a-z]{2}/)?app/(?:[^/?#\s]+/)?id[1-9][0-9]*/?",
    "google_play": r"https://play\.google\.com/store/apps/details\?id=ru\.pobeda\.pobeda",
    "rustore": r"https://(?:www\.)?rustore\.ru/catalog/app/ru\.pobeda\.pobeda/?",
}


def validate_update(store: Store, request: UpdateRequest) -> None:
    policy = request.policy
    if policy.url and not re.fullmatch(_STORE_URLS[store], policy.url):
        raise ValueError("Укажите прямую ссылку на приложение в выбранном магазине без меток")
    if policy.enabled and policy.mandatory and request.confirmed_build != policy.build:
        raise ValueError("Подтвердите доступность актуальной сборки всем пользователям магазина")


async def save_release(session: AsyncSession, store: Store, request: UpdateRequest, user: User) -> bool:
    validate_update(store, request)
    policy = request.policy.model_dump(mode="json")
    # Revision zero only creates a new channel. Never recreate a stale revision.
    if request.revision == 0:
        statement = insert(AppRelease).values(store=store, revision=1, policy=policy).on_conflict_do_nothing()
    else:
        statement = (
            AppRelease.__table__.update()
            .where(AppRelease.store == store, AppRelease.revision == request.revision)
            .values(revision=request.revision + 1, policy=policy)
        )
    if not await session.scalar(statement.returning(AppRelease.revision)):
        return False
    session.add(AdminAuditLog(
        user_id=user.id, login=user.email or str(user.id), event="app_release_update",
        status="success", details={"store": store, **request.model_dump(mode="json")},
    ))
    return True


async def record_installation(session: AsyncSession, store: Store, report: Report, user_id: int | None):
    device = AppInstallation
    row = insert(device).values(
        store=store, digest=sha256(report.installation.bytes).hexdigest(), user_id=user_id,
        build=report.build, first_build=report.build, version=report.version,
        clicks=int(report.click), seen_at=datetime.now(UTC),
    )
    await session.execute(row.on_conflict_do_update(
        index_elements=[device.store, device.digest],
        set_={
            "user_id": row.excluded.user_id, "build": row.excluded.build,
            "version": row.excluded.version, "seen_at": row.excluded.seen_at,
            "clicks": device.clicks + row.excluded.clicks,
        },
    ))


async def overview(session: AsyncSession) -> Releases:
    releases = {row.store: row for row in await session.scalars(select(AppRelease))}
    # A signed-in customer with multiple devices counts once, on their last seen build.
    device = AppInstallation
    rank = func.row_number().over(
        partition_by=(device.store, device.user_id),
        order_by=(device.seen_at.desc(), device.digest),
    )
    latest = select(device, rank.label("rank")).subquery().c
    counts = await session.execute(select(
        latest.store, latest.version, latest.build, func.count().label("installations"),
        func.count().filter(and_(latest.user_id.is_not(None), latest.rank == 1)).label("users"),
        func.count().filter(latest.first_build < latest.build).label("upgraded"),
        func.sum(latest.clicks).label("clicks"),
    ).group_by(latest.store, latest.version, latest.build).order_by(latest.build.desc()))
    stats = {key: [] for key in get_args(Store)}
    for row in counts.mappings():
        stats[row["store"]].append(VersionCount.model_validate(row))
    items = []
    for store, versions in stats.items():
        release = releases.get(store)
        items.append(ReleaseView(
            store=store, revision=release.revision if release else 0,
            policy=Policy.model_validate(release.policy) if release else Policy(), stats=versions,
        ))
    return Releases(items=items)
