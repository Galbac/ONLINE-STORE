from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from source.api.api_v1.views.public_settings import get_public_store_settings
from source.api.dependencies import select_store_context
from source.repositories.banner import BannerRepository
from source.repositories.category import CategoryRepository
from source.repositories.pickup_point import PickupPointRepository
from source.repositories.product import ProductRepository
from source.schemas.pydantic.banner import BannerListResponse
from source.schemas.pydantic.category import CategoryListQueryParams, CategoryListResponse
from source.schemas.pydantic.delivery import PickupPointListQueryParams, PickupPointListResponse
from source.schemas.pydantic.product import ProductListQueryParams, ProductListResponse
from source.schemas.pydantic.public_settings import PublicStoreSettingsResponse
from source.services.banner import BannerService
from source.services.category import CategoryService
from source.services.category_cache import CategoryCacheService
from source.services.delivery import DeliveryService
from source.services.delivery_cache import DeliveryCacheService
from source.services.product import ProductService
from source.services.product_cache import ProductCacheService
from source.services.redis import RedisService

router = APIRouter(tags=["mobile"])


class MobileHomeResponse(BaseModel):
    store_id: int
    settings: PublicStoreSettingsResponse
    stores: PickupPointListResponse
    categories: CategoryListResponse
    products: ProductListResponse
    banners: BannerListResponse


@router.get("/mobile/home", dependencies=[Depends(select_store_context)])
@inject
async def mobile_home(
    response: Response,
    session: FromDishka[AsyncSession],
    redis: FromDishka[RedisService],
    delivery: FromDishka[DeliveryService],
    delivery_cache: FromDishka[DeliveryCacheService],
    points: FromDishka[PickupPointRepository],
    categories: FromDishka[CategoryService],
    category_cache: FromDishka[CategoryCacheService],
    category_repo: FromDishka[CategoryRepository],
    products: FromDishka[ProductService],
    product_cache: FromDishka[ProductCacheService],
    product_repo: FromDishka[ProductRepository],
    banners: FromDishka[BannerService],
    banner_repo: FromDishka[BannerRepository],
    settings: PublicStoreSettingsResponse = Depends(get_public_store_settings),
) -> MobileHomeResponse:
    """Публичная витрина выбранного магазина для первого экрана приложения."""
    store_id = session.info.get("store_id")
    if store_id is None:
        raise HTTPException(status_code=404, detail="Магазин недоступен")
    # Use the existing per-section caches. A second cache could outlive a price or banner.
    response.headers["Cache-Control"] = "no-store"
    return MobileHomeResponse(
        store_id=store_id,
        settings=settings,
        stores=await delivery.get_pickup_points(
            session=session, redis_service=redis, delivery_cache_service=delivery_cache,
            pickup_point_repository=points, query=PickupPointListQueryParams(only_active=True, limit=100),
        ),
        categories=await categories.get_categories(
            session=session, redis_service=redis, category_cache_service=category_cache,
            category_repository=category_repo, query=CategoryListQueryParams(store_id=store_id),
        ),
        products=await products.get_products(
            session=session, redis_service=redis, product_cache_service=product_cache,
            product_repository=product_repo, category_repository=category_repo,
            query=ProductListQueryParams(
                store_id=store_id, limit=settings.mobile_home.shelf_limit, sort="popular", in_stock=True,
            ),
        ),
        banners=await banners.get_active_banners(
            session=session, banner_repository=banner_repo, channel="app",
        ),
    )
