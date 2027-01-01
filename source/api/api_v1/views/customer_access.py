from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError

from source.api.dependencies import get_current_user
from source.common.commiter import Commiter
from source.db.models.choises.enum import UserRole
from source.db.models.user import User
from source.schemas.pydantic.auth import AuthResponse, MessageResponse
from source.schemas.pydantic.customer_access import (
    AccessChallenge, AccessComplete, AccessConfirm, AccessNext, AccessStart,
    DeleteConfirmationStart, DeleteConfirmationChallenge, ProfileEmailStart,
)
from source.services.customer_access import CustomerAccessService
from source.services.notifications import EmailService

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/delete-start")
@inject
async def start_deletion(
    body: DeleteConfirmationStart, request: Request,
    service: FromDishka[CustomerAccessService], email: FromDishka[EmailService],
    user: User = Depends(get_current_user),
) -> DeleteConfirmationChallenge:
    return await service.start_deletion(
        user, body.channel, email, request.client.host if request.client else "unknown",
    )


@router.post("/delete-confirm")
@inject
async def confirm_deletion(
    body: AccessConfirm, service: FromDishka[CustomerAccessService],
    user: User = Depends(get_current_user),
) -> AccessNext:
    return await service.confirm_deletion(user, body)


@router.post("/access-start")
@inject
async def start_access(
    body: AccessStart, request: Request, service: FromDishka[CustomerAccessService],
    email: FromDishka[EmailService],
) -> AccessChallenge:
    return await service.start(body, email, request.client.host if request.client else "unknown")


@router.post("/profile-email-start")
@inject
async def start_profile_email(
    body: ProfileEmailStart, request: Request, service: FromDishka[CustomerAccessService],
    email: FromDishka[EmailService], user: User = Depends(get_current_user),
) -> AccessChallenge:
    return await service.start_profile_email(user, body, email, request.client.host if request.client else "unknown")


@router.post("/verify-email")
@inject
async def verify_email(
    request: Request, service: FromDishka[CustomerAccessService], email: FromDishka[EmailService],
    user: User = Depends(get_current_user),
) -> AccessChallenge:
    if user.role != UserRole.CUSTOMER or not user.email or user.is_email_verified:
        raise HTTPException(409, "Укажите неподтверждённую почту в профиле")
    body = AccessStart(channel="website", purpose="access", method="email", login=user.email)
    return await service.start(body, email, request.client.host if request.client else "unknown", profile_id=user.id)


@router.post("/access-confirm")
@inject
async def confirm_access(
    body: AccessConfirm, service: FromDishka[CustomerAccessService], commiter: FromDishka[Commiter],
) -> AuthResponse | AccessNext:
    result = await service.confirm(body)
    await commiter.commit()
    return result


@router.post("/access-complete")
@inject
async def complete_access(
    body: AccessComplete, request: Request, service: FromDishka[CustomerAccessService],
    commiter: FromDishka[Commiter],
) -> AuthResponse | MessageResponse:
    try:
        result = await service.complete(body, request.client.host if request.client else "unknown")
        await commiter.commit()
        return result
    except IntegrityError as exc:
        await commiter.rollback()
        raise HTTPException(409, "Телефон или почта уже используются. Войдите в существующий профиль.") from exc
