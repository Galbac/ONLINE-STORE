from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from source.api.api_v1.views.admin_dashboard import add_admin_product_image
from source.errors.upload import (
    UploadFileMissingError, UploadFileTooLargeError, UploadInvalidImageError,
    UploadStorageError, UploadUnsupportedExtensionError, UploadUnsupportedFormatError,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("error,status,detail", [
    (UploadFileMissingError, 400, "Файл не передан"),
    (UploadFileTooLargeError, 400, "Файл слишком большой"),
    (UploadUnsupportedFormatError, 400, "Неподдерживаемый формат файла"),
    (UploadUnsupportedExtensionError, 400, "Неподдерживаемое расширение файла"),
    (UploadInvalidImageError, 400, "Файл повреждён или не является изображением"),
    (UploadStorageError, 500, "Ошибка загрузки файла"),
])
async def test_product_image_errors_use_upload_contract_and_rollback(error, status, detail):
    service = AsyncMock()
    service.add_image.side_effect = error()
    commiter = AsyncMock()
    route = getattr(add_admin_product_image, "__dishka_orig_func__", add_admin_product_image)
    with pytest.raises(HTTPException) as caught:
        await route(
            token_payload={"token_type": "access"}, current_user=SimpleNamespace(id=1),
            product_id=1, file=None, sort_order=0, is_main=False,
            commiter=commiter, admin_product_image_service=service, config=SimpleNamespace(media=object()),
        )
    assert caught.value.status_code == status
    assert caught.value.detail == detail
    commiter.rollback.assert_awaited_once()
    commiter.commit.assert_not_awaited()
