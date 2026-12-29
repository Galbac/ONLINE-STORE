import base64
import binascii
import io
import warnings
from datetime import datetime
from pathlib import Path
from PIL import Image, UnidentifiedImageError

from sqlalchemy.ext.asyncio import AsyncSession

from source.common.commiter import Commiter
from source.errors.auth import OrderNotFoundError
from source.db.models.feedback import FeedbackAttachment, FeedbackReply
from source.config.settings import settings
from source.errors.upload import UploadInvalidImageError
from source.utils.upload import convert_image_to_webp, detect_mime_type, validate_file_extension, validate_file_size
from source.repositories.feedback import FeedbackRepository
from source.schemas.pydantic.feedback import (
    FeedbackCreateRequest,
    FeedbackListResponse,
    FeedbackResponse,
)


class FeedbackService:
    def prepare_attachments(self, data: FeedbackCreateRequest) -> list[FeedbackAttachment]:
        attachments = []
        for item in data.attachments:
            validate_file_extension(filename=item.filename, content_type=item.mime_type, allowed_extensions={".jpg", ".jpeg", ".png", ".webp"})
            try:
                content = base64.b64decode(item.content_base64, validate=True)
            except (ValueError, binascii.Error) as error:
                raise UploadInvalidImageError from error
            validate_file_size(content=content, max_size_bytes=5 * 1024 * 1024)
            if detect_mime_type(content) != item.mime_type:
                raise UploadInvalidImageError
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", Image.DecompressionBombWarning)
                    with Image.open(io.BytesIO(content)) as image:
                        image.verify()
            except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
                raise UploadInvalidImageError from error
            content, mime_type, extension = convert_image_to_webp(content, original_content_type=item.mime_type)
            if mime_type != "image/webp" or detect_mime_type(content) != "image/webp":
                raise UploadInvalidImageError
            validate_file_size(content=content, max_size_bytes=5 * 1024 * 1024)
            # .webp is longer than .png or .jpg. Keep the converted name within VARCHAR(255).
            filename = Path(item.filename).stem[:255 - len(extension)] + extension
            attachments.append(FeedbackAttachment(filename=filename, mime_type=mime_type, size=len(content), content=content))
        return attachments

    async def create_feedback(
        self,
        *,
        session: AsyncSession,
        feedback_repository: FeedbackRepository,
        commiter: Commiter,
        data: FeedbackCreateRequest,
        user_id: int | None = None,
    ) -> FeedbackResponse:
        if data.order_id is not None and not await feedback_repository.order_exists(
            session=session, order_id=data.order_id, user_id=user_id,
        ):
            raise OrderNotFoundError
        attachments = self.prepare_attachments(data)
        feedback = await feedback_repository.create(
            session=session,
            **data.model_dump(exclude={"attachments"}),
            attachments=attachments,
            user_id=user_id,
        )
        await commiter.commit()
        return FeedbackResponse.model_validate(feedback)

    async def get_all_feedbacks(
        self,
        *,
        session: AsyncSession,
        feedback_repository: FeedbackRepository,
        status: str | None = None,
        page: int = 1,
        limit: int = 20,
        q: str | None = None,
        subject: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        with_photos: bool = False,
        feedback_id: int | None = None,
    ) -> FeedbackListResponse:
        feedbacks, counts, topics = await feedback_repository.get_all(
            session=session, status=status, page=page, limit=limit, q=q, subject=subject,
            date_from=date_from, date_to=date_to, with_photos=with_photos, feedback_id=feedback_id,
        )
        total = counts.get(status, 0) if status else sum(counts.values())
        return FeedbackListResponse(
            items=[FeedbackResponse.model_validate(f) for f in feedbacks],
            total=total, page=page, limit=limit, pages=(total + limit - 1) // limit,
            status_counts=counts, subjects=sorted(topics), overall_total=sum(topics.values()),
        )

    async def update_status(
        self,
        *,
        session: AsyncSession,
        feedback_repository: FeedbackRepository,
        commiter: Commiter,
        feedback_id: int,
        status: str,
        message: str | None = None,
        owner_id: int | None = None,
    ) -> FeedbackResponse | None:
        feedback = await feedback_repository.get_by_id(
            session=session, feedback_id=feedback_id, owner_id=owner_id, for_update=True,
        )
        if feedback is None:
            return None
        if message is not None:
            feedback.replies.append(FeedbackReply(message=message, from_support=owner_id is None))
            feedback.updated_date = datetime.now(settings.tz)
        updated = await feedback_repository.update_status(
            session=session,
            feedback=feedback,
            status=status,
        )
        await commiter.commit()
        return FeedbackResponse.model_validate(updated)
