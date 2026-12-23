import asyncio
import json
import os
from uuid import uuid4
from urllib.parse import urlparse

import pytest
import pytest_asyncio
from redis.asyncio import Redis
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from source.config.settings import settings
from source.db.models.admin_audit_log import AdminAuditLog
from source.db.models.refresh_token import RefreshToken
from source.db.models.user import User
from source.errors.auth import InvalidCredentialsError, InvalidCurrentPasswordError, InvalidPasswordResetTokenError, RefreshTokenAlreadyRevokedError
from source.schemas.pydantic.auth import ChangePasswordRequest, RefreshTokenRequest, ResetPasswordRequest, UserLoginRequest
from source.services.auth import AuthService
from source.services.redis import RedisService


@pytest_asyncio.fixture
async def auth_token_database():
    database_url = os.environ.get('GROCERY_AUDIT_DATABASE_URL')
    redis_url = os.environ.get('GROCERY_AUDIT_REDIS_URL')
    if not database_url or not redis_url:
        pytest.skip('Requires explicitly selected local audit PostgreSQL and Redis')
    database = make_url(database_url)
    assert database.host in {'localhost', '127.0.0.1'}
    assert database.database in {'grocery_audit', 'grocery_audit_concurrency_20261128'}
    redis_address = urlparse(redis_url)
    assert redis_address.hostname in {'localhost', '127.0.0.1'} and redis_address.path == '/15'
    engine = create_async_engine(database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis = Redis.from_url(redis_url)
    service = AuthService()
    prefix = 'auth-token-race-'+uuid4().hex
    user_id = None
    token_key = None
    try:
        async with factory() as session:
            user = User(name=prefix, email=prefix+'@example.com', is_email_verified=True, phone='+7996'+str(uuid4().int % 10_000_000).zfill(7), password_hash=service.hash_password('OldStrongPassword123'))
            session.add(user)
            await session.flush()
            user_id = user.id
            refresh_token = service.create_refresh_token(user_id=user_id, role=user.role)
            await service._store_refresh_token(session=session, user_id=user_id, refresh_token=refresh_token)
            await session.commit()
        reset_token = prefix+'-reset'
        token_hash = service.hash_password_reset_token(reset_token)
        token_key = 'password_reset:token:'+token_hash
        await redis.set(token_key, json.dumps({'user_id': user_id, 'email': user.email, 'channel': 'website'}), ex=120)
        await redis.set(f'password_reset:user:{user_id}', token_hash, ex=120)
        yield factory, redis, service, user_id, reset_token, token_key, refresh_token
    finally:
        if user_id is not None:
            async with factory() as session:
                user = await session.get(User, user_id)
                assert user is not None and user.name == prefix and user.email == prefix+'@example.com'
                await session.execute(delete(AdminAuditLog).where(AdminAuditLog.user_id == user_id))
                await session.execute(delete(User).where(User.id == user_id))
                await session.commit()
            await redis.delete(f'password_reset:user:{user_id}', f'auth:refresh:rate:user:{user_id}', f'auth:me:user:{user_id}', f'users:me:{user_id}', f'auth:change_password:rate:user:{user_id}', f'auth:change_password:failed:user:{user_id}', f'auth:change_password:rate:ip:owned-auth-{user_id}')
        if token_key:
            await redis.delete(token_key)
        await redis.aclose()
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["website", "app"])
async def test_password_reset_requires_the_same_verified_email(auth_token_database, channel):
    factory, redis, service, user_id, token, key, _ = auth_token_database
    async with factory() as session:
        user = await session.get(User, user_id)
        for verified, address in [(False, user.email), (True, "old@example.com")]:
            user.is_email_verified = verified
            await session.commit()
            await redis.set(key, json.dumps({"user_id": user_id, "email": address, "channel": channel}), ex=120)
            with pytest.raises(InvalidPasswordResetTokenError):
                await service.reset_password(
                    session=session, redis_service=RedisService(redis),
                    data=ResetPasswordRequest(token=token, new_password="NewPassword123", new_password_confirm="NewPassword123"),
                )
            assert service.verify_password("OldStrongPassword123", user.password_hash)


@pytest.mark.asyncio
async def test_password_reset_token_is_consumed_once_under_concurrent_requests(auth_token_database):
    factory, redis, service, user_id, token, token_key, _ = auth_token_database
    both_read = asyncio.Event()

    class SimultaneousTokenRead(RedisService):
        reads = 0

        async def get(self, key):
            value = await super().get(key)
            if key == token_key:
                self.reads += 1
                if self.reads <= 2:
                    if self.reads == 2:
                        both_read.set()
                    await both_read.wait()
            return value

    redis_service = SimultaneousTokenRead(redis)

    async def reset(password):
        async with factory() as session:
            try:
                await service.reset_password(session=session, redis_service=redis_service, data=ResetPasswordRequest(token=token, new_password=password, new_password_confirm=password))
                await session.commit()
                return ('success', password)
            except InvalidPasswordResetTokenError:
                await session.rollback()
                return ('invalid_token', password)

    results = await asyncio.wait_for(asyncio.gather(reset('FirstNewPassword123'), reset('SecondNewPassword456')), timeout=15)
    assert sorted(result[0] for result in results) == ['invalid_token', 'success']
    winner = next(password for result, password in results if result == 'success')
    async with factory() as session:
        user = await session.get(User, user_id)
        assert service.verify_password(winner, user.password_hash)
        active = (await session.scalars(select(RefreshToken).where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None)))).all()
        assert not active
    assert await redis.get(token_key) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('reuse_detection', [False, True])
async def test_refresh_rotation_cannot_accept_the_same_token_twice(auth_token_database, monkeypatch, reuse_detection):
    factory, redis, _, user_id, _, _, token = auth_token_database
    monkeypatch.setattr(settings.auth, 'refresh_rotation_enabled', True)
    monkeypatch.setattr(settings.auth, 'refresh_reuse_detection_enabled', reuse_detection)

    class DelayedUserRead(AuthService):
        async def _get_user_by_id(self, **kwargs):
            user = await super()._get_user_by_id(**kwargs)
            await asyncio.sleep(0.05)
            return user

    service = DelayedUserRead()

    async def refresh():
        async with factory() as session:
            try:
                response = await service.refresh_tokens(session=session, redis_service=RedisService(redis), data=RefreshTokenRequest(refresh_token=token), ip_address='127.0.0.1', user_agent='owned auth concurrency regression')
                await session.commit()
                return ('success', response.refresh_token)
            except RefreshTokenAlreadyRevokedError:
                # The HTTP view commits reuse detection and its security event.
                await session.commit()
                return ('revoked', None)

    results = await asyncio.wait_for(asyncio.gather(refresh(), refresh()), timeout=15)
    assert sorted(result[0] for result in results) == ['revoked', 'success']
    async with factory() as session:
        tokens = (await session.scalars(select(RefreshToken).where(RefreshToken.user_id == user_id))).all()
        assert len(tokens) == 2
        assert sum(token.revoked_at is None for token in tokens) == (0 if reuse_detection else 1)


@pytest.mark.asyncio
async def test_password_reset_and_refresh_use_consistent_lock_order(auth_token_database, monkeypatch):
    factory, redis, service, user_id, token, _, refresh_token = auth_token_database
    monkeypatch.setattr(settings.auth, 'refresh_rotation_enabled', True)
    user_read = asyncio.Event()

    class DelayedRefresh(AuthService):
        async def _get_user_by_id(self, **kwargs):
            user = await super()._get_user_by_id(**kwargs)
            user_read.set()
            await asyncio.sleep(0.15)
            return user

    async def refresh():
        async with factory() as session:
            result = await DelayedRefresh().refresh_tokens(session=session, redis_service=RedisService(redis), data=RefreshTokenRequest(refresh_token=refresh_token), ip_address='127.0.0.1', user_agent='owned auth lock ordering')
            await session.commit()
            return result.refresh_token

    async def reset():
        await user_read.wait()
        async with factory() as session:
            await service.reset_password(session=session, redis_service=RedisService(redis), data=ResetPasswordRequest(token=token, new_password='FinalResetPassword123', new_password_confirm='FinalResetPassword123'))
            await session.commit()
            return 'reset'

    results = await asyncio.wait_for(asyncio.gather(refresh(), reset(), return_exceptions=True), timeout=15)
    assert all(isinstance(result, str) for result in results), [(type(result).__name__, getattr(getattr(result, 'orig', None), 'sqlstate', None)) for result in results]
    async with factory() as session:
        user = await session.get(User, user_id)
        assert service.verify_password('FinalResetPassword123', user.password_hash)
        active = (await session.scalars(select(RefreshToken).where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None)))).all()
        assert not active


@pytest.mark.asyncio
async def test_login_overlapping_password_reset_cannot_leave_an_old_password_session_active(auth_token_database):
    factory, redis, service, user_id, token, _, _ = auth_token_database
    login_read = asyncio.Event()
    async with factory() as session:
        email = (await session.get(User, user_id)).email

    class DelayedLogin(AuthService):
        async def _get_user_by_login(self, **kwargs):
            user = await super()._get_user_by_login(**kwargs)
            login_read.set()
            await asyncio.sleep(0.15)
            return user

    async def login():
        async with factory() as session:
            try:
                result = await DelayedLogin().login_user(session=session, data=UserLoginRequest(login=email, password='OldStrongPassword123'))
                await session.commit()
                return result
            except InvalidCredentialsError:
                await session.rollback()
                return None

    async def reset():
        await login_read.wait()
        async with factory() as session:
            await service.reset_password(session=session, redis_service=RedisService(redis), data=ResetPasswordRequest(token=token, new_password='FinalResetPassword123', new_password_confirm='FinalResetPassword123'))
            await session.commit()

    await asyncio.wait_for(asyncio.gather(login(), reset()), timeout=15)
    async with factory() as session:
        user = await session.get(User, user_id)
        assert service.verify_password('FinalResetPassword123', user.password_hash)
        active = (await session.scalars(select(RefreshToken).where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None)))).all()
        assert not active


@pytest.mark.asyncio
async def test_password_change_rechecks_credentials_after_an_overlapping_reset(auth_token_database):
    factory, redis, service, user_id, token, _, _ = auth_token_database
    async with factory() as change_session:
        # The authenticated dependency may load this object before another request resets it.
        stale_user = await change_session.get(User, user_id)
        async with factory() as reset_session:
            await service.reset_password(session=reset_session, redis_service=RedisService(redis), data=ResetPasswordRequest(token=token, new_password='FinalResetPassword123', new_password_confirm='FinalResetPassword123'))
            await reset_session.commit()
        with pytest.raises(InvalidCurrentPasswordError):
            await service.change_password(session=change_session, redis_service=RedisService(redis), user=stale_user, data=ChangePasswordRequest(current_password='OldStrongPassword123', new_password='ShouldNotBecomePassword456', new_password_confirm='ShouldNotBecomePassword456'), ip_address=f'owned-auth-{user_id}', access_token=None)
        await change_session.rollback()
    async with factory() as session:
        user = await session.get(User, user_id)
        assert service.verify_password('FinalResetPassword123', user.password_hash)
