from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Body, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from secrets import compare_digest

from source.api.dependencies import get_current_user, require_permission
from source.common.commiter import Commiter
from source.db.models.user import User
from source.repositories.push_subscription import PushSubscriptionRepository
from source.schemas.pydantic.push_subscription import (
    PushResultResponse,
    PushSubscriptionCreate,
    PushSubscriptionResponse,
    SendPushNotificationRequest,
    VapidPublicKeyResponse,
)
from source.services.web_push import WebPushService

router = APIRouter(prefix="/notifications/push", tags=["push-notifications"])


@router.get(
    "/vapid-public-key",
    response_model=VapidPublicKeyResponse,
    status_code=status.HTTP_200_OK,
    summary="Получить публичный VAPID ключ сервера",
    responses={503: {"description": "Web Push не настроен"}},
)
@inject
async def get_vapid_public_key(
    web_push_service: FromDishka[WebPushService] = None,
) -> VapidPublicKeyResponse:
    key = web_push_service.get_public_key()
    if not key:
        raise HTTPException(status_code=503, detail="Web Push не настроен")
    return VapidPublicKeyResponse(public_key=key)


@router.post(
    "/subscribe",
    response_model=PushSubscriptionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Сохранить Web Push подписку браузера",
    responses={403: {"description": "Не удалось подтвердить подписку устройства"}},
)
@inject
async def subscribe_push(
    body: PushSubscriptionCreate = Body(...),
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
) -> PushSubscriptionResponse:
    try:
        existing = await push_subscription_repository.get_by_endpoint(
            session=session, endpoint=body.endpoint
        )
        if (
            existing
            and existing.user_id != current_user.id
            and (
                not compare_digest(existing.auth, body.keys.auth)
                or not compare_digest(existing.p256dh, body.keys.p256dh)
            )
        ):
            raise HTTPException(
                status_code=403, detail="Не удалось подтвердить подписку устройства"
            )
        subscription = await push_subscription_repository.save_or_update(
            session=session,
            endpoint=body.endpoint,
            p256dh=body.keys.p256dh,
            auth=body.keys.auth,
            user_id=current_user.id,
            user_agent=body.user_agent,
        )
        await commiter.commit()
        return PushSubscriptionResponse.model_validate(subscription)
    except Exception:
        await commiter.rollback()
        raise


@router.post(
    "/unsubscribe",
    status_code=status.HTTP_200_OK,
    summary="Отписаться от Web Push уведомлений",
    responses={403: {"description": "Подписка принадлежит другому аккаунту"}},
)
@inject
async def unsubscribe_push(
    body: dict = Body(...),
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
) -> dict:
    endpoint = body.get("endpoint")
    if not endpoint:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="endpoint обязателен для отписки",
        )
    if not isinstance(endpoint, str) or not endpoint.strip() or len(endpoint) > 2048:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="endpoint должен быть непустой строкой длиной до 2048 символов",
        )
    try:
        subscription = await push_subscription_repository.get_by_endpoint(
            session=session, endpoint=endpoint
        )
        if subscription is not None and subscription.user_id != current_user.id:
            raise HTTPException(
                status_code=403, detail="Подписка принадлежит другому аккаунту"
            )
        await push_subscription_repository.deactivate(
            session=session, endpoint=endpoint
        )
        await commiter.commit()
        return {"success": True, "message": "Подписка успешно деактивирована"}
    except Exception:
        await commiter.rollback()
        raise


@router.get("/status")
@inject
async def get_push_status(
    endpoint: str,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
) -> dict:
    subscription = await push_subscription_repository.get_by_endpoint(
        session=session, endpoint=endpoint
    )
    return {
        "enabled": WebPushService.is_configured(),
        "is_subscribed": bool(
            subscription
            and subscription.is_active
            and subscription.user_id == current_user.id
        ),
    }


@router.post(
    "/test",
    response_model=PushResultResponse,
    status_code=status.HTTP_200_OK,
    summary="Отправить тестовое Web Push уведомление",
)
@inject
async def send_test_push(
    body: SendPushNotificationRequest = Body(...),
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
    web_push_service: FromDishka[WebPushService] = None,
) -> PushResultResponse:
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Авторизуйтесь для отправки тестового уведомления",
        )

    try:
        subscriptions = await push_subscription_repository.get_active_by_user_id(
            session=session, user_id=current_user.id,
        )
        sent = failed = 0
        for subscription in subscriptions:
            delivered = await web_push_service.send_to_subscription(
                session=session,
                push_subscription_repository=push_subscription_repository,
                subscription=subscription,
                title=body.title,
                body=body.body,
                url=body.url or "/",
                icon=body.icon,
                badge=body.badge,
                tag=body.tag,
            )
            if delivered:
                sent += 1
            else:
                failed += 1
        await commiter.commit()
        if not subscriptions:
            message = "Нет активных подписок для пользователя"
        elif sent == 0:
            message = "Не удалось отправить тестовое уведомление"
        elif failed:
            message = f"Отправлено: {sent}, ошибок: {failed}"
        else:
            message = "Тестовое уведомление отправлено"
        return PushResultResponse(
            success=sent > 0,
            sent_count=sent,
            failed_count=failed,
            message=message,
        )
    except Exception:
        await commiter.rollback()
        raise


@router.post(
    "/broadcast",
    response_model=PushResultResponse,
    status_code=status.HTTP_200_OK,
    summary="Массовая рассылка пушей (только для админов/менеджеров)",
    responses={403: {"description": "Нет доступа к этому действию"}},
)
@inject
async def broadcast_push(
    body: SendPushNotificationRequest = Body(...),
    current_user: User = Depends(require_permission("admin:notifications:update")),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
    push_subscription_repository: FromDishka[PushSubscriptionRepository] = None,
    web_push_service: FromDishka[WebPushService] = None,
) -> PushResultResponse:
    try:
        sent, failed = await web_push_service.broadcast(
            session=session,
            push_subscription_repository=push_subscription_repository,
            title=body.title,
            body=body.body,
            url=body.url or "/",
            icon=body.icon,
            badge=body.badge,
            tag=body.tag,
        )
        await commiter.commit()
        return PushResultResponse(
            success=sent > 0,
            sent_count=sent,
            failed_count=failed,
            message=f"Разослано: {sent}, ошибок: {failed}",
        )
    except Exception:
        await commiter.rollback()
        raise
