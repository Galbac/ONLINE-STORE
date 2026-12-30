import asyncio
import base64
import binascii
import io
import warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from PIL import Image

from sqlalchemy.ext.asyncio import AsyncSession

from source.common.commiter import Commiter
from source.errors.auth import OrderNotFoundError
from source.db.models.feedback import Feedback, FeedbackAttachment, FeedbackReply
from source.config.settings import settings
from source.errors.upload import UploadInvalidImageError
from source.utils.upload import convert_image_to_webp, detect_mime_type, validate_file_extension, validate_file_size
from source.repositories.feedback import FeedbackRepository
from source.schemas.pydantic.feedback import (
    FeedbackCreateRequest,
    FeedbackListResponse,
    FeedbackMessageRequest,
    FeedbackResponse,
)


# JPEG декодируется сразу в меньшем размере. PNG и WebP требуют буфера полного кадра.
_MAX_PHOTO_PIXELS = {"image/jpeg": 50_000_000, "image/png": 13_000_000, "image/webp": 6_000_000}
# При отмене запроса декодер продолжает работу. Следующий снимок должен дождаться его завершения.
_image_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="support-photo")


class FeedbackService:
    async def _photos(self, data: FeedbackCreateRequest | FeedbackMessageRequest) -> list[FeedbackAttachment]:
        if not data.attachments:
            return []
        return await asyncio.get_running_loop().run_in_executor(_image_worker, self.prepare_attachments, data)

    def prepare_attachments(self, data: FeedbackCreateRequest | FeedbackMessageRequest) -> list[FeedbackAttachment]:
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
                    with Image.open(io.BytesIO(content), formats=["JPEG", "PNG", "WEBP"]) as image:
                        if image.width * image.height > _MAX_PHOTO_PIXELS[item.mime_type]:
                            raise UploadInvalidImageError
                        image.verify()
            except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
                raise UploadInvalidImageError from error
            # Method 6 can spend several seconds encoding an alpha channel, delaying the chat acknowledgement.
            content, mime_type, extension = convert_image_to_webp(content, original_content_type=item.mime_type, method=4)
            if mime_type != "image/webp" or detect_mime_type(content) != "image/webp":
                raise UploadInvalidImageError
            validate_file_size(content=content, max_size_bytes=5 * 1024 * 1024)
            # .webp is longer than .png or .jpg. Keep the converted name within VARCHAR(255).
            filename = Path(item.filename).stem[:255 - len(extension)] + extension
            preview = None
            if len(content) > 24 * 1024:
                preview, _, _ = convert_image_to_webp(
                    content, original_content_type=mime_type, quality=74, max_dimension=400, method=4,
                )
            attachments.append(FeedbackAttachment(
                filename=filename, mime_type=mime_type, size=len(content), content=content, preview=preview,
            ))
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
        attachments = await self._photos(data)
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
        reply: FeedbackMessageRequest | None = None,
        owner_id: int | None = None,
        locked_feedback: Feedback | None = None,
    ) -> FeedbackResponse | None:
        feedback = locked_feedback or await feedback_repository.get_by_id(
            session=session, feedback_id=feedback_id, owner_id=owner_id, for_update=True,
        )
        if feedback is None:
            return None
        if reply is not None:
            from_support = owner_id is None
            if reply.client_message_id and any(
                item.client_message_id == reply.client_message_id and item.from_support == from_support
                for item in feedback.replies
            ):
                return FeedbackResponse.model_validate(feedback)
            attachments = await self._photos(reply)
            for attachment in attachments:
                attachment.feedback_id = feedback.id
            feedback.replies.append(FeedbackReply(
                message=reply.message, from_support=from_support, attachments=attachments,
                client_message_id=reply.client_message_id,
            ))
            feedback.updated_date = datetime.now(settings.tz)
        updated = await feedback_repository.update_status(
            session=session,
            feedback=feedback,
            status=status,
        )
        await commiter.commit()
        return FeedbackResponse.model_validate(updated)
