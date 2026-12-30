from smtplib import SMTPException

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from pydantic import AwareDatetime
from urllib.parse import quote
from sqlalchemy.ext.asyncio import AsyncSession

from source.schemas.pydantic.constraints import DatabaseId, PaginationLimit, PaginationPage
from source.api.dependencies import get_current_user, require_admin_or_manager
from source.common.commiter import Commiter
from source.db.models.user import User
from source.db.sa_commiter import SACommiter
from source.errors.auth import OrderNotFoundError
from source.errors.notification import NotificationEmailDisabledError, NotificationSendError
from source.errors.upload import UploadFileMissingError, UploadFileTooLargeError, UploadInvalidImageError, UploadUnsupportedExtensionError, UploadUnsupportedFormatError
from source.repositories.feedback import FeedbackRepository
from source.schemas.pydantic.feedback import (
    FeedbackCreateRequest,
    FeedbackFrame, FeedbackPageRequest, StaffFeedbackPageRequest,
    FeedbackListResponse,
    FeedbackMessageRequest,
    FeedbackReplyRequest,
    FeedbackResponse,
    FeedbackStatusUpdateRequest,
)
from source.services.feedback import FeedbackService
from source.services.notifications import EmailService

router = APIRouter(tags=["feedback"])


@router.post("/feedback", response_model=FeedbackResponse, status_code=status.HTTP_201_CREATED)
@inject
async def submit_feedback(
    body: FeedbackCreateRequest,
    session: FromDishka[AsyncSession] = None,
    feedback_repository: FromDishka[FeedbackRepository] = None,
    feedback_service: FromDishka[FeedbackService] = None,
    commiter: FromDishka[Commiter] = None,
) -> FeedbackResponse:
    return await _submit(body, session, feedback_repository, feedback_service, commiter)


@router.post("/profile/feedback", response_model=FeedbackResponse, status_code=status.HTTP_201_CREATED)
@inject
async def submit_profile_feedback(
    body: FeedbackCreateRequest,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    feedback_repository: FromDishka[FeedbackRepository] = None,
    feedback_service: FromDishka[FeedbackService] = None,
    commiter: FromDishka[Commiter] = None,
) -> FeedbackResponse:
    return await _submit(body, session, feedback_repository, feedback_service, commiter, current_user.id)


@router.get("/profile/feedback", response_model=FeedbackListResponse)
@inject
async def get_profile_feedback(
    current_user: User = Depends(get_current_user),
    page: PaginationPage = 1,
    limit: PaginationLimit = 20,
    session: FromDishka[AsyncSession] = None,
    feedback_repository: FromDishka[FeedbackRepository] = None,
) -> FeedbackListResponse:
    return await _get_profile_feedback(current_user, page, limit, session, feedback_repository)


async def _get_profile_feedback(
    current_user: User, page: int, limit: int, session: AsyncSession, feedback_repository: FeedbackRepository,
) -> FeedbackListResponse:
    items, total = await feedback_repository.get_for_user(
        session=session, user_id=current_user.id, page=page, limit=limit,
    )
    return FeedbackListResponse(
        items=[FeedbackResponse.model_validate(item) for item in items],
        page=page, limit=limit, total=total, overall_total=total, pages=(total + limit - 1) // limit,
    )


@router.get("/profile/feedback/{feedback_id}", response_model=FeedbackResponse)
@inject
async def get_feedback_thread(
    feedback_id: DatabaseId,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    feedback_repository: FromDishka[FeedbackRepository] = None,
) -> FeedbackResponse:
    return await _get_feedback_thread(feedback_id, current_user, session, feedback_repository)


async def _get_feedback_thread(
    feedback_id: int, current_user: User, session: AsyncSession, feedback_repository: FeedbackRepository,
) -> FeedbackResponse:
    feedback = await feedback_repository.get_by_id(
        session=session, feedback_id=feedback_id, owner_id=current_user.id,
    )
    if feedback is None:
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    return FeedbackResponse.model_validate(feedback)


@router.post("/profile/feedback/{feedback_id}/reply", response_model=FeedbackResponse)
@inject
async def follow_up_feedback(
    feedback_id: DatabaseId,
    body: FeedbackMessageRequest,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    feedback_repository: FromDishka[FeedbackRepository] = None,
    feedback_service: FromDishka[FeedbackService] = None,
    commiter: FromDishka[Commiter] = None,
) -> FeedbackResponse:
    return await _follow_up_feedback(feedback_id, body, current_user, session, feedback_repository, feedback_service, commiter)


_ATTACHMENT_ERRORS = (
    UploadFileMissingError, UploadFileTooLargeError, UploadInvalidImageError,
    UploadUnsupportedExtensionError, UploadUnsupportedFormatError,
)
_INVALID_ATTACHMENT = "Не удалось прочитать фото. Выберите JPG, PNG или WebP до 5 МБ."


async def _follow_up_feedback(
    feedback_id: int, body: FeedbackMessageRequest, current_user: User, session: AsyncSession,
    feedback_repository: FeedbackRepository, feedback_service: FeedbackService, commiter: Commiter,
) -> FeedbackResponse:
    try:
        updated = await feedback_service.update_status(
            session=session, feedback_repository=feedback_repository, commiter=commiter,
            feedback_id=feedback_id, status="new", reply=body, owner_id=current_user.id,
        )
    except _ATTACHMENT_ERRORS as error:
        raise HTTPException(status_code=400, detail=_INVALID_ATTACHMENT) from error
    if updated is None:
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    return updated


async def _submit(
    body: FeedbackCreateRequest, session: AsyncSession, feedback_repository: FeedbackRepository,
    feedback_service: FeedbackService, commiter: Commiter, user_id: int | None = None,
) -> FeedbackResponse:
    try:
        return await feedback_service.create_feedback(
            session=session,
            feedback_repository=feedback_repository,
            commiter=commiter,
            data=body,
            user_id=user_id,
        )
    except OrderNotFoundError as error:
        raise HTTPException(status_code=400, detail="Заказ с указанным номером не найден") from error
    except _ATTACHMENT_ERRORS as error:
        raise HTTPException(status_code=400, detail=_INVALID_ATTACHMENT) from error


_attachment_responses = {
    200: {"content": {"image/webp": {"schema": {"type": "string", "format": "binary"}}}},
    404: {"description": "Вложение не найдено"},
}


@router.get(
    "/profile/feedback/{feedback_id}/attachments/{attachment_id}",
    response_class=Response, responses=_attachment_responses,
)
@inject
async def get_profile_feedback_attachment(
    feedback_id: DatabaseId,
    attachment_id: DatabaseId,
    current_user: User = Depends(get_current_user),
    session: FromDishka[AsyncSession] = None,
    feedback_repository: FromDishka[FeedbackRepository] = None,
    preview: bool = False,
) -> Response:
    return await _attachment_response(
        feedback_id, attachment_id, session, feedback_repository, owner_id=current_user.id, preview=preview,
    )


@router.get(
    "/admin/feedback/{feedback_id}/attachments/{attachment_id}",
    response_class=Response, responses=_attachment_responses,
)
@inject
async def get_feedback_attachment(
    feedback_id: DatabaseId,
    attachment_id: DatabaseId,
    current_user: User = Depends(require_admin_or_manager),
    session: FromDishka[AsyncSession] = None,
    feedback_repository: FromDishka[FeedbackRepository] = None,
    preview: bool = False,
) -> Response:
    return await _attachment_response(
        feedback_id, attachment_id, session, feedback_repository, owner_id=None, preview=preview,
    )


async def _attachment_response(
    feedback_id: int, attachment_id: int, session: AsyncSession, feedback_repository: FeedbackRepository,
    *, owner_id: int | None, preview: bool,
) -> Response:
    attachment = await feedback_repository.get_attachment(
        session=session, feedback_id=feedback_id, attachment_id=attachment_id, owner_id=owner_id, preview=preview,
    )
    if attachment is None:
        raise HTTPException(status_code=404, detail="Вложение не найдено")
    return Response(content=attachment.content, media_type=attachment.mime_type, headers={
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(attachment.filename)}",
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


@router.get("/admin/feedback/new-count")
@inject
async def get_new_feedback_count(
    current_user: User = Depends(require_admin_or_manager),
    session: FromDishka[AsyncSession] = None,
    feedback_repository: FromDishka[FeedbackRepository] = None,
) -> dict[str, int]:
    return {"count": await feedback_repository.count_new(session=session)}


@router.get("/admin/feedback", response_model=FeedbackListResponse, status_code=status.HTTP_200_OK)
@inject
async def get_admin_feedbacks(
    status_filter: str | None = Query(default=None, alias="status", pattern="^(new|in_progress|resolved)$"),
    current_user: User = Depends(require_admin_or_manager),
    session: FromDishka[AsyncSession] = None,
    feedback_repository: FromDishka[FeedbackRepository] = None,
    feedback_service: FromDishka[FeedbackService] = None,
    page: PaginationPage = 1,
    limit: PaginationLimit = 20,
    q: str | None = Query(default=None, max_length=300, pattern=r"^[^\x00]*$"),
    subject: str | None = Query(default=None, max_length=255, pattern=r"^[^\x00]*$"),
    date_from: AwareDatetime | None = Query(default=None, description="Начало периода включительно"),
    date_to: AwareDatetime | None = Query(default=None, description="Конец периода, не включая эту отметку времени"),
    with_photos: bool = False,
    feedback_id: DatabaseId | None = None,
) -> FeedbackListResponse:
    return await feedback_service.get_all_feedbacks(
        session=session,
        feedback_repository=feedback_repository,
        status=status_filter,
        page=page, limit=limit,
        q=q, subject=subject, date_from=date_from, date_to=date_to, with_photos=with_photos, feedback_id=feedback_id,
    )


@router.patch(
    "/admin/feedback/{feedback_id}/status",
    response_model=FeedbackResponse,
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Обращение не найдено"}},
)
@inject
async def update_feedback_status(
    feedback_id: DatabaseId,
    body: FeedbackStatusUpdateRequest,
    current_user: User = Depends(require_admin_or_manager),
    session: FromDishka[AsyncSession] = None,
    feedback_repository: FromDishka[FeedbackRepository] = None,
    feedback_service: FromDishka[FeedbackService] = None,
    commiter: FromDishka[Commiter] = None,
) -> FeedbackResponse:
    feedback = await feedback_service.update_status(
        session=session,
        feedback_repository=feedback_repository,
        commiter=commiter,
        feedback_id=feedback_id,
        status=body.status,
    )
    if feedback is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Обращение не найдено")
    return feedback


@router.post(
    "/admin/feedback/{feedback_id}/reply",
    response_model=FeedbackResponse,
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Обращение не найдено"},
        503: {"description": "Не удалось отправить ответ по email. Попробуйте позже"},
    },
)
@inject
async def reply_to_feedback(
    feedback_id: DatabaseId,
    body: FeedbackReplyRequest,
    current_user: User = Depends(require_admin_or_manager),
    session: FromDishka[AsyncSession] = None,
    feedback_repository: FromDishka[FeedbackRepository] = None,
    feedback_service: FromDishka[FeedbackService] = None,
    email_service: FromDishka[EmailService] = None,
    commiter: FromDishka[Commiter] = None,
) -> FeedbackResponse:
    return await _reply_to_feedback(feedback_id, body, session, feedback_repository, feedback_service, email_service, commiter)


async def _reply_to_feedback(
    feedback_id: int, body: FeedbackReplyRequest, session: AsyncSession, feedback_repository: FeedbackRepository,
    feedback_service: FeedbackService, email_service: EmailService, commiter: Commiter,
) -> FeedbackResponse:
    feedback = await feedback_repository.get_by_id(session=session, feedback_id=feedback_id, for_update=True)
    if feedback is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Обращение не найдено")

    if not body.send_email and not feedback.can_reply_in_app:
        raise HTTPException(status_code=400, detail="Гостю можно ответить только по почте")
    if body.send_email and not feedback.email:
        raise HTTPException(status_code=400, detail="У обращения не указан email для ответа")
    try:
        if body.send_email and body.client_message_id and any(
            item.client_message_id == body.client_message_id and item.from_support for item in feedback.replies
        ):
            return FeedbackResponse.model_validate(feedback)
        if body.send_email:
            await email_service.send_email(
                email=feedback.email,
                subject=f"Ответ на ваше обращение: {feedback.subject}",
                message=body.message,
            )
    except (NotificationEmailDisabledError, NotificationSendError, SMTPException, OSError) as error:
        raise HTTPException(status_code=503, detail="Не удалось отправить ответ по email. Попробуйте позже") from error

    try:
        updated = await feedback_service.update_status(
            session=session, feedback_repository=feedback_repository, commiter=commiter,
            feedback_id=feedback_id, status="resolved", reply=body, locked_feedback=feedback,
        )
    except _ATTACHMENT_ERRORS as error:
        raise HTTPException(status_code=400, detail=_INVALID_ATTACHMENT) from error
    if updated is None:
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    return updated


async def handle_support(frame: FeedbackFrame, user: User | None, session: AsyncSession):
    repository, service, commiter = FeedbackRepository(), FeedbackService(), SACommiter(session)
    action, ticket, data = frame.support, frame.feedback_id, frame.data
    if action == "create":
        return await _submit(
            FeedbackCreateRequest.model_validate(data), session, repository, service, commiter,
            user.id if user else None,
        )
    if user is None:
        raise HTTPException(401, "Войдите, чтобы открыть переписку")
    if action.startswith("staff_"):
        await require_admin_or_manager(user)
    if action == "staff_list":
        filters = StaffFeedbackPageRequest.model_validate(data)
        return await service.get_all_feedbacks(session=session, feedback_repository=repository, **filters.model_dump())
    if action == "list":
        page = FeedbackPageRequest.model_validate(data)
        return await _get_profile_feedback(user, page.page, page.limit, session, repository)
    if ticket is None:
        raise HTTPException(422, "Укажите номер обращения")
    if action == "thread":
        return await _get_feedback_thread(ticket, user, session, repository)
    if action == "reply":
        return await _follow_up_feedback(
            ticket, FeedbackMessageRequest.model_validate(data), user, session, repository, service, commiter,
        )
    if action == "staff_reply":
        return await _reply_to_feedback(
            ticket, FeedbackReplyRequest.model_validate(data), session, repository, service, EmailService(), commiter,
        )
    if action == "staff_status":
        updated = await service.update_status(
            session=session, feedback_repository=repository, commiter=commiter,
            feedback_id=ticket, status=FeedbackStatusUpdateRequest.model_validate(data).status,
        )
        if updated is not None:
            return updated
    raise HTTPException(404, "Обращение не найдено")
