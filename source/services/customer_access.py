import json
from datetime import UTC, datetime
from secrets import randbelow, token_urlsafe

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from source.config.settings import settings
from source.db.models.choises.enum import UserRole
from source.db.models.pickup_point import PickupPoint
from source.db.models.user import User
from source.errors.auth import PhoneNumberRejectedError, PhoneVerificationUnavailableError
from source.errors.notification import NotificationSendError
from source.repositories.settings import SettingsRepository
from source.schemas.pydantic.auth import AuthResponse, MessageResponse
from source.schemas.pydantic.customer_access import (
    AccessChallenge, AccessComplete, AccessConfirm, AccessNext, AccessStart,
)
from source.schemas.pydantic.settings import ChannelAuthSettings, customer_auth_settings
from source.services.admin_dashboard_cache import AdminDashboardCacheService
from source.services.auth import AuthService
from source.services.notifications import EmailService
from source.services.redis import RedisService
from source.services.sms import SmsService

EXPIRED = "Срок подтверждения истёк. Начните заново."
DISABLED = "Этот способ отключён. Выберите другой способ."
UNAVAILABLE = "Вход недоступен. Обратитесь в поддержку."
RESEND_AFTER_SECONDS = 60


class CustomerAccessService:
    def __init__(self, session: AsyncSession, redis: RedisService, auth: AuthService):
        self.session = session
        self.redis = redis
        self.auth = auth

    async def policy(self, channel: str) -> ChannelAuthSettings:
        store = await SettingsRepository().get(session=self.session)
        return getattr(customer_auth_settings(store), channel)

    async def start(self, data: AccessStart, email: EmailService, ip: str, *, profile_id=None) -> AccessChallenge:
        policy = await self.policy(data.channel)
        methods = policy.recovery if data.purpose == "recovery" else policy.login + policy.registration
        if profile_id is None and data.method not in methods:
            raise HTTPException(403, DISABLED)
        target = data.login
        limits = settings.register_otp
        contact = "email" if data.method == "email" else "phone"
        for suffix, limit in (
            ("ip:" + ip, limits.rate_limit_by_ip),
            (contact + ":" + target.lstrip("+"), getattr(limits, "rate_limit_by_" + contact)),
        ):
            key = "register_otp:rate:" + suffix
            count = await self.redis.incr(key)
            if count == 1:
                await self.redis.expire(key, limits.rate_limit_window_seconds)
            if count > limit:
                raise HTTPException(429, "Слишком много запросов. Повторите позже.")
        cooldown = "access:cooldown:" + target
        if not await self.redis.set_if_not_exists(cooldown, "1", ttl_seconds=RESEND_AFTER_SECONDS):
            raise HTTPException(429, "Повторный запрос возможен через минуту.")

        challenge_id = token_urlsafe(32)
        key = "access:challenge:" + challenge_id
        meta = data.model_dump()
        meta["profile_id"] = profile_id
        values = {}
        call_phone = None
        try:
            if data.method == "call":
                meta["check_id"], call_phone = await SmsService().start_call(target)
            else:
                code = str(100000 + randbelow(900000))
                if data.method == "sms":
                    await SmsService().send_code(phone=target, code=code)
                else:
                    await email.send_register_otp_email(email=target, code=code)
                values[key + ":code"] = code
        except (PhoneNumberRejectedError, PhoneVerificationUnavailableError, NotificationSendError) as exc:
            await self.redis.delete(cooldown)
            raise HTTPException(503, "Не удалось отправить запрос. Попробуйте другой способ.") from exc
        values[key] = json.dumps(meta)
        await self.redis.set_many(values, ttl_seconds=limits.otp_ttl_seconds)
        return AccessChallenge(
            challenge_id=challenge_id, call_phone=call_phone, expires_in=limits.otp_ttl_seconds,
            resend_after_seconds=RESEND_AFTER_SECONDS,
        )

    async def _proof(self, data: AccessConfirm) -> dict:
        key = "access:challenge:" + data.challenge_id
        raw = await self.redis.get(key)
        if not raw:
            raise HTTPException(410, EXPIRED)
        meta = json.loads(raw)
        if meta["method"] == "call":
            if not await self.redis.set_if_not_exists(key + ":poll", "1", ttl_seconds=2):
                return {}
            try:
                status = await SmsService().call_status(meta["check_id"])
            except PhoneVerificationUnavailableError as exc:
                raise HTTPException(503, "Сервис звонков временно недоступен") from exc
            if status == "402":
                raise HTTPException(410, EXPIRED)
            if status != "401":
                return {}
        else:
            result = await self.redis.verify_otp(
                code_key=key + ":code", attempts_key=key + ":attempts", code=data.code or "", max_attempts=5,
            )
            if result == -1:
                raise HTTPException(400, "Неверный код")
            if result != 1:
                raise HTTPException(410, EXPIRED)
        if not await self.redis.consume_if_equal(key, raw):
            raise HTTPException(410, EXPIRED)
        return meta

    async def _lookup(self, meta: dict) -> User | None:
        user = await self.auth._get_user_by_login(session=self.session, login=meta["login"], for_update=True)
        if user and (user.role != UserRole.CUSTOMER or not user.is_active or user.is_blocked or user.is_deleted):
            raise HTTPException(403, UNAVAILABLE)
        return user

    @staticmethod
    def _verified(user: User, method: str) -> bool:
        return user.is_email_verified if method == "email" else user.is_phone_verified

    async def _mark_verified(self, user: User, method: str):
        if method == "email":
            user.is_email_verified = True
        else:
            user.is_phone_verified = True
            user.phone_verified_at = datetime.now(UTC)
        await self.session.flush()
        await self.auth.invalidate_current_user_cache(redis_service=self.redis, user_id=user.id)

    async def confirm(self, data: AccessConfirm) -> AuthResponse | AccessNext:
        meta = await self._proof(data)
        if not meta:
            return AccessNext(step="pending")
        user = await self._lookup(meta)
        method = meta["method"]
        policy = await self.policy(meta["channel"])
        if meta["profile_id"] is not None:
            if not user or user.id != meta["profile_id"] or method != "email":
                raise HTTPException(409, "Адрес почты изменился")
            await self._mark_verified(user, method)
            return AccessNext(step="verified")
        if meta["purpose"] == "recovery":
            if method not in policy.recovery or not user or not self._verified(user, method):
                raise HTTPException(403, "Для восстановления нужен подтверждённый контакт.")
            step = "recovery"
        elif not user:
            if method not in policy.registration:
                raise HTTPException(403, "Зарегистрируйтесь другим способом.")
            step = "register"
        else:
            if method not in policy.login:
                raise HTTPException(403, DISABLED)
            if self._verified(user, method):
                return await self.auth.issue_session(session=self.session, user=user)
            if not user.password_hash:
                raise HTTPException(403, "Войдите через подтверждённый контакт и привяжите новый в профиле.")
            step = "bind"

        ticket = token_urlsafe(32)
        if step == "recovery":
            meta["credential"] = self.auth.hash_password_reset_token(user.password_hash or "")
        meta.update(step=step, user_id=user.id if user else None)
        await self.redis.set("access:ticket:" + ticket, json.dumps(meta), ttl_seconds=600)
        return AccessNext(step=step, ticket=ticket)

    async def _new_user(self, data: AccessComplete, meta: dict, policy: ChannelAuthSettings, ip: str) -> User:
        if not data.agreed_to_privacy:
            raise HTTPException(422, "Дайте согласие на обработку персональных данных")
        by_email = meta["method"] == "email"
        phone = data.phone if by_email else meta["login"]
        email = meta["login"] if by_email else (data.email.lower() if data.email else None)
        if not phone:
            raise HTTPException(422, "Укажите телефон")
        city = None
        if data.pickup_point_id:
            point = await self.session.get(PickupPoint, data.pickup_point_id)
            if not point or not point.is_active or point.is_deleted or not point.city:
                raise HTTPException(422, "Выберите доступный магазин")
            city = point.city
        fields = {**data.model_dump(), "email": email, "city": city}
        if any(not fields[field] for field in policy.required_fields):
            raise HTTPException(422, "Заполните обязательные поля регистрации")
        now = datetime.now(UTC)
        return User(
            name=data.name or "Покупатель", surname=data.surname, patronymic=data.patronymic,
            birth_date=data.birth_date, city=city, email=email, phone=phone, role=UserRole.CUSTOMER,
            password_hash=self.auth.hash_password(data.password) if data.password else None,
            is_phone_verified=not by_email, phone_verified_at=None if by_email else now, is_email_verified=by_email,
            agreed_to_privacy=True, agreed_to_privacy_at=now, marketing_consent=data.marketing_consent,
            marketing_consent_at=now if data.marketing_consent else None,
            marketing_consent_ip=ip if data.marketing_consent else None,
        )

    async def complete(self, data: AccessComplete, ip: str) -> AuthResponse | MessageResponse:
        key = "access:ticket:" + data.ticket
        raw = await self.redis.get(key)
        if not raw:
            raise HTTPException(410, EXPIRED)
        meta = json.loads(raw)
        step, method = meta["step"], meta["method"]
        policy = await self.policy(meta["channel"])
        allowed = {"register": policy.registration, "bind": policy.login, "recovery": policy.recovery}
        if method not in allowed[step]:
            raise HTTPException(403, DISABLED)
        user = await self._lookup(meta)
        if (user.id if user else None) != meta["user_id"]:
            raise HTTPException(409, "Аккаунт изменился. Начните заново.")
        if step == "register":
            user = await self._new_user(data, meta, policy, ip)
        if step == "recovery":
            if not self._verified(user, method) or meta["credential"] != self.auth.hash_password_reset_token(user.password_hash or ""):
                raise HTTPException(410, EXPIRED)
            if not data.password or self.auth.verify_password(data.password, user.password_hash):
                raise HTTPException(422, "Новый пароль должен отличаться от текущего")
        if not await self.redis.consume_if_equal(key, raw):
            raise HTTPException(410, EXPIRED)
        if step == "register":
            self.session.add(user)
            await self.session.flush()
            await AdminDashboardCacheService().invalidate_summary(redis_service=self.redis)
        elif step == "bind":
            if not self.auth.verify_password(data.current_password or "", user.password_hash):
                raise HTTPException(403, "Неверный пароль. Начните вход заново.")
            await self._mark_verified(user, method)
        elif step == "recovery":
            user.password_hash = self.auth.hash_password(data.password)
            await self.auth._revoke_active_refresh_tokens(session=self.session, user_id=user.id)
            await self.auth._delete_password_reset_tokens(redis_service=self.redis, user_id=user.id)
            await self.auth.invalidate_current_user_cache(redis_service=self.redis, user_id=user.id)
            await self.session.flush()
            return MessageResponse(message="Пароль изменён. Войдите в аккаунт.")
        return await self.auth.issue_session(session=self.session, user=user)
