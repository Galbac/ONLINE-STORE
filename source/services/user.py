from datetime import datetime
import secrets

from fastapi import HTTPException
from jose import JWTError, jwt
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from source.config.settings import settings
from source.db.models.order import Order
from source.db.models.push_subscription import PushSubscription
from source.db.models.refresh_token import RefreshToken
from source.db.models.user import User
from source.db.models.choises.enum import UserRole
from source.errors.auth import (
    ActiveOrdersExistError,
    CurrentUserNotFoundError,
    EmptyUserProfileUpdateError,
    InvalidCurrentPasswordError,
    InactiveUserError,
    LastActiveAdminDeleteError,
    PhoneOtpExpiredError,
    PhoneOtpInvalidError,
    PhoneOtpRateLimitError,
    PhoneVerificationUnavailableError,
    UserDeleteConfirmationRequiredError,
    UserEmailAlreadyExistsError,
    UserPhoneAlreadyExistsError,
)
from source.schemas.pydantic.user import PhoneChallengeResponse
from source.schemas.pydantic.user import UserMeDeleteRequest, UserMeResponse, UserMeUpdateRequest
from source.repositories.order import ACTIVE_ORDER_STATUSES
from source.repositories.user import UserRepository
from source.services.auth import AuthService
from source.services.customer_access import CustomerAccessService
from source.services.auth_cache import AuthCacheService
from source.services.profile_cache import ProfileCacheService
from source.services.redis import RedisService
from source.services.user_cache import UserCacheService
from source.services.sms import SmsService


class UserService:
    async def get_current_user_profile(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        user_cache_service: UserCacheService,
        user_id: int,
    ) -> UserMeResponse:
        cached_user = await user_cache_service.get_user_me_cache(
            redis_service=redis_service,
            user_id=user_id,
        )
        if cached_user is not None:
            return cached_user

        user = await self._get_user_by_id(session=session, user_id=user_id)
        if user is None:
            raise CurrentUserNotFoundError
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        response = self._build_user_me_response(user)
        await user_cache_service.set_user_me_cache(
            redis_service=redis_service,
            user_id=user.id,
            response=response,
            ttl_seconds=settings.user_me.cache_ttl_seconds,
        )
        return response

    async def update_current_user_profile(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        user_cache_service: UserCacheService,
        auth_cache_service: AuthCacheService,
        profile_cache_service: ProfileCacheService,
        user_repository: UserRepository,
        user_id: int,
        data: UserMeUpdateRequest,
    ) -> UserMeResponse:
        update_data = data.model_dump(exclude_unset=True, exclude={"email_confirmation"})
        if not update_data:
            raise EmptyUserProfileUpdateError

        user = await user_repository.get_by_id(session=session, user_id=user_id)
        if user is None:
            raise CurrentUserNotFoundError
        await session.refresh(user, with_for_update=True)
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        if getattr(user, "password_hash", "") is None:
            keeps_phone = user.is_phone_verified and update_data.get("phone", user.phone) == user.phone
            keeps_email = user.is_email_verified and update_data.get("email", user.email) == user.email
            confirms_email = data.email_confirmation and update_data.get("phone", user.phone) == user.phone
            if not (keeps_phone or keeps_email or confirms_email):
                raise HTTPException(409, "Сначала задайте пароль в профиле, чтобы сохранить доступ к аккаунту.")
        phone = update_data.get("phone")
        if phone is not None and phone != user.phone:
            existing_user = await user_repository.get_by_phone(
                session=session,
                phone=phone,
            )
            if existing_user is not None and existing_user.id != user.id:
                raise UserPhoneAlreadyExistsError

        email = data.email
        if "email" in update_data and (email != user.email or data.email_confirmation):
            if email is not None:
                existing_user = await user_repository.get_by_email(session=session, email=email)
                if existing_user is not None and existing_user.id != user.id:
                    raise UserEmailAlreadyExistsError
                if not data.email_confirmation:
                    raise HTTPException(409, "Подтвердите почту кодом из письма")
                await CustomerAccessService.confirm_profile_email(redis_service, user, email, data.email_confirmation)
            user.email = email
            user.is_email_verified = email is not None

        if phone is not None and phone != user.phone:
            user.phone = phone
            user.is_phone_verified = False
            user.phone_verified_at = None

        name = update_data.get("name")
        if name is not None:
            user.name = name
        if "surname" in update_data:
            user.surname = update_data["surname"]
        if "city" in update_data:
            user.city = update_data["city"]

        if "marketing_consent" in update_data:
            marketing_consent = update_data["marketing_consent"]
            if marketing_consent is not None:
                user.marketing_consent = marketing_consent
                user.marketing_consent_at = datetime.now(settings.tz) if marketing_consent else None

        user.updated_date = datetime.now(settings.tz)
        user = await user_repository.update(session=session, user=user)

        await user_cache_service.delete_user_me_cache(
            redis_service=redis_service,
            user_id=user.id,
        )
        await auth_cache_service.delete_current_user_cache(
            redis_service=redis_service,
            user_id=user.id,
        )
        await profile_cache_service.delete_summary(
            redis_service=redis_service,
            user_id=user.id,
        )

        return self._build_user_me_response(user)

    async def delete_current_user_account(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        user_cache_service: UserCacheService,
        auth_cache_service: AuthCacheService,
        profile_cache_service: ProfileCacheService,
        auth_service: AuthService,
        user_repository: UserRepository,
        user_id: int,
        data: UserMeDeleteRequest,
        access_token: str | None,
    ) -> None:
        if not data.confirm:
            raise UserDeleteConfirmationRequiredError

        user = await self._get_user_by_id(session=session, user_id=user_id)
        if user is None:
            raise CurrentUserNotFoundError
        await session.refresh(user, with_for_update=True)
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if data.confirmation_ticket:
            await CustomerAccessService.consume_deletion(redis_service, user, data.confirmation_ticket)
        elif settings.user_delete.require_password and not auth_service.verify_password(data.password or "", user.password_hash):
            raise InvalidCurrentPasswordError
        if await self._has_active_orders(session=session, user_id=user.id):
            raise ActiveOrdersExistError
        if user.role == UserRole.ADMIN:
            if await user_repository.count_active_admins(session=session) <= 1:
                raise LastActiveAdminDeleteError

        now = datetime.now(settings.tz)
        user.is_active = False
        user.is_deleted = True
        user.deleted_at = now
        user.updated_date = now
        if user.role == UserRole.CUSTOMER:
            await user_repository.clear_customer_profile(session=session, user=user)
        elif settings.user_delete.anonymize:
            user.name = f"deleted_user_{user.id}"
            user.phone = f"+deleted_{user.id}"
            user.email = None
            user.telegram_chat_id = None

        session.add(user)
        await self._revoke_active_refresh_tokens(session=session, user_id=user.id)
        await session.execute(delete(PushSubscription).where(PushSubscription.user_id == user.id))
        await session.flush()

        await self._delete_password_reset_tokens(redis_service=redis_service, user_id=user.id)
        await user_cache_service.delete_user_me_cache(redis_service=redis_service, user_id=user.id)
        await auth_cache_service.delete_current_user_cache(redis_service=redis_service, user_id=user.id)
        await profile_cache_service.delete_summary(redis_service=redis_service, user_id=user.id)
        await self._blacklist_access_token_if_enabled(redis_service=redis_service, access_token=access_token)

    @staticmethod
    def _require_phone_test_mode() -> None:
        if (
            not settings.app.phone_otp_test_mode
            or settings.run.production
            or settings.app.environment.lower() not in {"development", "test", "testing", "local"}
        ):
            raise PhoneVerificationUnavailableError

    @classmethod
    def _phone_test_mode_enabled(cls) -> bool:
        try:
            cls._require_phone_test_mode()
            return True
        except PhoneVerificationUnavailableError:
            return False

    @classmethod
    def _require_phone_delivery(cls) -> None:
        if not cls._phone_test_mode_enabled():
            SmsService().require_configured()

    async def send_phone_verification_otp(
        self,
        *,
        redis_service: RedisService,
        user: User,
        ip_address: str,
        method: str = "sms",
    ) -> PhoneChallengeResponse:
        if not user.is_active or user.is_deleted or getattr(user, "is_blocked", False):
            raise InactiveUserError

        self._require_phone_delivery()
        rate_key = f"phone_otp:rate:{user.phone}"
        count = await redis_service.incr(rate_key)
        if count == 1:
            await redis_service.expire(rate_key, 60)
        if count > 3:
            raise PhoneOtpRateLimitError

        if method == "call":
            check_id, number, backup_call_phone = await SmsService().start_call(user.phone)
            await redis_service.set(f"phone_call:{user.id}:{user.phone}", check_id, ttl_seconds=300)
            return PhoneChallengeResponse(
                verification_method="call", message="Позвоните для подтверждения номера",
                call_phone=number, backup_call_phone=backup_call_phone,
            )

        code = "1234" if self._phone_test_mode_enabled() else f"{secrets.randbelow(10000):04d}"
        code_key = f"phone_otp:code:{user.phone}"
        if not self._phone_test_mode_enabled():
            await SmsService().send_code(phone=user.phone, code=code)
        await redis_service.set_many({code_key: code, f"phone_otp:attempts:{user.phone}": "0"}, ttl_seconds=300)
        return PhoneChallengeResponse(verification_method="sms", message=f"Код подтверждения отправлен на номер {user.phone}")

    async def verify_phone_otp(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        user_cache_service: UserCacheService,
        auth_cache_service: AuthCacheService,
        profile_cache_service: ProfileCacheService,
        user: User,
        otp_code: str,
    ) -> UserMeResponse:
        await session.refresh(user, with_for_update=True)
        if not user.is_active or user.is_deleted or getattr(user, "is_blocked", False):
            raise InactiveUserError

        self._require_phone_delivery()
        if otp_code == "call":
            key = f"phone_call:{user.id}:{user.phone}"
            check_id = await redis_service.get(key)
            if not check_id:
                raise PhoneOtpExpiredError
            if not await redis_service.set_if_not_exists(key + ":poll", "1", ttl_seconds=2):
                raise PhoneOtpRateLimitError
            if isinstance(check_id, bytes):
                check_id = check_id.decode("ascii")
            status = await SmsService().call_status(check_id)
            if status == "402":
                raise PhoneOtpExpiredError
            if status != "401":
                raise PhoneOtpInvalidError
            await redis_service.delete(key)
        else:
            code_key = f"phone_otp:code:{user.phone}"
            result = await redis_service.verify_otp(
                code_key=code_key, attempts_key=f"phone_otp:attempts:{user.phone}",
                code=otp_code.strip(), max_attempts=5, invalidate_at_limit=True,
            )
            if result in (0, -2):
                raise PhoneOtpExpiredError
            if result != 1:
                raise PhoneOtpInvalidError

        now = datetime.now(settings.tz)
        user.is_phone_verified = True
        user.phone_verified_at = now
        user.updated_date = now
        session.add(user)
        await session.flush()

        await user_cache_service.delete_user_me_cache(redis_service=redis_service, user_id=user.id)
        await auth_cache_service.delete_current_user_cache(redis_service=redis_service, user_id=user.id)
        await profile_cache_service.delete_summary(redis_service=redis_service, user_id=user.id)

        return self._build_user_me_response(user)

    async def update_marketing_consent(
        self,
        *,
        session: AsyncSession,
        redis_service: RedisService,
        user_cache_service: UserCacheService,
        auth_cache_service: AuthCacheService,
        profile_cache_service: ProfileCacheService,
        user: User,
        marketing_consent: bool,
        ip_address: str,
    ) -> UserMeResponse:
        if not user.is_active or user.is_deleted or getattr(user, "is_blocked", False):
            raise InactiveUserError

        now = datetime.now(settings.tz)
        user.marketing_consent = marketing_consent
        user.marketing_consent_at = now if marketing_consent else None
        user.marketing_consent_ip = ip_address
        user.updated_date = now
        session.add(user)
        await session.flush()

        await user_cache_service.delete_user_me_cache(redis_service=redis_service, user_id=user.id)
        await auth_cache_service.delete_current_user_cache(redis_service=redis_service, user_id=user.id)
        await profile_cache_service.delete_summary(redis_service=redis_service, user_id=user.id)

        return self._build_user_me_response(user)

    async def _get_user_by_id(
        self,
        *,
        session: AsyncSession,
        user_id: int,
    ) -> User | None:
        result = await session.execute(select(User).where(User.id == user_id))
        return result.scalar_one_or_none()

    async def _ensure_phone_is_unique(
        self,
        *,
        session: AsyncSession,
        phone: str,
        current_user_id: int,
    ) -> None:
        result = await session.execute(
            select(User.id).where(
                User.phone == phone,
                User.id != current_user_id,
            ),
        )
        if result.scalar_one_or_none() is not None:
            raise UserPhoneAlreadyExistsError

    async def _ensure_email_is_unique(
        self,
        *,
        session: AsyncSession,
        email: str,
        current_user_id: int,
    ) -> None:
        result = await session.execute(
            select(User.id).where(
                User.email == email,
                User.id != current_user_id,
            ),
        )
        if result.scalar_one_or_none() is not None:
            raise UserEmailAlreadyExistsError

    async def _has_active_orders(
        self,
        *,
        session: AsyncSession,
        user_id: int,
    ) -> bool:
        result = await session.execute(
            select(Order.id)
            .where(
                Order.user_id == user_id,
                Order.status.in_(ACTIVE_ORDER_STATUSES),
            )
            .limit(1),
        )
        return result.scalar_one_or_none() is not None

    async def _revoke_active_refresh_tokens(
        self,
        *,
        session: AsyncSession,
        user_id: int,
    ) -> None:
        await session.execute(
            update(RefreshToken)
            .where(
                RefreshToken.user_id == user_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=datetime.now(settings.tz)),
        )

    async def _delete_password_reset_tokens(
        self,
        *,
        redis_service: RedisService,
        user_id: int,
    ) -> None:
        user_key = f"password_reset:user:{user_id}"
        token_hash = await redis_service.get(user_key)
        if token_hash is not None:
            if isinstance(token_hash, bytes):
                token_hash = token_hash.decode("utf-8")
            await redis_service.delete(f"password_reset:token:{token_hash}")
        await redis_service.delete(user_key)

    async def _blacklist_access_token_if_enabled(
        self,
        *,
        redis_service: RedisService,
        access_token: str | None,
    ) -> None:
        if not settings.change_password.jwt_access_blacklist_enabled or not access_token:
            return
        try:
            payload = jwt.decode(
                token=access_token,
                key=settings.auth.jwt_secret_key,
                algorithms=[settings.auth.jwt_algorithm],
            )
        except JWTError:
            return

        jti = payload.get("jti")
        exp = payload.get("exp")
        if not jti or not isinstance(exp, int):
            return

        ttl_seconds = exp - int(datetime.now(settings.tz).timestamp())
        if ttl_seconds > 0:
            await redis_service.set(
                f"auth:blacklist:access:{jti}",
                "revoked",
                ttl_seconds=ttl_seconds,
            )

    def _build_user_me_response(self, user: User) -> UserMeResponse:
        agreed_to_privacy = getattr(user, "agreed_to_privacy", None)
        marketing_consent = getattr(user, "marketing_consent", None)
        is_phone_verified = bool(getattr(user, "is_phone_verified", False))
        return UserMeResponse(
            id=user.id,
            has_password=getattr(user, "password_hash", "") is not None,
            is_email_verified=bool(getattr(user, "is_email_verified", False)),
            surname=getattr(user, "surname", None),
            patronymic=getattr(user, "patronymic", None),
            birth_date=getattr(user, "birth_date", None),
            city=getattr(user, "city", None),
            name=user.name,
            phone=user.phone,
            email=user.email,
            role=user.role,
            is_active=user.is_active,
            is_verified=is_phone_verified,
            is_phone_verified=is_phone_verified,
            phone_verified_at=getattr(user, "phone_verified_at", None),
            agreed_to_privacy=True if agreed_to_privacy is None else agreed_to_privacy,
            agreed_to_privacy_at=getattr(user, "agreed_to_privacy_at", None),
            marketing_consent=False if marketing_consent is None else marketing_consent,
            marketing_consent_at=getattr(user, "marketing_consent_at", None),
            created_at=user.created_date,
            updated_at=user.updated_date,
        )
