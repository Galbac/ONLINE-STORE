import asyncio
import hashlib
import sys
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from source.config.settings import settings
from source.db.db_helper import db_helper
from source.db.models import (
    Address,
    AdminAuditLog,
    Cart,
    CartItem,
    Category,
    DeliverySettings,
    DeliveryTimeSlot,
    DeliveryZone,
    Favorite,
    IntegrationJob,
    IntegrationLog,
    Notification,
    NotificationLog,
    NotificationSettings,
    Order,
    OrderItem,
    OrderStatusHistory,
    Payment,
    PaymentWebhookLog,
    PickupPoint,
    Product,
    ProductAvailabilityLog,
    ProductImage,
    ProductPriceHistory,
    ProductStock,
    PromoCode,
    PromoCodeUsage,
    RefreshToken,
    Refund,
    StockMovement,
    StoreSettings,
    Upload,
    User,
)
from source.db.models.choises.enum import UserRole
from source.db.models.discount import Discount, DiscountCategory, DiscountProduct
from source.db.models.promo_code import PromoCodeCategory, PromoCodeProduct
from source.services.password import PasswordService
from source.utils.promo_code import calculate_promo_discount
from source.utils.schedule import format_schedule_summary, get_default_schedule

ModelT = TypeVar("ModelT")


NOW = datetime.now(settings.tz)
PASSWORD = "StrongPassword123"
SEED_IMAGE_URL = "https://images.unsplash.com/photo-1542838132-92c53300491e?auto=format&fit=crop&w=900&q=80"
SEED_IMAGE_FILENAME = "seed/grocery-placeholder.jpg"


async def get_one(session: AsyncSession, model: type[ModelT], **filters: Any) -> ModelT | None:
    stmt = select(model)
    for field, value in filters.items():
        stmt = stmt.where(getattr(model, field) == value)
    return await session.scalar(stmt.limit(1))


async def get_or_create(session: AsyncSession, model: type[ModelT], defaults: dict[str, Any] | None = None, **filters: Any) -> ModelT:
    instance = await get_one(session, model, **filters)
    if instance is not None:
        return instance

    instance = model(**filters, **(defaults or {}))
    session.add(instance)
    await session.flush()
    return instance


async def seed_users(session: AsyncSession) -> dict[str, User]:
    password_hash = PasswordService().hash_password(PASSWORD)
    users = {
        "admin": await get_or_create(
            session,
            User,
            phone="+79990000001",
            defaults={
                "name": "Администратор",
                "email": "admin@example.com",
                "password_hash": password_hash,
                "role": UserRole.ADMIN,
                "is_active": True,
            },
        ),
        "manager": await get_or_create(
            session,
            User,
            phone="+79990000002",
            defaults={
                "name": "Менеджер",
                "email": "manager@example.com",
                "password_hash": password_hash,
                "role": UserRole.MANAGER,
                "is_active": True,
            },
        ),
        "customer": await get_or_create(
            session,
            User,
            phone="+79990000003",
            defaults={
                "name": "Иван Покупатель",
                "email": "customer@example.com",
                "password_hash": password_hash,
                "role": UserRole.CUSTOMER,
                "is_active": True,
                "is_phone_verified": True,
                "phone_verified_at": NOW,
            },
        ),
        "courier": await get_or_create(
            session,
            User,
            phone="+79990000004",
            defaults={
                "name": "Курьер",
                "email": "courier@example.com",
                "password_hash": password_hash,
                "role": UserRole.COURIER,
                "is_active": True,
            },
        ),
    }
    await session.flush()
    return users


async def seed_settings(session: AsyncSession) -> None:
    store_settings = await get_one(session, StoreSettings)
    if store_settings is None:
        schedule = get_default_schedule()
        session.add(
            StoreSettings(
                shop_name="Победа",
                legal_name="ИП Магомедов А. М.",
                inn="054702841980",
                ogrn="324054700018920",
                phone="+79285191485",
                email="info@eda-pobeda.ru",
                address="ул. Победы, 87А, Кизляр",
                schedule=schedule,
                working_hours=format_schedule_summary(schedule),
            )
        )
    else:
        store_settings.address = "ул. Победы, 87А, Кизляр"
        store_settings.shop_name = "Победа"
        store_settings.legal_name = "ИП Магомедов А. М."
        if store_settings.schedule:
            store_settings.working_hours = format_schedule_summary(store_settings.schedule)
        session.add(store_settings)

    delivery_settings = await get_one(session, DeliverySettings)
    if delivery_settings is None:
        session.add(
            DeliverySettings(
                min_order_amount=Decimal("1000.00"),
                base_price=Decimal("199.00"),
                free_from_amount=Decimal("3000.00"),
                default_city="Кизляр",
            )
        )
    else:
        delivery_settings.default_city = "Кизляр"
        delivery_settings.base_price = Decimal("199.00")
        delivery_settings.min_order_amount = Decimal("1000.00")
        delivery_settings.free_from_amount = Decimal("3000.00")
        session.add(delivery_settings)
    if await get_one(session, NotificationSettings) is None:
        session.add(NotificationSettings(email_from="noreply@eda-pobeda.ru", telegram_admin_chat_id="100000001"))
    await session.flush()


async def seed_placeholder_image(session: AsyncSession, admin: User) -> Upload:
    return await get_or_create(
        session,
        Upload,
        stored_filename=SEED_IMAGE_FILENAME,
        defaults={
            "original_filename": "grocery-placeholder.jpg",
            "mime_type": "image/jpeg",
            "size": 180000,
            "storage_type": "external",
            "url": SEED_IMAGE_URL,
            "entity_type": "catalog",
            "uploaded_by": admin.id,
            "is_public": True,
        },
    )


async def apply_placeholder_image(session: AsyncSession, placeholder: Upload) -> None:
    categories = (await session.scalars(select(Category))).all()
    for category in categories:
        if not category.image_url:
            category.image_file_id = placeholder.id
            category.image_url = SEED_IMAGE_URL

    products = (await session.scalars(select(Product))).all()
    for product in products:
        if not product.preview_image_url:
            product.preview_image_url = SEED_IMAGE_URL
        image = await get_one(session, ProductImage, product_id=product.id, is_main=True)
        if image is None:
            image = await get_or_create(
                session,
                ProductImage,
                product_id=product.id,
                url=product.preview_image_url or SEED_IMAGE_URL,
                defaults={
                    "file_id": placeholder.id,
                    "external_url": product.preview_image_url or SEED_IMAGE_URL,
                    "sort_order": 1,
                    "is_main": True,
                },
            )
    await session.flush()


async def seed_catalog(session: AsyncSession, admin: User) -> tuple[dict[str, Category], dict[str, Product]]:
    uploads = [
        await get_or_create(
            session,
            Upload,
            stored_filename=f"seed/{slug}.jpg",
            defaults={
                "original_filename": f"{slug}.jpg",
                "mime_type": "image/jpeg",
                "size": 120000,
                "storage_type": "external",
                "url": SEED_IMAGE_URL,
                "entity_type": "catalog",
                "uploaded_by": admin.id,
            },
        )
        for slug in ("fruits", "vegetables", "milk", "bread")
    ]

    categories: dict[str, Category] = {}
    for index, (slug, name, description) in enumerate(
        (
            ("frukty-i-yagody", "Фрукты и ягоды", "Свежие фрукты и ягоды"),
            ("ovoshchi", "Овощи", "Овощи на каждый день"),
            ("molochnye-produkty", "Молочные продукты", "Молоко, сыр и йогурты"),
            ("khleb-i-vypechka", "Хлеб и выпечка", "Свежая выпечка"),
        )
    ):
        categories[slug] = await get_or_create(
            session,
            Category,
            slug=slug,
            defaults={
                "name": name,
                "description": description,
                "image_file_id": uploads[index].id,
                "image_url": SEED_IMAGE_URL,
                "sort_order": index + 1,
                "is_active": True,
                "sync_status": "synced",
                "external_1c_id": f"cat-{index + 1:03}",
            },
        )

    products_data = (
        ("apple-gala", "Яблоки Гала", categories["frukty-i-yagody"], "кг", "weight", "169.00", "199.00", "48.000"),
        ("banana", "Бананы", categories["frukty-i-yagody"], "кг", "weight", "149.00", None, "36.000"),
        ("apelsiny", "Апельсины", categories["frukty-i-yagody"], "кг", "weight", "179.00", None, "50.000"),
        ("grushi", "Груши Конференция", categories["frukty-i-yagody"], "кг", "weight", "219.00", "249.00", "40.000"),
        ("vinograd", "Виноград кишмиш", categories["frukty-i-yagody"], "кг", "weight", "269.00", None, "35.000"),
        ("klubnika", "Клубника свежая", categories["frukty-i-yagody"], "шт", "piece", "399.00", "450.00", "20.000"),
        ("mandariny", "Мандарины", categories["frukty-i-yagody"], "кг", "weight", "199.00", None, "60.000"),
        ("tomato-pink", "Томаты розовые", categories["ovoshchi"], "кг", "weight", "289.00", "349.00", "22.500"),
        ("cucumber-short", "Огурцы короткоплодные", categories["ovoshchi"], "кг", "weight", "199.00", None, "31.000"),
        ("kartofel", "Картофель молодой", categories["ovoshchi"], "кг", "weight", "59.00", None, "150.000"),
        ("morkov", "Морковь мытая", categories["ovoshchi"], "кг", "weight", "49.00", None, "100.000"),
        ("perec", "Перец болгарский", categories["ovoshchi"], "кг", "weight", "249.00", "289.00", "45.000"),
        ("luk", "Лук репчатый", categories["ovoshchi"], "кг", "weight", "39.00", None, "120.000"),
        ("kabachki", "Кабачки свежие", categories["ovoshchi"], "кг", "weight", "129.00", None, "50.000"),
        ("milk-32", "Молоко 3.2%", categories["molochnye-produkty"], "шт", "piece", "99.00", None, "80.000"),
        ("cheese-gouda", "Сыр Гауда", categories["molochnye-produkty"], "шт", "piece", "329.00", "369.00", "18.000"),
        ("maslo-slivochnoe", "Масло сливочное 82.5%", categories["molochnye-produkty"], "шт", "piece", "219.00", "249.00", "40.000"),
        ("smetana", "Сметана 20%", categories["molochnye-produkty"], "шт", "piece", "109.00", None, "60.000"),
        ("kefir", "Кефир 2.5%", categories["molochnye-produkty"], "шт", "piece", "89.00", None, "70.000"),
        ("yogurt", "Йогурт греческий", categories["molochnye-produkty"], "шт", "piece", "79.00", None, "80.000"),
        ("tvorog", "Творог фермерский", categories["molochnye-produkty"], "шт", "piece", "169.00", "199.00", "30.000"),
        ("bread-rye", "Хлеб ржаной", categories["khleb-i-vypechka"], "шт", "piece", "59.00", None, "45.000"),
        ("croissant", "Круассан", categories["khleb-i-vypechka"], "шт", "piece", "89.00", "109.00", "25.000"),
        ("baget", "Багет французский", categories["khleb-i-vypechka"], "шт", "piece", "59.00", None, "50.000"),
        ("bulochka-koritsa", "Булочка с корицей", categories["khleb-i-vypechka"], "шт", "piece", "79.00", "95.00", "30.000"),
        ("lavash", "Лаваш армянский", categories["khleb-i-vypechka"], "шт", "piece", "49.00", None, "60.000"),
        ("baton", "Батон нарезной", categories["khleb-i-vypechka"], "шт", "piece", "45.00", None, "80.000"),
        ("chiabatta", "Чиабатта", categories["khleb-i-vypechka"], "шт", "piece", "85.00", None, "25.000"),
    )
    products: dict[str, Product] = {}
    for index, (slug, name, category, unit, product_type, price, old_price, stock) in enumerate(products_data, start=1):
        product = await get_or_create(
            session,
            Product,
            slug=slug,
            defaults={
                "category_id": category.id,
                "name": name,
                "article": f"ART-{index:04}",
                "barcode": f"46000000000{index:02}",
                "external_1c_id": f"product-{index:03}",
                "sync_status": "synced",
                "last_sync_at": NOW,
                "source": "seed",
                "description": f"{name} свежего урожая и отборного качества.",
                "search_keywords": name.lower(),
                "preview_image_url": SEED_IMAGE_URL,
                "unit": unit,
                "product_type": product_type,
                "price": Decimal(price),
                "old_price": Decimal(old_price) if old_price else None,
                "price_updated_at": NOW,
                "stock_quantity": Decimal(stock),
                "stock_updated_at": NOW,
                "quantity_step": Decimal("0.100") if product_type == "weight" else Decimal("1.000"),
                "min_quantity": Decimal("0.500") if product_type == "weight" else Decimal("1.000"),
                "low_stock_threshold": Decimal("5.000"),
                "is_halal": False,
                "popularity": 100 - index,
                "is_active": True,
                "is_available": True,
            },
        )
        products[slug] = product
        await get_or_create(
            session,
            ProductImage,
            product_id=product.id,
            url=SEED_IMAGE_URL,
            defaults={
                "file_id": uploads[0].id,
                "external_url": SEED_IMAGE_URL,
                "sort_order": 1,
                "is_main": True,
            },
        )
        await get_or_create(
            session,
            ProductPriceHistory,
            product_id=product.id,
            source="seed",
            defaults={
                "old_price": product.old_price or product.price,
                "new_price": product.price,
                "changed_at": NOW.replace(microsecond=0),
            },
        )
        await get_or_create(
            session,
            StockMovement,
            product_id=product.id,
            operation="income",
            reason="seed initial stock",
            defaults={
                "user_id": admin.id,
                "quantity": product.stock_quantity,
                "previous_stock_quantity": Decimal("0.000"),
                "new_stock_quantity": product.stock_quantity,
                "low_stock_threshold": product.low_stock_threshold,
                "source": "seed",
                "created_at": NOW,
            },
        )
        await get_or_create(
            session,
            ProductAvailabilityLog,
            product_id=product.id,
            reason="seed availability",
            defaults={"user_id": admin.id, "is_available": True, "status": "success"},
        )
    await session.flush()
    return categories, products


async def seed_delivery(session: AsyncSession, admin: User) -> tuple[DeliveryZone, PickupPoint, DeliveryTimeSlot]:
    zone = await get_or_create(
        session,
        DeliveryZone,
        name="Кизляр — Центр",
        city="Кизляр",
        defaults={
            "description": "Базовая зона доставки по Кизляру",
            "price": Decimal("199.00"),
            "free_delivery_from": Decimal("3000.00"),
            "min_order_amount": Decimal("1000.00"),
            "sort_order": 1,
            "deleted_by": None,
        },
    )
    pickup = await get_or_create(
        session,
        PickupPoint,
        name="Супермаркет «Победа»",
        address="ул. Победы, 87А",
        defaults={
            "city": "Кизляр",
            "working_hours": "08:00-22:00",
            "phone": "+7 (928) 519-14-85",
            "latitude": Decimal("43.849900"),
            "longitude": Decimal("46.711800"),
            "sort_order": 1,
        },
    )
    slot = await get_or_create(
        session,
        DeliveryTimeSlot,
        delivery_type="delivery",
        label="09:00-11:00",
        defaults={
            "pickup_point_id": None,
            "start_time": time(9, 0),
            "end_time": time(11, 0),
            "orders_limit": 10,
            "sort_order": 1,
        },
    )
    await get_or_create(
        session,
        DeliveryTimeSlot,
        delivery_type="pickup",
        pickup_point_id=pickup.id,
        label="13:00-16:00",
        defaults={"start_time": time(13, 0), "end_time": time(16, 0), "orders_limit": 20, "sort_order": 2},
    )
    await session.flush()
    return zone, pickup, slot


async def seed_marketing(
    session: AsyncSession,
    admin: User,
    categories: dict[str, Category],
    products: dict[str, Product],
) -> tuple[Discount, PromoCode]:
    discount = await get_or_create(
        session,
        Discount,
        name="Скидка на фрукты",
        defaults={
            "type": "catalog",
            "discount_type": "percent",
            "discount_value": Decimal("10.00"),
            "applicable_category_id": categories["frukty-i-yagody"].id,
            "starts_at": NOW - timedelta(days=1),
            "ends_at": NOW + timedelta(days=30),
        },
    )
    await get_or_create(session, DiscountCategory, discount_id=discount.id, category_id=categories["frukty-i-yagody"].id)
    await get_or_create(session, DiscountProduct, discount_id=discount.id, product_id=products["apple-gala"].id)

    promo_code = await get_or_create(
        session,
        PromoCode,
        code="WELCOME10",
        defaults={
            "name": "Скидка для первого заказа",
            "description": "10% на заказ от 1000 рублей",
            "discount_type": "percent",
            "discount_value": Decimal("10.00"),
            "min_order_amount": Decimal("1000.00"),
            "max_discount_amount": Decimal("500.00"),
            "usage_limit": 1000,
            "per_user_usage_limit": 1,
            "applicable_category_id": categories["frukty-i-yagody"].id,
            "allow_discounted_products": True,
            "starts_at": NOW - timedelta(days=1),
            "ends_at": NOW + timedelta(days=60),
        },
    )
    await get_or_create(session, PromoCodeCategory, promo_code_id=promo_code.id, category_id=categories["frukty-i-yagody"].id)
    await get_or_create(session, PromoCodeProduct, promo_code_id=promo_code.id, product_id=products["banana"].id)
    await session.flush()
    return discount, promo_code


async def default_store_id(session: AsyncSession) -> int | None:
    return await session.scalar(select(PickupPoint.id).where(
        PickupPoint.is_active.is_(True), PickupPoint.is_deleted.is_(False),
    ).order_by(PickupPoint.sort_order, PickupPoint.id).limit(1))


async def seed_customer_lists(
    session: AsyncSession,
    user_id: int,
    store_id: int | None,
    products: list[Product],
    *,
    fill_cart: bool,
) -> None:
    if store_id is None:
        return
    cart = await get_or_create(session, Cart, user_id=user_id, store_id=store_id) if fill_cart else None
    for product in products:
        await get_or_create(session, Favorite, user_id=user_id, store_id=store_id, product_id=product.id)
        if cart is not None:
            await get_or_create(
                session,
                CartItem,
                cart_id=cart.id,
                product_id=product.id,
                defaults={
                    "name": product.name,
                    "quantity": Decimal("1.000"),
                    "unit": product.unit,
                    "price": product.price,
                    "total_price": product.price,
                },
            )


async def seed_customer_flow(
    session: AsyncSession,
    users: dict[str, User],
    products: dict[str, Product],
    promo_code: PromoCode,
    zone: DeliveryZone,
    pickup: PickupPoint,
    slot: DeliveryTimeSlot,
) -> Order:
    customer = users["customer"]
    address = await get_or_create(
        session,
        Address,
        user_id=customer.id,
        title="Дом",
        defaults={
            "city": "Кизляр",
            "street": "Ленина",
            "house": "15",
            "apartment": "42",
            "floor": "8",
            "comment": "Позвонить за 10 минут",
            "is_default": True,
        },
    )
    await seed_customer_lists(
        session, customer.id, await default_store_id(session), [products["apple-gala"], products["milk-32"]],
        fill_cart=False,
    )

    apple_quantity = Decimal("7.000")
    items = ((products["apple-gala"], apple_quantity), (products["milk-32"], Decimal("1.000")))
    subtotal = sum(product.price * quantity for product, quantity in items)
    promo_discount = calculate_promo_discount(
        discount_type=promo_code.discount_type,
        discount_value=promo_code.discount_value,
        amount=products["apple-gala"].price * apple_quantity,
        max_discount_amount=promo_code.max_discount_amount,
    )
    delivery_price = zone.price or Decimal("0.00")
    order = await get_or_create(
        session,
        Order,
        order_number="SEED-0001",
        defaults={
            "user_id": customer.id,
            "address_id": address.id,
            "fulfilling_store_id": pickup.id,
            "delivery_zone_id": zone.id,
            "status": "new",
            "payment_method": "online",
            "payment_status": "paid",
            "delivery_type": "delivery",
            "delivery_date": date.today() + timedelta(days=1),
            "delivery_time_slot_id": slot.id,
            "delivery_price": delivery_price,
            "subtotal": subtotal,
            "discount_amount": Decimal("0.00"),
            "promo_discount_amount": promo_discount,
            "final_price": subtotal + delivery_price - promo_discount,
            "customer_name": customer.name,
            "customer_phone": customer.phone,
            "customer_email": customer.email,
            "comment": "Демо-заказ",
            "sync_status": "pending",
            "items_count": len(items),
        },
    )
    for product, quantity in items:
        await get_or_create(
            session,
            OrderItem,
            order_id=order.id,
            product_id=product.id,
            defaults={
                "product_name": product.name,
                "product_slug": product.slug,
                "quantity": quantity,
                "unit": product.unit,
                "product_type": product.product_type,
                "price": product.price,
                "old_price": product.old_price,
                "discount_amount": Decimal("0.00"),
                "total_price": product.price * quantity,
                "final_price": product.price * quantity,
            },
        )
    await get_or_create(session, OrderStatusHistory, order_id=order.id, status=order.status, defaults={"comment": "Заказ создан", "changed_by": customer.id})
    await get_or_create(session, PromoCodeUsage, promo_code_id=promo_code.id, user_id=customer.id, order_id=order.id, defaults={"status": "applied"})
    await session.flush()
    return order


async def seed_payments_and_logs(session: AsyncSession, users: dict[str, User], order: Order) -> None:
    payment = await get_or_create(
        session,
        Payment,
        provider_payment_id="seed-payment-0001",
        defaults={
            "order_id": order.id,
            "amount": order.final_price,
            "currency": "RUB",
            "status": "paid",
            "provider": "yookassa",
            "payment_url": "https://payment.example.com/seed-payment-0001",
            "paid_at": NOW,
            "refund_status": "none",
        },
    )
    await get_or_create(
        session,
        PaymentWebhookLog,
        provider_event_id="seed-webhook-0001",
        defaults={
            "event_type": "payment.succeeded",
            "provider_payment_id": payment.provider_payment_id,
            "payment_id": payment.id,
            "payload": {"event": "payment.succeeded"},
            "processing_status": "processed",
        },
    )
    await get_or_create(
        session,
        Refund,
        provider_refund_id="seed-refund-0001",
        defaults={"payment_id": payment.id, "amount": Decimal("0.00"), "currency": "RUB", "status": "created", "reason": "demo"},
    )
    await get_or_create(
        session,
        Notification,
        user_id=users["customer"].id,
        title="Заказ создан",
        defaults={"type": "order", "message": f"Заказ {order.order_number} успешно создан", "is_read": False},
    )
    await get_or_create(
        session,
        NotificationLog,
        channel="email",
        recipient="customer@example.com",
        subject="Заказ создан",
        defaults={"message": f"Заказ {order.order_number} успешно создан", "status": "sent", "created_by": users["admin"].id},
    )
    await get_or_create(
        session,
        IntegrationJob,
        type="orders_export",
        started_by=users["admin"].id,
        defaults={
            "status": "finished",
            "full_sync": False,
            "started_at": NOW - timedelta(minutes=5),
            "finished_at": NOW,
            "result_payload": {"orders_exported": 1},
        },
    )
    await get_or_create(
        session,
        IntegrationLog,
        system="1c",
        entity_type="order",
        entity_id=order.id,
        action="export",
        defaults={
            "status": "success",
            "request_payload": {"order_number": order.order_number},
            "response_payload": {"external_id": "1c-order-seed-0001"},
        },
    )
    await get_or_create(
        session,
        AdminAuditLog,
        login=users["admin"].email,
        event="seed_database",
        defaults={
            "user_id": users["admin"].id,
            "status": "success",
            "ip_address": "127.0.0.1",
            "user_agent": "seed_db.py",
            "details": {"script": "scripts/seed_db.py"},
        },
    )
    await get_or_create(
        session,
        RefreshToken,
        token_hash=hashlib.sha256(b"seed-refresh-token").hexdigest(),
        defaults={"user_id": users["customer"].id, "expires_at": NOW + timedelta(days=30)},
    )
    await session.flush()


async def seed_bulk_catalog(session: AsyncSession, admin: User) -> dict[str, Product]:
    category_specs = (
        ("myaso-i-ptitsa", "Мясо и птица", "Говядина, курица, индейка"),
        ("ryba-i-moreprodukty", "Рыба и морепродукты", "Охлажденная рыба и морепродукты"),
        ("krupy-i-makarony", "Крупы и макароны", "Бакалея для гарниров"),
        ("konservy", "Консервы", "Овощные, рыбные и мясные консервы"),
        ("napitki", "Напитки", "Вода, соки и лимонады"),
        ("chai-i-kofe", "Чай и кофе", "Горячие напитки"),
        ("sladosti", "Сладости", "Шоколад, печенье и конфеты"),
        ("zamorozka", "Заморозка", "Замороженные продукты"),
        ("sousy-i-specii", "Соусы и специи", "Приправы и соусы"),
        ("detskoe-pitanie", "Детское питание", "Пюре, каши и смеси"),
        ("bytovaya-himiya", "Бытовая химия", "Средства для дома"),
        ("gigiena", "Гигиена", "Товары для ухода"),
    )
    product_names = (
        ("Куриное филе", "Фарш говяжий", "Индейка филе", "Голень куриная", "Стейк говяжий", "Котлеты домашние", "Бекон", "Сосиски молочные"),
        ("Лосось стейк", "Треска филе", "Креветки", "Скумбрия", "Сельдь", "Мидии", "Кальмар", "Форель"),
        ("Рис жасмин", "Гречка", "Овсяные хлопья", "Макароны спагетти", "Булгур", "Киноа", "Перловка", "Кускус"),
        ("Горошек", "Кукуруза", "Томаты резаные", "Тунец", "Фасоль красная", "Оливки", "Сардины", "Паштет"),
        ("Вода негазированная", "Вода газированная", "Сок яблочный", "Сок апельсиновый", "Морс", "Лимонад", "Квас", "Холодный чай"),
        ("Чай черный", "Чай зеленый", "Кофе зерновой", "Кофе молотый", "Какао", "Цикорий", "Капсулы кофе", "Травяной сбор"),
        ("Шоколад молочный", "Печенье овсяное", "Мармелад", "Вафли", "Конфеты ассорти", "Зефир", "Пряники", "Пирожное"),
        ("Пельмени", "Вареники", "Овощная смесь", "Пицца", "Наггетсы", "Блины", "Мороженое", "Ягоды замороженные"),
        ("Кетчуп", "Майонез", "Соевый соус", "Горчица", "Перец черный", "Паприка", "Карри", "Соль морская"),
        ("Пюре яблочное", "Пюре овощное", "Каша рисовая", "Смесь молочная", "Печенье детское", "Сок детский", "Творожок", "Вода детская"),
        ("Порошок стиральный", "Гель для стирки", "Средство для посуды", "Губки", "Пакеты мусорные", "Чистящий крем", "Кондиционер белья", "Салфетки"),
        ("Шампунь", "Гель для душа", "Мыло", "Зубная паста", "Щетка зубная", "Бумага туалетная", "Ватные диски", "Дезодорант"),
    )

    CHICKEN_FILLET_IMAGES = (
        "https://images.unsplash.com/photo-1604503468506-a8da13d82791?auto=format&fit=crop&w=800&q=80",
        "https://images.unsplash.com/photo-1587593810167-a84920ea0781?auto=format&fit=crop&w=800&q=80",
        "https://images.unsplash.com/photo-1628771065518-0d82f1938462?auto=format&fit=crop&w=800&q=80",
    )

    products: dict[str, Product] = {}
    for category_index, (slug, name, description) in enumerate(category_specs, start=10):
        upload = await get_or_create(
            session,
            Upload,
            stored_filename=f"seed/{slug}.jpg",
            defaults={
                "original_filename": f"{slug}.jpg",
                "mime_type": "image/jpeg",
                "size": 140000 + category_index,
                "storage_type": "external",
                "url": SEED_IMAGE_URL,
                "entity_type": "catalog",
                "uploaded_by": admin.id,
            },
        )
        category = await get_or_create(
            session,
            Category,
            slug=slug,
            defaults={
                "name": name,
                "description": description,
                "image_file_id": upload.id,
                "image_url": SEED_IMAGE_URL,
                "sort_order": category_index,
                "is_active": True,
                "sync_status": "synced",
                "external_1c_id": f"bulk-cat-{category_index:03}",
            },
        )
        for product_index, product_name in enumerate(product_names[category_index - 10], start=1):
            product_slug = f"{slug}-{product_index:02}"
            price = Decimal(69 + category_index * 9 + product_index * 13).quantize(Decimal("1.00"))
            old_price = price + Decimal("30.00") if product_index % 3 == 0 else None
            product_type = "weight" if category_index in (10, 11) and product_index <= 4 else "piece"
            unit = "кг" if product_type == "weight" else "шт"
            min_quantity = Decimal("0.500") if product_type == "weight" else Decimal("1.000")
            quantity_step = Decimal("0.100") if product_type == "weight" else Decimal("1.000")
            article = f"ART-{category_index}{product_index:02}"
            desc = f"{product_name} отборного качества с доставкой на дом."
            is_halal = False
            preview_img = SEED_IMAGE_URL

            # Specific high-fidelity tuning for meat & poultry
            if slug == "myaso-i-ptitsa":
                if product_index == 1:  # Куриное филе
                    product_name = "Куриное филе охлажденное"
                    article = "PF-1041"
                    desc = (
                        "Нежное охлажденное филе куриной грудки высшего сорта от проверенных фермерских хозяйств Дагестана. "
                        "Без антибиотиков и ГМО. Продукт сертифицирован Халяль. Идеально подходит для запекания, жарки на гриле "
                        "и диетического рациона. Доставляется с соблюдением температурного режима от 0°C до +4°C."
                    )
                    price = Decimal("399.00")
                    old_price = Decimal("449.00")
                    product_type = "weight"
                    unit = "кг"
                    min_quantity = Decimal("0.500")
                    quantity_step = Decimal("0.100")
                    is_halal = True
                    preview_img = CHICKEN_FILLET_IMAGES[0]
                elif product_index == 7:  # Бекон из свинины
                    product_name = "Бекон из свинины с/к, 200 г"
                    article = "ART-1047"
                    desc = "Сырокопченый бекон из свинины с тонкими мясными прослойками. Натуральное копчение на буковой щепе."
                    price = Decimal("249.00")
                    old_price = None
                    product_type = "piece"
                    unit = "шт"
                    min_quantity = Decimal("1.000")
                    quantity_step = Decimal("1.000")
                    is_halal = False
                elif "свинин" in product_name.lower() or "бекон" in product_name.lower():
                    is_halal = False
                else:
                    is_halal = True

            product = await get_or_create(
                session,
                Product,
                slug=product_slug,
                defaults={
                    "category_id": category.id,
                    "name": product_name,
                    "article": article,
                    "barcode": f"4610000{category_index:02}{product_index:02}",
                    "external_1c_id": f"bulk-product-{category_index:03}-{product_index:02}",
                    "sync_status": "synced",
                    "last_sync_at": NOW,
                    "source": "seed",
                    "description": desc,
                    "search_keywords": f"{product_name.lower()} {name.lower()}",
                    "preview_image_url": preview_img,
                    "unit": unit,
                    "product_type": product_type,
                    "price": price,
                    "old_price": old_price,
                    "price_updated_at": NOW,
                    "stock_quantity": Decimal(15 + product_index * 7),
                    "stock_updated_at": NOW,
                    "quantity_step": quantity_step,
                    "min_quantity": min_quantity,
                    "low_stock_threshold": Decimal("5.000"),
                    "is_halal": is_halal,
                    "popularity": 250 - category_index * 5 - product_index,
                    "is_active": True,
                    "is_available": product_index != 8,
                },
            )
            # Make sure updated values are refreshed in existing seed record
            product.name = product_name
            product.article = article
            product.description = desc
            product.price = price
            product.old_price = old_price
            product.product_type = product_type
            product.unit = unit
            product.min_quantity = min_quantity
            product.quantity_step = quantity_step
            product.is_halal = is_halal
            product.preview_image_url = preview_img
            session.add(product)
            await session.flush()

            products[product_slug] = product

            if product_slug == "myaso-i-ptitsa-01":
                # Create 3 gallery images for chicken fillet
                for img_order, img_url in enumerate(CHICKEN_FILLET_IMAGES, start=1):
                    await get_or_create(
                        session,
                        ProductImage,
                        product_id=product.id,
                        sort_order=img_order,
                        defaults={
                            "url": img_url,
                            "file_id": upload.id,
                            "external_url": img_url,
                            "is_main": img_order == 1,
                        },
                    )
            else:
                await get_or_create(
                    session,
                    ProductImage,
                    product_id=product.id,
                    url=SEED_IMAGE_URL,
                    defaults={
                        "file_id": upload.id,
                        "external_url": SEED_IMAGE_URL,
                        "sort_order": 1,
                        "is_main": True,
                    },
                )
            await get_or_create(
                session,
                ProductPriceHistory,
                product_id=product.id,
                source="seed",
                defaults={"old_price": old_price or price, "new_price": price, "changed_at": NOW.replace(microsecond=0)},
            )
            await get_or_create(
                session,
                StockMovement,
                product_id=product.id,
                operation="income",
                reason="bulk seed initial stock",
                defaults={
                    "user_id": admin.id,
                    "quantity": product.stock_quantity,
                    "previous_stock_quantity": Decimal("0.000"),
                    "new_stock_quantity": product.stock_quantity,
                    "low_stock_threshold": product.low_stock_threshold,
                    "source": "seed",
                    "created_at": NOW,
                },
            )
    await session.flush()
    return products


async def seed_bulk_delivery(session: AsyncSession, admin: User) -> tuple[list[DeliveryZone], list[PickupPoint], list[DeliveryTimeSlot]]:
    zones = []
    for index, (name, city, price) in enumerate(
        (
            ("Кизляр — Центральный", "Кизляр", "199.00"),
            ("Кизляр — Черёмушки", "Кизляр", "249.00"),
            ("Кизляр — Южный / Пригород", "Кизляр", "299.00"),
        ),
        start=1,
    ):
        zones.append(
            await get_or_create(
                session,
                DeliveryZone,
                name=name,
                city=city,
                defaults={
                    "description": f"Зона доставки: {name}",
                    "price": Decimal(price),
                    "free_delivery_from": Decimal("3000.00"),
                    "min_order_amount": Decimal("1000.00"),
                    "sort_order": index,
                    "deleted_by": None,
                },
            )
        )

    pickups = []
    for index, (name, city, address) in enumerate(
        (
            ("Супермаркет «Победа» (Центральный)", "Кизляр", "ул. Победы, 87А"),
            ("Пункт выдачи «Победа» на Ленина", "Кизляр", "ул. Ленина, 45"),
        ),
        start=1,
    ):
        pickups.append(
            await get_or_create(
                session,
                PickupPoint,
                name=name,
                address=address,
                defaults={
                    "city": city,
                    "working_hours": "08:00-22:00",
                    "phone": f"+7 (928) 519-14-8{index}",
                    "latitude": Decimal("43.849900") + Decimal(index) / Decimal("1000"),
                    "longitude": Decimal("46.711800") + Decimal(index) / Decimal("1000"),
                    "sort_order": index,
                },
            )
        )

    slots = []
    for index, (start_hour, end_hour) in enumerate(((9, 11), (11, 13), (13, 15), (15, 18), (18, 21)), start=1):
        slots.append(
            await get_or_create(
                session,
                DeliveryTimeSlot,
                delivery_type="delivery",
                label=f"{start_hour:02}:00-{end_hour:02}:00",
                defaults={
                    "pickup_point_id": None,
                    "start_time": time(start_hour, 0),
                    "end_time": time(end_hour, 0),
                    "orders_limit": 15,
                    "sort_order": index,
                },
            )
        )
    await session.flush()
    return zones, pickups, slots


async def seed_bulk_marketing(
    session: AsyncSession,
    products: dict[str, Product],
) -> tuple[list[Discount], list[PromoCode]]:
    product_list = list(products.values())
    discounts = []
    for index, product in enumerate(product_list[:10], start=1):
        discount = await get_or_create(
            session,
            Discount,
            name=f"Демо-скидка {index}",
            defaults={
                "type": "catalog",
                "discount_type": "percent" if index % 2 else "fixed",
                "discount_value": Decimal("5.00") if index % 2 else Decimal("50.00"),
                "applicable_product_id": product.id,
                "starts_at": NOW - timedelta(days=index),
                "ends_at": NOW + timedelta(days=20 + index),
            },
        )
        discounts.append(discount)
        await get_or_create(session, DiscountProduct, discount_id=discount.id, product_id=product.id)

    promo_codes = []
    for index in range(1, 11):
        promo = await get_or_create(
            session,
            PromoCode,
            code=f"SEED{index:02}",
            defaults={
                "name": f"Демо-промокод {index}",
                "description": f"Промокод для демо-заказов #{index}",
                "discount_type": "percent" if index % 2 else "fixed",
                "discount_value": Decimal("7.00") if index % 2 else Decimal("100.00"),
                "min_order_amount": Decimal("800.00"),
                "max_discount_amount": Decimal("700.00"),
                "usage_limit": 500,
                "per_user_usage_limit": 3,
                "allow_discounted_products": True,
                "starts_at": NOW - timedelta(days=1),
                "ends_at": NOW + timedelta(days=90),
            },
        )
        promo_codes.append(promo)
        await get_or_create(session, PromoCodeProduct, promo_code_id=promo.id, product_id=product_list[index].id)
    await session.flush()
    return discounts, promo_codes


async def seed_bulk_customers_and_orders(
    session: AsyncSession,
    admin: User,
    demo_customer: User,
    products: dict[str, Product],
    zones: list[DeliveryZone],
    pickups: list[PickupPoint],
    slots: list[DeliveryTimeSlot],
    promo_codes: list[PromoCode],
) -> None:
    password_hash = PasswordService().hash_password(PASSWORD)
    product_list = list(products.values())
    statuses = ("new", "confirmed", "assembling", "delivering", "completed", "cancelled")
    payment_statuses = ("unpaid", "paid", "unpaid", "paid", "paid", "cancelled")
    store_id = await default_store_id(session)
    customers = []

    for index in range(1, 41):
        customer = await get_or_create(
            session,
            User,
            phone=f"+79990100{index:03}",
            defaults={
                "name": f"Демо Покупатель {index}",
                "email": f"seed.customer{index:03}@example.com",
                "password_hash": password_hash,
                "role": UserRole.CUSTOMER,
                "is_active": True,
                "is_blocked": index % 19 == 0,
                "block_reason": "Демо-блокировка" if index % 19 == 0 else None,
            },
        )
        customers.append(customer)
        await get_or_create(
            session,
            Address,
            user_id=customer.id,
            title="Основной адрес",
            defaults={
                "city": zones[index % len(zones)].city,
                "street": f"Демо-улица {index}",
                "house": str(10 + index),
                "apartment": str(20 + index),
                "floor": str(index % 20 + 1),
                "comment": "Данные для демонстрации",
                "is_default": True,
            },
        )
        await seed_customer_lists(
            session, customer.id, store_id,
            [product_list[(index + offset) % len(product_list)] for offset in range(2)],
            fill_cart=True,
        )

    pickup_slot = await get_one(session, DeliveryTimeSlot, delivery_type="pickup", pickup_point_id=None)
    # Keep two orders per bulk customer and a second history page for the demo login.
    bulk_count = 2 * len(customers)
    order_count = bulk_count + 20
    for index in range(1, order_count + 1):
        customer = customers[(index - 1) % len(customers)] if index <= bulk_count else demo_customer
        is_pickup = index % 4 == 0
        online = bool(index % 2)
        zone = zones[index % len(zones)]
        pickup = pickups[index % len(pickups)]
        slot = pickup_slot if is_pickup else slots[index % len(slots)]
        items = [product_list[(index + offset * 7) % len(product_list)] for offset in range(3)]
        quantities = [Decimal("1.000"), Decimal("2.000"), Decimal("1.500") if items[2].product_type == "weight" else Decimal("1.000")]
        totals = [
            (product.price * quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            for product, quantity in zip(items, quantities, strict=True)
        ]
        subtotal = sum(totals, Decimal("0.00"))
        promo_code = None
        promo_discount = Decimal("0.00")
        if index % 3 == 0:
            for product, amount in zip(items, totals, strict=True):
                product_index = product_list.index(product)
                if 1 <= product_index <= len(promo_codes):
                    candidate = promo_codes[product_index - 1]
                    if subtotal >= candidate.min_order_amount:
                        promo_code = candidate
                        promo_discount = calculate_promo_discount(
                            discount_type=promo_code.discount_type,
                            discount_value=promo_code.discount_value,
                            amount=amount,
                            max_discount_amount=promo_code.max_discount_amount,
                        )
                        break
        free_delivery = zone.free_delivery_from is not None and subtotal - promo_discount >= zone.free_delivery_from
        delivery_price = Decimal("0.00") if is_pickup or free_delivery else zone.price
        final_price = subtotal + delivery_price - promo_discount
        status = statuses[index % len(statuses)]
        payment_status = payment_statuses[index % len(payment_statuses)]
        address = None if is_pickup else await get_one(session, Address, user_id=customer.id, is_default=True)

        order = await get_or_create(
            session,
            Order,
            order_number=f"SEED-{index + 1:04}",
            defaults={
                "user_id": customer.id,
                "address_id": address.id if address else None,
                "pickup_point_id": pickup.id if is_pickup else None,
                "fulfilling_store_id": pickup.id,
                "delivery_zone_id": None if is_pickup else zone.id,
                "status": status,
                "payment_method": "online" if online else "on_delivery",
                "payment_status": payment_status,
                "delivery_type": "pickup" if is_pickup else "delivery",
                "delivery_date": date.today() + timedelta(days=index % 7),
                "delivery_time_slot_id": slot.id if slot else None,
                "delivery_price": delivery_price,
                "subtotal": subtotal,
                "discount_amount": Decimal("0.00"),
                "promo_discount_amount": promo_discount,
                "final_price": final_price,
                "customer_name": customer.name,
                "customer_phone": customer.phone,
                "customer_email": customer.email,
                "comment": f"Демо-заказ #{index}",
                "internal_comment": "Сгенерировано seed-скриптом",
                "cancel_reason": "Демо-отмена" if status == "cancelled" else None,
                "cancelled_at": NOW if status == "cancelled" else None,
                "cancelled_by": "customer" if status == "cancelled" else None,
                "cancelled_by_user_id": customer.id if status == "cancelled" else None,
                "sync_status": "synced" if index % 5 else "pending",
                "external_1c_id": f"1c-seed-order-{index:04}" if index % 5 else None,
                "last_sync_at": NOW if index % 5 else None,
                "items_count": len(items),
            },
        )

        for product, quantity, total in zip(items, quantities, totals, strict=True):
            await get_or_create(
                session,
                OrderItem,
                order_id=order.id,
                product_id=product.id,
                defaults={
                    "product_name": product.name,
                    "product_slug": product.slug,
                    "quantity": quantity,
                    "unit": product.unit,
                    "product_type": product.product_type,
                    "price": product.price,
                    "old_price": product.old_price,
                    "discount_amount": Decimal("0.00"),
                    "total_price": total,
                    "final_price": total,
                },
            )

        old_status = None
        history = ["new"]
        if order.status not in {"new", "created", "cancelled"}:
            history.append("confirmed")
        if order.status not in history:
            history.append(order.status)
        for history_status in history:
            await get_or_create(
                session,
                OrderStatusHistory,
                order_id=order.id,
                status=history_status,
                defaults={"old_status": old_status, "comment": f"Статус: {history_status}", "changed_by": admin.id},
            )
            old_status = history_status

        if promo_code is not None:
            await get_or_create(session, PromoCodeUsage, promo_code_id=promo_code.id, user_id=customer.id, order_id=order.id, defaults={"status": "applied"})

        if online:
            provider_payment_id = f"seed-payment-{index + 1:04}"
            payment = await get_or_create(
                session,
                Payment,
                provider_payment_id=provider_payment_id,
                defaults={
                    "order_id": order.id,
                    "amount": final_price,
                    "currency": "RUB",
                    "status": payment_status,
                    "provider": "yookassa",
                    "payment_url": f"https://payment.example.com/{provider_payment_id}",
                    "paid_at": NOW - timedelta(days=index % 10) if payment_status == "paid" else None,
                    "cancelled_at": NOW if payment_status == "cancelled" else None,
                    "refund_status": "none",
                },
            )
            await get_or_create(
                session,
                PaymentWebhookLog,
                provider_event_id=f"seed-webhook-{index + 1:04}",
                defaults={
                    "event_type": f"payment.{payment_status}",
                    "provider_payment_id": provider_payment_id,
                    "payment_id": payment.id,
                    "payload": {"event": f"payment.{payment_status}", "order_number": order.order_number},
                    "processing_status": "processed",
                },
            )
        await get_or_create(
            session,
            Notification,
            user_id=customer.id,
            title=f"Заказ {order.order_number}",
            defaults={
                "type": "order",
                "message": f"Статус заказа: {status}",
                "is_read": index % 2 == 0,
                "read_at": NOW if index % 2 == 0 else None,
            },
        )
        await get_or_create(
            session,
            NotificationLog,
            channel="email",
            recipient=customer.email,
            subject=f"Заказ {order.order_number}",
            defaults={"message": f"Статус заказа: {status}", "status": "sent", "created_by": admin.id},
        )
        await get_or_create(
            session,
            IntegrationLog,
            system="1c",
            entity_type="order",
            entity_id=order.id,
            action="export",
            defaults={
                "status": "success" if index % 5 else "error",
                "request_payload": {"order_number": order.order_number},
                "response_payload": {"external_id": order.external_1c_id} if order.external_1c_id else None,
                "error_message": "Демо-ошибка синхронизации" if index % 5 == 0 else None,
            },
        )

    await get_or_create(
        session,
        IntegrationJob,
        type="bulk_seed_orders_export",
        started_by=admin.id,
        defaults={
            "status": "finished",
            "full_sync": True,
            "started_at": NOW - timedelta(minutes=15),
            "finished_at": NOW,
            "result_payload": {"orders_exported": order_count, "products_created": len(product_list)},
        },
    )
    await session.flush()


async def seed_bulk_data(session: AsyncSession, users: dict[str, User]) -> dict[str, Product]:
    products = await seed_bulk_catalog(session, users["admin"])
    zones, pickups, slots = await seed_bulk_delivery(session, users["admin"])
    _, promo_codes = await seed_bulk_marketing(session, products)
    await seed_bulk_customers_and_orders(session, users["admin"], users["customer"], products, zones, pickups, slots, promo_codes)
    return products


async def seed_store_stocks(session: AsyncSession, products: list[Product]) -> None:
    pickup_id = await default_store_id(session)
    if pickup_id is None or not products:
        return
    assigned = set((await session.scalars(select(ProductStock.product_id).where(
        ProductStock.product_id.in_([product.id for product in products]),
    ))).all())
    for product in products:
        if product.id not in assigned:
            session.add(ProductStock(
                product_id=product.id, pickup_point_id=pickup_id,
                stock_quantity=product.stock_quantity, reserved_quantity=product.reserved_quantity,
                low_stock_threshold=product.low_stock_threshold, stock_updated_at=product.stock_updated_at,
            ))
    await session.flush()


async def seed() -> None:
    async with db_helper.session_factory() as session:
        async with session.begin():
            users = await seed_users(session)
            await seed_settings(session)
            placeholder = await seed_placeholder_image(session, users["admin"])
            categories, products = await seed_catalog(session, users["admin"])
            zone, pickup, slot = await seed_delivery(session, users["admin"])
            _, promo_code = await seed_marketing(session, users["admin"], categories, products)
            order = await seed_customer_flow(session, users, products, promo_code, zone, pickup, slot)
            await seed_payments_and_logs(session, users, order)
            bulk_products = await seed_bulk_data(session, users)
            await seed_store_stocks(session, [*products.values(), *bulk_products.values()])
            await apply_placeholder_image(session, placeholder)
    await db_helper.dispose()


if __name__ == "__main__":
    asyncio.run(seed())
    print(f"Database seeded. Demo password for all users: {PASSWORD}")
