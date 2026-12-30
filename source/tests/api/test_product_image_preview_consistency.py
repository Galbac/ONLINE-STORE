import asyncio
import io
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from PIL import Image
import pytest
from sqlalchemy import delete, select

from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_image import ProductImage
from source.db.models.product_stock import ProductStock
from source.db.models.upload import Upload
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


def upload_image(api, admin, product_id, index, content, is_main=True):
    boundary = uuid4().hex
    data = b"".join([
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"sort_order\"\r\n\r\n{index}\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"is_main\"\r\n\r\n{str(is_main).lower()}\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audit-{index}.png\"\r\nContent-Type: image/png\r\n\r\n".encode(),
        content, f"\r\n--{boundary}--\r\n".encode(),
    ])
    request = Request(api + f"/api/admin/products/{product_id}/images", method="POST", data=data,
        headers={"Authorization": "Bearer " + admin, "Content-Type": "multipart/form-data; boundary=" + boundary})
    try: response = urlopen(request, timeout=30)
    except HTTPError as error: response = error
    with response: return response.status, json.load(response)


@pytest.mark.asyncio
async def test_admin_image_lifecycle_updates_customer_preview_and_gallery(address_database, staff_api):
    factory, _ = address_database
    api, admin = staff_api
    product_id = None
    uploads = []
    slug = "audit-image-preview-" + uuid4().hex
    try:
        async with factory() as session:
            store_id = await session.scalar(select(PickupPoint.id).where(PickupPoint.is_active.is_(True), PickupPoint.is_deleted.is_(False)).order_by(PickupPoint.sort_order, PickupPoint.id).limit(1))
            assert store_id is not None
            product = Product(name="Audit image preview", slug=slug, article=slug, price=100, unit="шт", stock_quantity=7)
            session.add(product)
            await session.flush()
            product_id = product.id
            session.add(ProductStock(product_id=product_id, pickup_point_id=store_id, stock_quantity=7))
            await session.commit()

        async def assert_preview(expected):
            status, public = await call(api, f"/api/products/{product_id}?store_id={store_id}", "GET", token=admin)
            assert status == 200
            assert (public["images"][0]["url"] if public["images"] else None) == expected
            status, listing = await call(api, f"/api/products?store_id={store_id}&article={slug}", "GET", token=admin)
            assert status == 200 and len(listing["items"]) == 1, listing
            assert listing["items"][0]["preview_image_url"] == expected
            for has_image in (True, False):
                status, products = await call(
                    api, f"/api/admin/products?q={slug}&has_image={str(has_image).lower()}", token=admin,
                )
                assert status == 200, products
                matches = [(product_id, expected)] if has_image == bool(expected) else []
                assert products["total"] == len(matches)
                assert [(item["id"], item["preview_image_url"]) for item in products["items"]] == matches
            async with factory() as session:
                assert (await session.get(Product, product_id)).preview_image_url == expected

        async def lifecycle():
            await assert_preview(None)
            images = []
            for index in range(2):
                image = io.BytesIO()
                Image.new("RGB", (16, 16), (index * 200, 30, 60)).save(image, "PNG")
                status, data = await asyncio.to_thread(upload_image, api, admin, product_id, index, image.getvalue())
                assert status == 201, data
                images.append(data)
                uploads.append(data["file_id"])
                await assert_preview(data["url"])
            status, response = await call(api, f"/api/admin/products/{product_id}/images/sort", "PATCH", {"images": [
                {"image_id": images[0]["id"], "sort_order": 2, "is_main": True},
                {"image_id": images[1]["id"], "sort_order": 1, "is_main": False},
            ]}, admin)
            assert status == 200, response
            await assert_preview(images[0]["url"])
            for index, image in enumerate(images):
                status, response = await call(api, f"/api/admin/products/{product_id}/images/{image['id']}", "DELETE", token=admin)
                assert status == 200, response
                await assert_preview(images[1]["url"] if index == 0 else None)
        await lifecycle()
    finally:
        if product_id is not None:
            async with factory() as session:
                await session.execute(delete(ProductImage).where(ProductImage.product_id == product_id))
                await session.execute(delete(ProductStock).where(ProductStock.product_id == product_id))
                await session.execute(delete(Product).where(Product.id == product_id))
                await session.commit()
        for upload_id in uploads:
            status, response = await call(api, f"/api/admin/uploads/{upload_id}", "DELETE", token=admin)
            assert status in {200, 404}, response


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", range(3))
@pytest.mark.parametrize("is_main", [True, False])
async def test_parallel_main_photo_uploads_keep_one_main_and_matching_preview(address_database, staff_api, attempt, is_main):
    factory, _ = address_database
    api, admin = staff_api
    product_id = None
    uploads = []
    try:
        async with factory() as session:
            product = Product(name="Audit concurrent main photo", slug="audit-parallel-photo-" + uuid4().hex, price=100, unit="шт", stock_quantity=0)
            session.add(product)
            await session.commit()
            product_id = product.id
        content = io.BytesIO()
        Image.new("RGB", (16, 16), (20, 40, 60)).save(content, "PNG")
        results = await asyncio.gather(*[asyncio.to_thread(upload_image, api, admin, product_id, index, content.getvalue(), is_main) for index in range(4)])
        uploads = [body["file_id"] for status, body in results if status == 201]
        assert all(status == 201 for status, body in results), results
        async with factory() as session:
            images = (await session.scalars(select(ProductImage).where(ProductImage.product_id == product_id, ProductImage.is_deleted.is_(False)))).all()
            main = [image for image in images if image.is_main]
            assert len(images) == 4 and len(main) == 1, [(image.id, image.is_main) for image in images]
            assert (await session.get(Product, product_id)).preview_image_url == main[0].url
    finally:
        if product_id is not None:
            async with factory() as session:
                await session.execute(delete(ProductImage).where(ProductImage.product_id == product_id))
                await session.execute(delete(Product).where(Product.id == product_id))
                await session.commit()
        for upload_id in uploads:
            status, response = await call(api, f"/api/admin/uploads/{upload_id}", "DELETE", token=admin)
            assert status in {200, 404}, response


@pytest.mark.asyncio
async def test_media_picker_filters_before_pagination_and_only_shows_public_files(address_database, staff_api):
    factory, _ = address_database
    api, admin = staff_api
    name = "picker-" + uuid4().hex
    samples = [
        ("photo.webp", "image/webp", True, False, "product"),
        ("clip.mp4", "video/mp4", True, False, "banner"),
        ("backup.mp4", "video/mp4", True, False, "other"),
        ("hidden.webp", "image/webp", False, False, "banner"),
        ("deleted.webp", "image/webp", True, True, "banner"),
        ("private.mp4", "video/mp4", False, False, "banner"),
    ]
    async with factory() as session:
        files = [
            Upload(original_filename=f"{name}-{file}", stored_filename=f"{name}-{file}",
                   url=f"/media/{name}-{file}", mime_type=mime, size=1296, storage_type="local",
                   is_public=public, is_deleted=deleted, entity_type=entity)
            for file, mime, public, deleted, entity in samples
        ]
        session.add_all(files)
        await session.flush()
        ids = [file.id for file in files]
        await session.commit()
    try:
        for kind, expected in [("image", "photo.webp"), ("video", "clip.mp4")]:
            status, result = await call(api, f"/api/admin/uploads?q={name}&kind={kind}&limit=1", "GET", token=admin)
            assert status == 200
            assert result["total"] == result["pages"] == 1
            assert result["items"][0]["original_filename"] == f"{name}-{expected}"
        status, result = await call(api, f"/api/admin/uploads?q={name}", "GET", token=admin)
        assert status == 200 and result["total"] == 2
        for index, file_id in enumerate(ids):
            status, row = await call(api, f"/api/admin/uploads?file_id={file_id}", "GET", token=admin)
            assert status == 200
            assert [item["id"] for item in row["items"]] == ([file_id] if index < 2 else [])
        status, _ = await call(api, f"/api/admin/uploads?q={name}&kind=all", "GET", token=admin)
        assert status == 400
    finally:
        async with factory() as session:
            await session.execute(delete(Upload).where(Upload.stored_filename.startswith(name)))
            await session.commit()
