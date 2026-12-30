from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from source.schemas.pydantic.constraints import DatabaseId
from source.api.dependencies import get_current_user, require_admin_or_manager
from source.common.commiter import Commiter
from source.config.settings import settings
from source.db.models.user import User
from source.errors.auth import (
    InactiveUserError,
    OrderAccessDeniedError,
    OrderAlreadyPaidError,
    OrderPaymentMethodNotOnlineError,
    OrderPaymentStatusNotAllowedError,
    PaymentAlreadyConfirmedError,
    PaymentAlreadyPaidError,
    PaymentAccessDeniedError,
    PaymentCancellationStatusNotAllowedError,
    PaymentConfirmationNotSupportedError,
    PaymentConfirmationStatusNotAllowedError,
    PaymentConfirmationAmountMismatchError,
    PaymentNotFoundError,
    PaymentProviderConfirmError,
    PaymentProviderCancelError,
    PaymentProviderRefundError,
    PaymentProviderCreateError,
    InvalidPaymentWebhookPayloadError,
    InvalidPaymentWebhookSignatureError,
    PaymentNotPaidError,
    InvalidRefundAmountError,
    RefundAmountExceedsAvailableError,
)
from source.repositories.order import OrderRepository
from source.repositories.order_status_history import OrderStatusHistoryRepository
from source.repositories.payment import PaymentRepository
from source.repositories.notification import NotificationRepository
from source.repositories.push_subscription import PushSubscriptionRepository
from source.repositories.payment_webhook_log import PaymentWebhookLogRepository
from source.repositories.refund import RefundRepository
from source.repositories.settings import SettingsRepository
from source.schemas.pydantic.payment import (
    PaymentConfirmRequest,
    PaymentConfirmResponse,
    PaymentCancelRequest,
    PaymentCancelResponse,
    PaymentCreateRequest,
    PaymentCreateResponse,
    PaymentDetailResponse,
    PaymentRefundRequest,
    PaymentRefundResponse,
    PaymentWebhookResponse,
)
from source.services.notifications import EmailService, NotificationService, TelegramNotificationService
from source.services.web_push import WebPushService
from source.services.one_c import OneCIntegrationService
from source.services.order import OrderService
from source.services.order_cache import OrderCacheService
from source.services.payment_cache import PaymentCacheService
from source.services.payment import PaymentProviderService, PaymentService
from source.services.payment_webhook import PaymentWebhookService
from source.services.profile_cache import ProfileCacheService
from source.services.product_cache import ProductCacheService
from source.services.redis import RedisService


router = APIRouter(tags=["payments"])


@router.post(
    "/payments/create",
    response_model=PaymentCreateResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        403: {"description": "Нет доступа к этому действию"},
        404: {"description": "Заказ не найден"},
        409: {"description": "Заказ нельзя оплатить в текущем статусе"},
        503: {"description": "Платёжный провайдер временно недоступен"},
    },
)
@inject
async def create_payment(
    body: PaymentCreateRequest,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    order_service: FromDishka[OrderService] = None,
    order_repository: FromDishka[OrderRepository] = None,
    payment_repository: FromDishka[PaymentRepository] = None,
    payment_service: FromDishka[PaymentService] = None,
    payment_provider_service: FromDishka[PaymentProviderService] = None,
    order_cache_service: FromDishka[OrderCacheService] = None,
    settings_repository: FromDishka[SettingsRepository] = None,
    order_status_history_repository: FromDishka[OrderStatusHistoryRepository] = None,
    notification_repository: FromDishka[NotificationRepository] = None,
    notification_service: FromDishka[NotificationService] = None,
    email_service: FromDishka[EmailService] = None,
    telegram_service: FromDishka[TelegramNotificationService] = None,
    web_push_service: FromDishka[WebPushService] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
) -> PaymentCreateResponse:
    order = await order_repository.get_by_id(session=session, order_id=body.order_id)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")

    try:
        return await payment_service.create_payment(
            session=session,
            commiter=commiter,
            redis_service=redis_service,
            user=current_user,
            order=order,
            order_repository=order_repository,
            payment_repository=payment_repository,
            order_service=order_service,
            payment_provider_service=payment_provider_service,
            order_cache_service=order_cache_service,
            settings_repository=settings_repository,
            order_status_history_repository=order_status_history_repository,
            notification_repository=notification_repository,
            notification_service=notification_service,
            email_service=email_service,
            telegram_service=telegram_service,
            web_push_service=web_push_service,
            push_subscription_repository=push_subscription_repository,
        )
    except InactiveUserError as error:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Пользователь заблокирован или удалён") from error
    except OrderAccessDeniedError as error:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Заказ принадлежит другому пользователю") from error
    except OrderPaymentMethodNotOnlineError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Заказ не требует онлайн-оплаты") from error
    except OrderAlreadyPaidError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Заказ уже оплачен") from error
    except OrderPaymentStatusNotAllowedError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Заказ нельзя оплатить в текущем статусе") from error
    except PaymentProviderCreateError as error:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Не удалось создать платёж у провайдера") from error


@router.get(
    "/payments/{payment_id:int}", response_model=PaymentDetailResponse, status_code=status.HTTP_200_OK,
    responses={
        403: {"description": "Нет доступа к этому действию"},
        404: {"description": "Платёж не найден"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Платёжный провайдер временно недоступен"},
    },
)
@inject
async def get_payment_detail(
    payment_id: DatabaseId,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    order_repository: FromDishka[OrderRepository] = None,
    order_status_history_repository: FromDishka[OrderStatusHistoryRepository] = None,
    payment_repository: FromDishka[PaymentRepository] = None,
    payment_service: FromDishka[PaymentService] = None,
    payment_provider_service: FromDishka[PaymentProviderService] = None,
    payment_cache_service: FromDishka[PaymentCacheService] = None,
    order_cache_service: FromDishka[OrderCacheService] = None,
    notification_service: FromDishka[NotificationService] = None,
    email_service: FromDishka[EmailService] = None,
    telegram_service: FromDishka[TelegramNotificationService] = None,
    notification_repository: FromDishka[NotificationRepository] = None,
    web_push_service: FromDishka[WebPushService] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
) -> PaymentDetailResponse:
    if payment_id <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Неверный payment_id")
    try:
        return await payment_service.get_payment_detail(
            session=session,
            commiter=commiter,
            redis_service=redis_service,
            user=current_user,
            payment_id=payment_id,
            payment_repository=payment_repository,
            order_repository=order_repository,
            order_status_history_repository=order_status_history_repository,
            payment_provider_service=payment_provider_service,
            payment_cache_service=payment_cache_service,
            order_cache_service=order_cache_service,
            notification_service=notification_service,
            email_service=email_service,
            telegram_service=telegram_service,
            notification_repository=notification_repository,
            web_push_service=web_push_service,
            push_subscription_repository=push_subscription_repository,
        )
    except InactiveUserError as error:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Пользователь заблокирован или удалён") from error
    except PaymentNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Платёж не найден") from error
    except PaymentAccessDeniedError as error:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Платёж принадлежит другому пользователю") from error
    except PaymentProviderCreateError as error:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Не удалось проверить платёж у провайдера") from error


@router.post(
    "/payments/{payment_id}/confirm",
    response_model=PaymentConfirmResponse,
    status_code=status.HTTP_200_OK,
    responses={
        403: {"description": "Нет доступа к этому действию"},
        404: {"description": "Платёж не найден"},
        409: {"description": "Платёж уже подтверждён"},
        503: {"description": "Платёжный провайдер временно недоступен"},
    },
)
@inject
async def confirm_payment(
    payment_id: DatabaseId,
    body: PaymentConfirmRequest,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    order_repository: FromDishka[OrderRepository] = None,
    order_status_history_repository: FromDishka[OrderStatusHistoryRepository] = None,
    payment_repository: FromDishka[PaymentRepository] = None,
    payment_service: FromDishka[PaymentService] = None,
    payment_provider_service: FromDishka[PaymentProviderService] = None,
    payment_cache_service: FromDishka[PaymentCacheService] = None,
    order_cache_service: FromDishka[OrderCacheService] = None,
    notification_service: FromDishka[NotificationService] = None,
    email_service: FromDishka[EmailService] = None,
    telegram_service: FromDishka[TelegramNotificationService] = None,
    notification_repository: FromDishka[NotificationRepository] = None,
    web_push_service: FromDishka[WebPushService] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
) -> PaymentConfirmResponse:
    if payment_id <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Неверный payment_id")
    try:
        return await payment_service.confirm_payment(
            session=session,
            commiter=commiter,
            redis_service=redis_service,
            user=current_user,
            payment_id=payment_id,
            amount=body.amount,
            payment_repository=payment_repository,
            order_repository=order_repository,
            order_status_history_repository=order_status_history_repository,
            payment_provider_service=payment_provider_service,
            payment_cache_service=payment_cache_service,
            order_cache_service=order_cache_service,
            notification_service=notification_service,
            email_service=email_service,
            telegram_service=telegram_service,
            notification_repository=notification_repository,
            web_push_service=web_push_service,
            push_subscription_repository=push_subscription_repository,
        )
    except InactiveUserError as error:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Пользователь заблокирован или удалён") from error
    except PaymentNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Платёж не найден") from error
    except PaymentAccessDeniedError as error:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Платёж принадлежит другому пользователю") from error
    except PaymentConfirmationNotSupportedError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Провайдер не требует подтверждения") from error
    except PaymentAlreadyConfirmedError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Платёж уже подтверждён") from error
    except PaymentConfirmationStatusNotAllowedError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Платёж не в статусе ожидания подтверждения") from error
    except PaymentConfirmationAmountMismatchError as error:
        raise HTTPException(status_code=400, detail="Сумма подтверждения должна совпадать с суммой платежа") from error
    except PaymentProviderConfirmError as error:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Не удалось подтвердить платёж у провайдера") from error


@router.post(
    "/payments/{payment_id}/cancel", response_model=PaymentCancelResponse, status_code=status.HTTP_200_OK,
    responses={
        403: {"description": "Нет доступа к этому действию"},
        404: {"description": "Платёж не найден"},
        409: {"description": "Платёж уже оплачен, нужен возврат"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Платёжный провайдер временно недоступен"},
    },
)
@inject
async def cancel_payment(
    payment_id: DatabaseId,
    body: PaymentCancelRequest,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    order_repository: FromDishka[OrderRepository] = None,
    payment_repository: FromDishka[PaymentRepository] = None,
    payment_service: FromDishka[PaymentService] = None,
    payment_provider_service: FromDishka[PaymentProviderService] = None,
    payment_cache_service: FromDishka[PaymentCacheService] = None,
    order_cache_service: FromDishka[OrderCacheService] = None,
    order_status_history_repository: FromDishka[OrderStatusHistoryRepository] = None,
    notification_repository: FromDishka[NotificationRepository] = None,
    web_push_service: FromDishka[WebPushService] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
) -> PaymentCancelResponse:
    if payment_id <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Неверный payment_id")
    try:
        return await payment_service.cancel_payment(
            order_status_history_repository=order_status_history_repository,
            notification_repository=notification_repository,
            web_push_service=web_push_service,
            push_subscription_repository=push_subscription_repository,
            session=session,
            commiter=commiter,
            redis_service=redis_service,
            user=current_user,
            payment_id=payment_id,
            reason=body.reason,
            payment_repository=payment_repository,
            order_repository=order_repository,
            payment_provider_service=payment_provider_service,
            payment_cache_service=payment_cache_service,
            order_cache_service=order_cache_service,
        )
    except InactiveUserError as error:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Пользователь заблокирован или удалён") from error
    except PaymentNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Платёж не найден") from error
    except PaymentAccessDeniedError as error:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Платёж принадлежит другому пользователю") from error
    except PaymentAlreadyPaidError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Платёж уже оплачен, нужен возврат") from error
    except PaymentCancellationStatusNotAllowedError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Платёж нельзя отменить в текущем статусе") from error
    except PaymentProviderCancelError as error:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Не удалось отменить платёж у провайдера. Попробуйте позже") from error


@router.post(
    "/payments/{payment_id}/refund",
    response_model=PaymentRefundResponse,
    status_code=status.HTTP_200_OK,
    responses={
        403: {"description": "Нет доступа к этому действию"},
        404: {"description": "Платёж не найден"},
        409: {"description": "Статус платежа или сумма не позволяют выполнить возврат"},
        503: {"description": "Платёжный провайдер временно недоступен"},
    },
)
@inject
async def refund_payment(
    payment_id: DatabaseId,
    body: PaymentRefundRequest,
    current_user: User = Depends(get_current_user),
    _: User = Depends(require_admin_or_manager),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    order_repository: FromDishka[OrderRepository] = None,
    payment_repository: FromDishka[PaymentRepository] = None,
    refund_repository: FromDishka[RefundRepository] = None,
    payment_service: FromDishka[PaymentService] = None,
    payment_provider_service: FromDishka[PaymentProviderService] = None,
    payment_cache_service: FromDishka[PaymentCacheService] = None,
    order_cache_service: FromDishka[OrderCacheService] = None,
    notification_service: FromDishka[NotificationService] = None,
    email_service: FromDishka[EmailService] = None,
    telegram_service: FromDishka[TelegramNotificationService] = None,
    notification_repository: FromDishka[NotificationRepository] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
    web_push_service: FromDishka[WebPushService] = None,
) -> PaymentRefundResponse:
    if payment_id <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Неверный payment_id")
    try:
        return await payment_service.refund_payment(
            session=session,
            commiter=commiter,
            redis_service=redis_service,
            user=current_user,
            payment_id=payment_id,
            amount=body.amount,
            expected_available=body.expected_available,
            reason=body.reason,
            payment_repository=payment_repository,
            refund_repository=refund_repository,
            order_repository=order_repository,
            payment_provider_service=payment_provider_service,
            payment_cache_service=payment_cache_service,
            order_cache_service=order_cache_service,
            notification_service=notification_service,
            email_service=email_service,
            telegram_service=telegram_service,
            notification_repository=notification_repository,
            push_subscription_repository=push_subscription_repository,
            web_push_service=web_push_service,
        )
    except PaymentNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Платёж не найден") from error
    except PaymentAccessDeniedError as error:
        raise HTTPException(status_code=403, detail="Нет доступа к платежу") from error
    except PaymentNotPaidError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Платёж не оплачен") from error
    except InvalidRefundAmountError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Неверная сумма возврата") from error
    except RefundAmountExceedsAvailableError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Проверьте сумму возврата. Доступный остаток изменился или сумма его превышает.") from error
    except PaymentProviderRefundError as error:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Не удалось оформить возврат у провайдера") from error


@router.get(
    "/payments/webhook",
    response_model=PaymentWebhookResponse,
    status_code=status.HTTP_200_OK,
    responses={
        200: {"content": {"text/plain": {"schema": {"type": "string"}}}},
        401: {"description": "Неверная подпись webhook"},
        413: {"description": "Webhook слишком большой"},
        503: {"description": "Не удалось проверить платёж у провайдера"},
    },
)
@router.post(
    "/payments/webhook",
    response_model=PaymentWebhookResponse,
    status_code=status.HTTP_200_OK,
    responses={
        200: {"content": {"text/plain": {"schema": {"type": "string"}}}},
        401: {"description": "Неверная подпись webhook"},
        413: {"description": "Webhook слишком большой"},
        503: {"description": "Не удалось проверить платёж у провайдера"},
    },
)
@inject
async def process_payment_webhook(
    request: Request,
    x_payment_signature: str | None = Header(default=None, alias="X-Payment-Signature"),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    redis_service: FromDishka[RedisService] = None,
    payment_provider_service: FromDishka[PaymentProviderService] = None,
    payment_webhook_service: FromDishka[PaymentWebhookService] = None,
    payment_repository: FromDishka[PaymentRepository] = None,
    payment_webhook_log_repository: FromDishka[PaymentWebhookLogRepository] = None,
    order_repository: FromDishka[OrderRepository] = None,
    order_status_history_repository: FromDishka[OrderStatusHistoryRepository] = None,
    payment_cache_service: FromDishka[PaymentCacheService] = None,
    order_cache_service: FromDishka[OrderCacheService] = None,
    profile_cache_service: FromDishka[ProfileCacheService] = None,
    product_cache_service: FromDishka[ProductCacheService] = None,
    notification_service: FromDishka[NotificationService] = None,
    email_service: FromDishka[EmailService] = None,
    telegram_service: FromDishka[TelegramNotificationService] = None,
    one_c_integration_service: FromDishka[OneCIntegrationService] = None,
    settings_repository: FromDishka[SettingsRepository] = None,
    notification_repository: FromDishka[NotificationRepository] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
    web_push_service: FromDishka[WebPushService] = None,
) -> PaymentWebhookResponse:
    if request.method == "GET":
        raw_body = request.scope.get("query_string", b"")
    else:
        raw_body = bytearray()
        async for chunk in request.stream():
            raw_body.extend(chunk)
            if len(raw_body) > settings.payments.webhook_max_body_bytes:
                raise HTTPException(status_code=413, detail="Webhook слишком большой")
        raw_body = bytes(raw_body)
    if len(raw_body) > settings.payments.webhook_max_body_bytes:
        raise HTTPException(status_code=413, detail="Webhook слишком большой")
    try:
        robokassa_params = None
        if not raw_body.lstrip().startswith(b"{"):
            robokassa_params = payment_provider_service.parse_robokassa_params(raw_body)
        elif request.method == "GET":
            raise InvalidPaymentWebhookPayloadError
        result = await payment_webhook_service.process_webhook(
            raw_body=raw_body,
            signature=x_payment_signature,
            session=session,
            commiter=commiter,
            redis_service=redis_service,
            payment_provider_service=payment_provider_service,
            payment_repository=payment_repository,
            payment_webhook_log_repository=payment_webhook_log_repository,
            order_repository=order_repository,
            order_status_history_repository=order_status_history_repository,
            payment_cache_service=payment_cache_service,
            order_cache_service=order_cache_service,
            profile_cache_service=profile_cache_service,
            product_cache_service=product_cache_service,
            notification_service=notification_service,
            email_service=email_service,
            telegram_service=telegram_service,
            one_c_integration_service=one_c_integration_service,
            settings_repository=settings_repository,
            notification_repository=notification_repository,
            push_subscription_repository=push_subscription_repository,
            web_push_service=web_push_service,
        )
        if robokassa_params is not None:
            return PlainTextResponse("OK" + robokassa_params["InvId"])
        if result.message == "OK":
            return PlainTextResponse("OK")
        return result
    except InvalidPaymentWebhookSignatureError as error:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Неверная подпись webhook") from error
    except InvalidPaymentWebhookPayloadError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Неверный формат webhook") from error
    except PaymentProviderCreateError as error:
        await commiter.rollback()
        raise HTTPException(status_code=503, detail="Не удалось проверить платёж у провайдера") from error
