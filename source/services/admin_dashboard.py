from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import case, desc, func, select
from sqlalchemy.orm import aliased

from source.config.settings import settings
from source.utils.date_range import validate_date_range
from source.db.models.banner import Banner
from source.db.models.category import Category
from source.db.models.delivery_zone import DeliveryZone
from source.db.models.choises.enum import UserRole
from source.db.models.discount import Discount
from source.db.models.feedback import Feedback, FeedbackReply
from source.db.models.notification import NotificationSettings
from source.db.models.loyalty import LoyaltyAccount, LoyaltyTransaction
from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.order_status_history import OrderStatusHistory
from source.db.models.product import Product
from source.db.models.product_review import ProductReview
from source.db.models.product_stock import ProductStock
from source.db.models.promo_code import PromoCode, PromoCodeUsage
from source.db.models.stock_alert import StockAlert
from source.db.models.upload import Upload
from source.db.models.user import User
from source.errors.auth import AdminAuthAccessDeniedError, InactiveUserError
from source.repositories.order import (
    ASSEMBLY_ORDER_STATUSES,
    CAPTURED_ORDER_PAYMENT_STATUSES,
    COURIER_ORDER_STATUSES,
    PROFILE_ORDER_STATUS_GROUPS,
    successful_refunds_by_order,
)
from source.repositories.upload import public_image_filters
from source.utils.order import get_order_status_label
from source.schemas.pydantic.admin_dashboard import (
    AdminAnalyticsResponse,
    AdminDashboardOrdersStats,
    AdminDashboardProductsStats,
    AdminDashboardResponse,
    AdminDashboardSalesStats,
    AdminDashboardUsersStats,
    AdminLowStockQueryParams,
    AdminLowStockResponse,
    AdminSalesQueryParams,
    AdminSalesResponse,
    AdminSalesSeriesItem,
    CategorySalesItem,
    CourierRatingItem,
    CustomerAnalytics,
    DeadStockItem,
    DeliverySplitItem,
    FinancialSummary,
    HourlySalesItem,
    InventorySummary,
    LoyaltyAnalyticsSummary,
    MarketBasketPairItem,
    OperationsAnalytics,
    PaymentSplitItem,
    PromoCodeAnalyticsItem,
    RfmSegmentationSummary,
    RetentionCohortItem,
    StatusFunnelItem,
    StockAlertProductItem,
    SubstitutionSplitItem,
    TopProductItem,
    ZoneSalesItem,
)
from source.services.admin_auth import STAFF_ROLES
from source.services.redis import RedisService
from source.utils.query_hash import build_query_hash


class AdminDashboardService:
    async def get_navigation_counts(self, *, session, user: User, permission_service) -> dict[str, int]:
        permissions = permission_service.get_user_permissions(role=user.role)
        counts = []
        store_id = getattr(user, "assigned_pickup_point_id", None)
        order_counts = []
        if "admin:orders:read" in permissions:
            order_counts.extend((
                func.count(Order.id).filter(Order.status == "new").label("orders"),
                func.coalesce(func.max(Order.id), 0).label("latest_order_id"),
            ))
        if "admin:orders:pick" in permissions:
            order_counts.append(func.count(Order.id).filter(Order.status.in_(ASSEMBLY_ORDER_STATUSES)).label("assembly"))
        if "admin:orders:deliver" in permissions:
            order_counts.append(func.count(Order.id).filter(
                Order.delivery_type == "delivery", Order.status.in_(COURIER_ORDER_STATUSES),
            ).label("courier"))
        if order_counts:
            orders = select(*order_counts)
            if store_id is not None:
                orders = orders.where(Order.fulfilling_store_id == store_id)
            counts.extend(orders.subquery().c)
        for key, model in (
            ("products", Product), ("categories", Category), ("promo_codes", PromoCode), ("discounts", Discount),
        ):
            if f"admin:{key}:read" in permissions:
                counts.append(select(func.count(model.id)).where(model.is_deleted.is_(False)).scalar_subquery().label(key))
        if "admin:settings:read" in permissions:
            counts.append(select(func.count(Banner.id)).scalar_subquery().label("banners"))
        if "admin:uploads:create" in permissions:
            images = select(func.count(Upload.id)).where(*public_image_filters())
            counts.append(images.scalar_subquery().label("uploads"))
        users = select(func.count(User.id)).where(User.is_deleted.is_(False))
        if "admin:users:read" in permissions:
            counts.append(users.where(User.role == UserRole.CUSTOMER).scalar_subquery().label("users"))
        if "admin:staff:read" in permissions:
            counts.append(users.where(User.role.in_(STAFF_ROLES)).scalar_subquery().label("staff"))
        if user.role in {UserRole.ADMIN, UserRole.MANAGER}:
            counts.append(select(func.count(ProductReview.id)).scalar_subquery().label("reviews"))
            tickets = select(func.count(Feedback.id)).where(Feedback.status == "new")
            latest_ticket = select(func.coalesce(func.max(Feedback.id), 0))
            replies = select(func.coalesce(func.max(FeedbackReply.id), 0)).where(FeedbackReply.from_support.is_(False))
            if store_id is not None:
                # Match the audience of staff push notifications.
                branch_orders = select(Order.id).where(Order.fulfilling_store_id == store_id)
                branch_ticket = Feedback.order_id.in_(branch_orders)
                tickets = tickets.where(branch_ticket)
                latest_ticket = latest_ticket.where(branch_ticket)
                replies = replies.where(FeedbackReply.feedback_id.in_(select(Feedback.id).where(branch_ticket)))
            counts.append(tickets.scalar_subquery().label("feedback"))
            counts.append(latest_ticket.scalar_subquery().label("latest_feedback_id"))
            counts.append(replies.scalar_subquery().label("latest_customer_reply_id"))
            volume = select(case(
                (NotificationSettings.admin_order_sound_enabled, NotificationSettings.admin_order_sound_volume),
                else_=0,
            )).order_by(NotificationSettings.id).limit(1)
            counts.append(func.coalesce(volume.scalar_subquery(), 1).label("alert_volume"))
        if not counts:
            return {}
        result = await session.execute(select(*counts))
        snapshot = dict(result.mappings().one())
        if "alert_volume" in snapshot:
            snapshot["alert_volume"] = round(snapshot["alert_volume"] * 100)
        return snapshot

    def _scope_summary(self, *, response: AdminDashboardResponse, permissions: list[str]) -> AdminDashboardResponse:
        can_read_sales = "admin:dashboard:sales:read" in permissions
        return response.model_copy(update={
            "orders": response.orders.model_copy(update={
                "assembly_count": response.orders.assembly_count if "admin:orders:pick" in permissions else None,
                "courier_count": response.orders.courier_count if "admin:orders:deliver" in permissions else None,
            }),
            "sales": response.sales if can_read_sales else None,
            "popular_products": response.popular_products if can_read_sales else [],
            "recent_orders": response.recent_orders if "admin:orders:read" in permissions else [],
        })

    async def get_summary(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        permission_service,
        order_repository,
        product_repository,
        user_repository,
        admin_dashboard_cache_service,
    ) -> AdminDashboardResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        permissions = permission_service.get_user_permissions(role=user.role)
        if "admin:dashboard:read" not in permissions:
            raise AdminAuthAccessDeniedError

        store_id = getattr(user, "assigned_pickup_point_id", None)
        scope = {"store_id": store_id} if store_id is not None else {}
        today = datetime.now(settings.tz).date()
        version = await admin_dashboard_cache_service.get_version(redis_service=redis_service, section="summary")
        if store_id is not None:
            version = f"{version}:store:{store_id}:address"
        cached_summary = await admin_dashboard_cache_service.get_summary(redis_service=redis_service, version=version)
        if cached_summary is not None and cached_summary.orders.business_date == today:
            return self._scope_summary(response=cached_summary, permissions=permissions)

        orders_stats = await order_repository.get_dashboard_stats(session=session, **scope)
        low_stock_count = await product_repository.count_low_stock(session=session)
        total_active_products = await product_repository.count_total_active(session=session)
        users_count = await user_repository.count_customers(session=session)
        recent_orders = await order_repository.get_dashboard_recent_orders(session=session, limit=5, **scope)
        popular_products = await product_repository.get_dashboard_popular_products(session=session, limit=5)

        response = AdminDashboardResponse(
            orders=AdminDashboardOrdersStats(
                business_date=getattr(orders_stats, "business_date", today),
                store_id=store_id,
                store_address=getattr(orders_stats, "store_address", None),
                today_count=orders_stats.today_count,
                new_count=orders_stats.new_count,
                paid_today_count=orders_stats.paid_today_count,
                assembly_count=getattr(orders_stats, "assembly_count", None),
                courier_count=getattr(orders_stats, "courier_count", None),
            ),
            sales=AdminDashboardSalesStats(
                today_amount=orders_stats.sales_today_amount,
                currency=settings.payments.currency,
            ),
            products=AdminDashboardProductsStats(
                low_stock_count=low_stock_count,
                total_active=total_active_products,
            ),
            users=AdminDashboardUsersStats(total=users_count),
            recent_orders=recent_orders,
            popular_products=popular_products,
        )
        await admin_dashboard_cache_service.set_summary(
            redis_service=redis_service,
            response=response,
            ttl_seconds=settings.admin_dashboard.cache_ttl_seconds,
            version=version,
        )
        return self._scope_summary(response=response, permissions=permissions)

    async def get_sales(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        query: AdminSalesQueryParams,
        permission_service,
        order_repository,
        admin_dashboard_cache_service,
    ) -> AdminSalesResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:dashboard:sales:read" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

        store_id = getattr(user, "assigned_pickup_point_id", None)
        scope = {"store_id": store_id} if store_id is not None else {}
        query_hash = build_query_hash({**query.model_dump(), **scope})
        version = await admin_dashboard_cache_service.get_version(redis_service=redis_service, section="sales")
        cached_sales = await admin_dashboard_cache_service.get_sales(
            redis_service=redis_service,
            query_hash=query_hash,
            version=version,
        )
        if cached_sales is not None:
            return cached_sales

        response = await order_repository.get_sales_stats(session=session, query=query, **scope)
        await admin_dashboard_cache_service.set_sales(
            redis_service=redis_service,
            query_hash=query_hash,
            response=response,
            ttl_seconds=settings.admin_dashboard.sales_cache_ttl_seconds,
            version=version,
        )
        return response

    async def get_low_stock_products(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        query: AdminLowStockQueryParams,
        permission_service,
        product_repository,
        admin_dashboard_cache_service,
    ) -> AdminLowStockResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        if "admin:products:read" not in permission_service.get_user_permissions(role=user.role):
            raise AdminAuthAccessDeniedError

        query_hash = build_query_hash(query.model_dump())
        version = await admin_dashboard_cache_service.get_version(redis_service=redis_service, section="low_stock")
        cached_low_stock = await admin_dashboard_cache_service.get_low_stock(
            redis_service=redis_service,
            query_hash=query_hash,
            version=version,
        )
        if cached_low_stock is not None:
            return cached_low_stock

        items = await product_repository.get_low_stock(session=session, query=query)
        total = await product_repository.count_low_stock(session=session, category_id=query.category_id)
        response = AdminLowStockResponse(
            items=items,
            total=total,
            limit=query.limit,
            offset=query.offset,
        )
        await admin_dashboard_cache_service.set_low_stock(
            redis_service=redis_service,
            query_hash=query_hash,
            response=response,
            ttl_seconds=settings.admin_dashboard.low_stock_cache_ttl_seconds,
            version=version,
        )
        return response

    async def get_full_analytics(
        self,
        *,
        session,
        redis_service: RedisService,
        user,
        permission_service,
        period: str = "week",
        date_from: date | None = None,
        date_to: date | None = None,
    ) -> AdminAnalyticsResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        permissions = permission_service.get_user_permissions(role=user.role)
        if not {"admin:dashboard:read", "admin:dashboard:sales:read"}.issubset(permissions):
            raise AdminAuthAccessDeniedError

        store_id = getattr(user, "assigned_pickup_point_id", None)
        order_scope = Order.fulfilling_store_id == store_id if store_id is not None else True
        buyer_ids = select(Order.user_id).where(order_scope)
        customer_scope = User.id.in_(buyer_ids) if store_id is not None else True
        today = datetime.now(settings.tz).date()
        if period == "today":
            actual_from = today
            actual_to = today
        elif period == "yesterday":
            actual_from = today - timedelta(days=1)
            actual_to = today - timedelta(days=1)
        elif period == "week":
            actual_from = today - timedelta(days=6)
            actual_to = today
        elif period == "month":
            actual_from = today - timedelta(days=29)
            actual_to = today
        elif period == "year":
            actual_from = today - timedelta(days=364)
            actual_to = today
        elif period == "all":
            first_order_res = await session.execute(select(func.min(Order.created_date)).where(
                order_scope, Order.created_date <= datetime.combine(today, time.max, tzinfo=settings.tz),
            ))
            first_order_date = first_order_res.scalar()
            actual_from = first_order_date.astimezone(settings.tz).date() if first_order_date else today
            actual_to = today
        elif period == "custom":
            actual_from = date_from or (today - timedelta(days=29))
            actual_to = date_to or today
        else:
            actual_from = today - timedelta(days=6)
            actual_to = today

        validate_date_range(date_from=actual_from, date_to=actual_to)
        datetime_from = datetime.combine(actual_from, time.min, tzinfo=settings.tz)
        datetime_to = datetime.combine(actual_to, time.max, tzinfo=settings.tz)

        # 1. Orders within period
        orders_stmt = select(Order).where(order_scope, Order.created_date.between(datetime_from, datetime_to))
        orders_res = await session.execute(orders_stmt)
        orders = list(orders_res.scalars().all())

        # Financial metrics
        captured_statuses = CAPTURED_ORDER_PAYMENT_STATUSES
        retained_statuses = ("paid", "partial_refunded")
        cancelled_statuses = PROFILE_ORDER_STATUS_GROUPS["cancelled"]
        completed_statuses = PROFILE_ORDER_STATUS_GROUPS["completed"]
        paid_orders = [o for o in orders if o.payment_status in captured_statuses]
        gmv = sum((o.final_price for o in orders), Decimal("0.00"))

        # Списания и возвраты относим к периоду создания заказа, включая возврат за недовес.
        refunds_by_order = successful_refunds_by_order()
        gross_amount = func.coalesce(refunds_by_order.c.captured_amount, Order.final_price)
        net_amount = gross_amount - func.coalesce(refunds_by_order.c.refund_amount, 0)
        gross_by_order = {o.id: o.final_price for o in paid_orders}
        order_refunds: dict[int, Decimal] = {}
        if orders:
            refunds_res = await session.execute(
                select(refunds_by_order).where(refunds_by_order.c.order_id.in_([o.id for o in orders])),
            )
            for order_id, amount, captured in refunds_res.all():
                order_refunds[order_id] = Decimal(str(amount))
                if captured is not None and order_id in gross_by_order:
                    gross_by_order[order_id] = Decimal(str(captured))
        total_revenue = sum(gross_by_order.values(), Decimal("0.00"))
        refunds_amount = sum(order_refunds.values(), Decimal("0.00"))
        net_revenue = total_revenue - refunds_amount
        net_by_order = {
            o.id: gross_by_order.get(o.id, Decimal("0.00")) - order_refunds.get(o.id, Decimal("0.00"))
            for o in orders
        }

        orders_count = len(orders)
        paid_orders_count = len(paid_orders)
        average_order_value = (
            (total_revenue / paid_orders_count).quantize(Decimal("0.01"))
            if paid_orders_count > 0
            else Decimal("0.00")
        )

        deliv_paid = [o for o in paid_orders if o.delivery_type == "delivery"]
        pickup_paid = [o for o in paid_orders if o.delivery_type == "pickup"]
        aov_delivery = (
            (sum((gross_by_order[o.id] for o in deliv_paid), Decimal("0.00")) / len(deliv_paid)).quantize(
                Decimal("0.01")
            )
            if deliv_paid
            else Decimal("0.00")
        )
        aov_pickup = (
            (sum((gross_by_order[o.id] for o in pickup_paid), Decimal("0.00")) / len(pickup_paid)).quantize(
                Decimal("0.01")
            )
            if pickup_paid
            else Decimal("0.00")
        )

        total_discount = sum((o.discount_amount for o in paid_orders), Decimal("0.00"))
        total_promo_discount = sum((o.promo_discount_amount for o in paid_orders), Decimal("0.00"))
        undiscounted_subtotal = sum((o.subtotal for o in paid_orders), Decimal("0.00"))
        promo_depth_percent = (
            round(float((total_discount + total_promo_discount) / undiscounted_subtotal * 100), 1)
            if undiscounted_subtotal > 0
            else 0.0
        )

        # Payment breakdown
        payment_labels = {
            "sbp": "СБП (в 1 клик)",
            "online": "Банковская карта",
            "card": "Банковская карта",
            "cash": "Наличные",
            "on_delivery": "При получении",
        }
        pm_counts: dict[str, int] = {}
        pm_amounts: dict[str, Decimal] = {}
        for o in paid_orders:
            m = o.payment_method or "other"
            pm_counts[m] = pm_counts.get(m, 0) + 1
            pm_amounts[m] = pm_amounts.get(m, Decimal("0.00")) + gross_by_order[o.id]

        acquiring_saved_amount = None

        financial = FinancialSummary(
            total_revenue=total_revenue,
            gmv=gmv,
            net_revenue=net_revenue,
            refunds_amount=refunds_amount,
            orders_count=orders_count,
            paid_orders_count=paid_orders_count,
            average_order_value=average_order_value,
            aov_delivery=aov_delivery,
            aov_pickup=aov_pickup,
            total_discount=total_discount,
            total_promo_discount=total_promo_discount,
            promo_depth_percent=promo_depth_percent,
            acquiring_saved_amount=acquiring_saved_amount,
            currency=settings.payments.currency,
        )

        payment_breakdown = [
            PaymentSplitItem(
                method=m,
                label=payment_labels.get(m, m.capitalize()),
                count=pm_counts[m],
                amount=pm_amounts[m],
                share_percent=round(float(pm_amounts[m] / total_revenue * 100) if total_revenue else 0, 1),
            )
            for m in pm_counts
        ]

        # Delivery breakdown
        delivery_labels = {
            "delivery": "Курьерская доставка",
            "pickup": "Самовывоз",
        }
        dt_counts: dict[str, int] = {}
        dt_amounts: dict[str, Decimal] = {}
        for o in orders:
            t = o.delivery_type or "delivery"
            dt_counts[t] = dt_counts.get(t, 0) + 1
            dt_amounts[t] = dt_amounts.get(t, Decimal("0.00")) + o.final_price

        delivery_breakdown = [
            DeliverySplitItem(
                type=t,
                label=delivery_labels.get(t, t.capitalize()),
                count=dt_counts[t],
                amount=dt_amounts[t],
                share_percent=round((dt_counts[t] / orders_count * 100) if orders_count else 0, 1),
            )
            for t in dt_counts
        ]

        # Status funnel
        status_labels = {
            "new": "Новый",
            "created": "Создан",
            "pending_payment": "Ожидает оплаты",
            "awaiting_confirmation": "Ожидает подтверждения",
            "confirmed": "Подтвержден",
            "assembly": "В сборке",
            "assembling": "Собирается",
            "assembled": "Собран",
            "ready_for_pickup": "Готов к выдаче",
            "delivering": "В доставке",
            "delivered": "Доставлен",
            "completed": "Выполнен",
            "cancelled": "Отменен",
        }
        st_counts: dict[str, int] = {}
        for o in orders:
            s = o.status or "new"
            st_counts[s] = st_counts.get(s, 0) + 1

        status_funnel = [
            StatusFunnelItem(
                status=s,
                label=status_labels.get(s) or get_order_status_label(s),
                count=st_counts[s],
                share_percent=round((st_counts[s] / orders_count * 100) if orders_count else 0, 1),
            )
            for s in st_counts
        ]

        # Hourly distribution
        hour_counts = {h: 0 for h in range(24)}
        hour_amounts = {h: Decimal("0.00") for h in range(24)}
        for o in orders:
            h = o.created_date.astimezone(settings.tz).hour
            hour_counts[h] += 1
            hour_amounts[h] += net_by_order[o.id]

        hourly_distribution = [
            HourlySalesItem(
                hour=h,
                orders_count=hour_counts[h],
                amount=hour_amounts[h],
            )
            for h in range(24)
        ]

        # Sales timeline (by day)
        days_diff = (actual_to - actual_from).days
        timeline_group_by = "month" if days_diff > 90 else "day"
        if timeline_group_by == "month":
            keys = []
            cursor = actual_from.replace(day=1)
            while cursor <= actual_to:
                keys.append(cursor)
                if cursor.year == actual_to.year and cursor.month == actual_to.month:
                    break
                cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
        else:
            keys = [actual_from + timedelta(days=day) for day in range(days_diff + 1)]
        daily_amounts = {key: Decimal("0.00") for key in keys}
        daily_counts = {key: 0 for key in keys}

        for o in orders:
            d = o.created_date.astimezone(settings.tz).date()
            if timeline_group_by == "month":
                d = d.replace(day=1)
            if d in daily_amounts:
                daily_counts[d] += 1
                daily_amounts[d] += net_by_order[o.id]

        sales_timeline = [
            AdminSalesSeriesItem(
                date=d,
                amount=daily_amounts[d],
                orders_count=daily_counts[d],
            )
            for d in sorted(daily_amounts.keys())
        ]

        # Top products & Category sales
        order_ids = [o.id for o in paid_orders if o.status not in cancelled_statuses]
        top_products = []
        category_sales = []
        all_product_sales = Decimal("0.00")
        if order_ids:
            product_sales_res = await session.execute(select(
                func.coalesce(func.sum(OrderItem.final_price), 0).label("product_sales_total"),
            ).where(OrderItem.order_id.in_(order_ids)))
            all_product_sales = Decimal(str(product_sales_res.scalar() or 0))
            # Top products
            top_prod_stmt = (
                select(
                    OrderItem.product_id,
                    Product.name.label("product_name"),
                    OrderItem.unit,
                    Product.unit.label("stock_unit"),
                    func.sum(OrderItem.quantity).label("sold_qty"),
                    func.sum(OrderItem.final_price).label("sales_val"),
                    Product.stock_quantity,
                    Category.name.label("category_name"),
                )
                .join(Product, Product.id == OrderItem.product_id, isouter=True)
                .join(Category, Category.id == Product.category_id, isouter=True)
                .where(OrderItem.order_id.in_(order_ids))
                .group_by(
                    OrderItem.product_id,
                    Product.name,
                    OrderItem.unit,
                    Product.unit,
                    Product.stock_quantity,
                    Category.name,
                )
                .order_by(desc("sales_val"), OrderItem.product_id, OrderItem.unit)
                .limit(10)
            )
            top_prod_res = await session.execute(top_prod_stmt)
            for row in top_prod_res.all():
                top_products.append(
                    TopProductItem(
                        id=row.product_id,
                        name=row.product_name,
                        category_name=row.category_name,
                        sold_quantity=row.sold_qty or Decimal("0"),
                        total_sales=row.sales_val or Decimal("0.00"),
                        current_stock=row.stock_quantity or Decimal("0"),
                        unit=row.unit or "шт",
                        stock_unit=row.stock_unit,
                    )
                )

            # Category sales
            cat_stmt = (
                select(
                    Category.id,
                    Category.name,
                    func.count(func.distinct(OrderItem.order_id)).label("items_cnt"),
                    func.sum(OrderItem.final_price).label("cat_sales"),
                )
                .select_from(OrderItem)
                .join(Product, Product.id == OrderItem.product_id)
                .outerjoin(Category, Category.id == Product.category_id)
                .where(OrderItem.order_id.in_(order_ids))
                .group_by(Category.id, Category.name)
                .order_by(desc("cat_sales"))
            )
            cat_res = await session.execute(cat_stmt)
            rows = cat_res.all()
            total_cat_sales = sum((r.cat_sales for r in rows), Decimal("0.00"))
            for r in rows:
                cat_amount = r.cat_sales or Decimal("0.00")
                share = (
                    round(float(cat_amount / total_cat_sales * 100), 1)
                    if total_cat_sales > 0
                    else 0.0
                )
                category_sales.append(
                    CategorySalesItem(
                        category_id=r.id,
                        category_name=r.name or "Без категории",
                        orders_count=r.items_cnt or 0,
                        total_amount=cat_amount,
                        share_percent=share,
                    )
                )

        # Inventory and turnover must refer to the same stores as sales.
        inventory_scope = [Product.is_deleted.is_(False)]
        quantity, threshold, price = Product.stock_quantity, Product.low_stock_threshold, Product.price
        if store_id is not None:
            inventory_scope.extend([ProductStock.product_id == Product.id, ProductStock.pickup_point_id == store_id])
            quantity, threshold = ProductStock.stock_quantity, ProductStock.low_stock_threshold
            price = func.coalesce(ProductStock.price, Product.price).label("price")
        total_prods_res = await session.execute(
            select(func.count(Product.id)).where(*inventory_scope)
        )
        total_products = total_prods_res.scalar() or 0

        oos_res = await session.execute(
            select(func.count(Product.id)).where(
                *inventory_scope, quantity <= 0
            )
        )
        out_of_stock_count = oos_res.scalar() or 0

        low_stock_res = await session.execute(
            select(func.count(Product.id)).where(
                *inventory_scope,
                quantity > 0,
                quantity <= threshold,
            )
        )
        low_stock_count = low_stock_res.scalar() or 0

        stock_val_res = await session.execute(
            select(func.coalesce(func.sum(quantity * price), 0)).where(
                *inventory_scope
            )
        )
        total_stock_value = Decimal(str(stock_val_res.scalar() or 0)).quantize(Decimal("0.01"))

        alerts_res = await session.execute(
            select(func.count(StockAlert.id)).select_from(StockAlert).join(
                Product, Product.id == StockAlert.product_id,
            ).where(StockAlert.is_notified.is_(False), Product.is_deleted.is_(False))
        )
        active_stock_alerts = alerts_res.scalar() or 0

        daily_sales = total_revenue / Decimal(str(max(days_diff + 1, 1)))
        turnover_days = int(total_stock_value / daily_sales) if daily_sales > 0 else None
        estimated_lost_revenue = None

        top_stock_alerts = []
        alerts_list_stmt = (
            select(Product.id, Product.name, func.count(StockAlert.id).label("waiting_cnt"))
            .join(StockAlert, StockAlert.product_id == Product.id)
            .where(StockAlert.is_notified.is_(False), Product.is_deleted.is_(False))
            .group_by(Product.id, Product.name)
            .order_by(desc("waiting_cnt"))
            .limit(5)
        )
        alerts_list_res = await session.execute(alerts_list_stmt)
        for r in alerts_list_res.all():
            top_stock_alerts.append(
                StockAlertProductItem(
                    product_id=r.id,
                    product_name=r.name,
                    waiting_users_count=r.waiting_cnt,
                )
            )

        inventory = InventorySummary(
            total_products=total_products,
            out_of_stock_count=out_of_stock_count,
            low_stock_count=low_stock_count,
            total_stock_value=total_stock_value,
            active_stock_alerts=active_stock_alerts,
            estimated_lost_revenue=estimated_lost_revenue,
            turnover_days=max(turnover_days, 1) if turnover_days is not None else None,
            top_stock_alerts=top_stock_alerts,
        )

        # Historical LTV includes anonymized buyers. Only the directory count excludes deleted accounts.
        customers_res = await session.execute(
            select(func.count(User.id), func.count(User.id).filter(User.is_deleted.is_(False)))
            .where(customer_scope, User.role == "customer")
        )
        historical_customers, total_customers = customers_res.one()

        period_buyers = {o.user_id for o in orders if o.payment_status in retained_statuses and o.status not in cancelled_statuses}
        repeat_res = await session.execute(
            select(Order.user_id, func.count(Order.id).label("user_orders"))
            .where(order_scope, Order.payment_status.in_(retained_statuses), Order.status.not_in(cancelled_statuses),
                   Order.user_id.in_(period_buyers), Order.created_date <= datetime_to)
            .group_by(Order.user_id)
            .having(func.count(Order.id) >= 2)
        )
        repeat_customers = len(repeat_res.all())

        users_with_orders = len(period_buyers)
        repeat_rate = (
            round((repeat_customers / users_with_orders * 100), 1) if users_with_orders else 0.0
        )

        lifetime_res = await session.execute(
            select(func.coalesce(func.sum(net_amount), 0)).select_from(Order)
            .join(User, User.id == Order.user_id)
            .outerjoin(refunds_by_order, refunds_by_order.c.order_id == Order.id)
            .where(order_scope, Order.payment_status.in_(captured_statuses), User.role == "customer"),
        )
        lifetime_revenue = Decimal(str(lifetime_res.scalar() or 0))
        average_ltv = (
            (lifetime_revenue / Decimal(historical_customers)).quantize(Decimal("0.01"))
            if historical_customers
            else Decimal("0.00")
        )
        new_customers_res = await session.execute(select(func.count(User.id)).where(
            customer_scope, User.role == "customer", User.is_deleted.is_(False),
            User.created_date.between(datetime_from, datetime_to),
        ))
        customers = CustomerAnalytics(
            total_customers=total_customers,
            new_customers=int(new_customers_res.scalar() or 0),
            period_buyers=users_with_orders,
            repeat_customers=repeat_customers,
            repeat_purchase_rate=repeat_rate,
            avg_items_per_order=round(sum(o.items_count or 0 for o in orders) / orders_count, 1) if orders_count else 0.0,
            average_ltv=average_ltv,
        )

        # Operations metrics
        cancelled_orders = sum(1 for o in orders if o.status in cancelled_statuses)
        cancel_rate = round((cancelled_orders / orders_count * 100), 1) if orders_count else 0.0

        reviews_res = await session.execute(select(
            func.avg(ProductReview.rating), func.count(ProductReview.id),
        ).where(
            ProductReview.is_approved.is_(True),
            ProductReview.created_date.between(datetime_from, datetime_to),
        ))
        csat_avg, total_revs = reviews_res.one()

        history_by_order = {}
        if order_ids:
            history_res = await session.execute(select(OrderStatusHistory).where(
                OrderStatusHistory.order_id.in_(order_ids),
            ).order_by(OrderStatusHistory.created_date))
            for history in history_res.scalars().all():
                history_by_order.setdefault(history.order_id, {}).setdefault(history.status, history.created_date)
        durations = {"picking": [], "transit": [], "lifecycle": []}
        for order in paid_orders:
            if order.status not in completed_statuses:
                continue
            events = history_by_order.get(order.id, {})
            finished = events.get("delivered") or events.get("completed") or events.get("done")
            for key, start, end in [
                ("picking", events.get("assembling"), events.get("assembled") or events.get("ready_for_pickup")),
                ("transit", events.get("delivering") or events.get("in_delivery"), finished),
                ("lifecycle", order.created_date, finished),
            ]:
                if start is not None and end is not None and end >= start:
                    durations[key].append((end - start).total_seconds() / 60)
        def average_minutes(key):
            values = durations[key]
            return round(sum(values) / len(values)) if values else None

        courier_res = await session.execute(select(
            User.id, User.name, func.count(func.distinct(OrderStatusHistory.order_id)).label("delivered_count"),
        ).select_from(OrderStatusHistory).join(User, User.id == OrderStatusHistory.changed_by).join(
            Order, Order.id == OrderStatusHistory.order_id,
        ).where(
            order_scope, User.role == "courier", Order.status.in_(completed_statuses),
            OrderStatusHistory.status == "delivered",
            OrderStatusHistory.created_date.between(datetime_from, datetime_to),
        ).group_by(User.id, User.name).order_by(desc("delivered_count")).limit(5))
        top_couriers = [CourierRatingItem(
            id=row.id, name=row.name, delivered_orders_count=row.delivered_count,
        ) for row in courier_res.all()]
        operations = OperationsAnalytics(
            picking_minutes=average_minutes("picking"),
            transit_minutes=average_minutes("transit"),
            total_lifecycle_minutes=average_minutes("lifecycle"),
            cancel_rate_percent=cancel_rate,
            csat_score=round(float(csat_avg), 1) if csat_avg is not None else None,
            total_reviews_count=int(total_revs or 0),
            top_couriers=top_couriers,
        )

        # ABC and XYZ Analysis on Top Products
        cum_sales = Decimal("0.00")
        for p in top_products:
            pct = (cum_sales / all_product_sales * 100) if all_product_sales > 0 else 100
            if pct < 80:
                p.abc_group = "A"
            elif pct < 95:
                p.abc_group = "B"
            else:
                p.abc_group = "C"
            cum_sales += p.total_sales


        # Zone sales
        zone_sales = []
        zone_stmt = (
            select(
                DeliveryZone.id,
                DeliveryZone.name,
                func.count(Order.id).label("zone_orders"),
                func.coalesce(func.sum(gross_amount), 0).label("zone_amount"),
            )
            .select_from(Order)
            .join(DeliveryZone, DeliveryZone.id == Order.delivery_zone_id)
            .outerjoin(refunds_by_order, refunds_by_order.c.order_id == Order.id)
            .where(
                order_scope, Order.created_date.between(datetime_from, datetime_to),
                Order.delivery_type == "delivery",
                Order.payment_status.in_(captured_statuses),
                Order.status.not_in(cancelled_statuses),
            )
            .group_by(DeliveryZone.id, DeliveryZone.name)
            .order_by(desc("zone_amount"))
        )
        zone_res = await session.execute(zone_stmt)
        zone_rows = zone_res.all()
        total_zone_amount = sum((r.zone_amount for r in zone_rows), Decimal("0.00"))
        for r in zone_rows:
            share = (
                round(float(r.zone_amount / total_zone_amount * 100), 1)
                if total_zone_amount > 0
                else 0.0
            )
            zone_sales.append(
                ZoneSalesItem(
                    zone_id=r.id,
                    zone_name=r.name,
                    orders_count=r.zone_orders,
                    total_amount=Decimal(str(r.zone_amount)),
                    share_percent=share,
                )
            )

        # Promo Codes usage
        promo_codes = []
        promo_stmt = (
            select(
                PromoCode.code,
                PromoCode.name,
                func.count(PromoCodeUsage.id).label("uses_cnt"),
                func.coalesce(func.sum(Order.promo_discount_amount), 0).label("tot_discount"),
            )
            .join(PromoCode, PromoCode.id == PromoCodeUsage.promo_code_id)
            .join(Order, Order.id == PromoCodeUsage.order_id, isouter=True)
            .where(
                order_scope, PromoCodeUsage.created_date.between(datetime_from, datetime_to),
                PromoCodeUsage.status != "cancelled", Order.payment_status.in_(captured_statuses), Order.status.not_in(cancelled_statuses),
            )
            .group_by(PromoCode.code, PromoCode.name)
            .order_by(desc("uses_cnt"))
            .limit(10)
        )
        promo_res = await session.execute(promo_stmt)
        for r in promo_res.all():
            promo_codes.append(
                PromoCodeAnalyticsItem(
                    code=r.code,
                    name=r.name,
                    uses_count=r.uses_cnt,
                    total_discount=Decimal(str(r.tot_discount)),
                )
            )

        # Loyalty summary
        loyalty_stmt = select(
            func.coalesce(
                func.sum(LoyaltyTransaction.amount).filter(
                    LoyaltyTransaction.transaction_type == "accrual"
                ),
                0,
            ),
            func.coalesce(
                func.sum(func.abs(LoyaltyTransaction.amount)).filter(
                    LoyaltyTransaction.transaction_type == "write_off"
                ),
                0,
            ),
        ).where(LoyaltyTransaction.created_date.between(datetime_from, datetime_to))
        if store_id is not None:
            loyalty_stmt = loyalty_stmt.where(LoyaltyTransaction.order_id.in_(select(Order.id).where(order_scope)))
        loyalty_res = await session.execute(loyalty_stmt)
        accrued, spent = loyalty_res.one()

        accounts_cnt_res = await session.execute(select(func.count(LoyaltyAccount.id)).where(
            LoyaltyAccount.user_id.in_(buyer_ids) if store_id is not None else True,
        ))
        active_accounts = accounts_cnt_res.scalar() or 0

        spent_for_orders_res = await session.execute(select(func.coalesce(func.sum(
            LoyaltyTransaction.amount,
        ), 0).label("spent_for_orders")).where(
            LoyaltyTransaction.order_id.in_([order.id for order in paid_orders]),
            LoyaltyTransaction.transaction_type.in_(("write_off", "refund")),
        ))
        retained_points = Decimal(max(-int(spent_for_orders_res.scalar() or 0), 0))
        net_paid_value = net_revenue + retained_points
        points_share = round(float(retained_points / net_paid_value * 100), 1) if net_paid_value > 0 else 0.0

        loyalty_summary = LoyaltyAnalyticsSummary(
            total_points_accrued=int(accrued or 0),
            total_points_spent=int(spent or 0),
            active_accounts_count=int(active_accounts or 0),
            points_payment_share_percent=points_share,
        )

        # Dead stock (unsold available products)
        dead_stock = []
        dead_stmt = (
            select(Product.id, Product.name, quantity, price, Product.unit)
            .where(
                *inventory_scope,
                Product.is_available.is_(True),
                quantity > 0,
                Product.id.not_in(select(OrderItem.product_id).where(OrderItem.order_id.in_(order_ids))) if order_ids else True,
            )
            .order_by(desc(quantity * price))
            .limit(5)
        )
        dead_res = await session.execute(dead_stmt)
        for r in dead_res.all():
            dead_stock.append(
                DeadStockItem(
                    id=r.id,
                    name=r.name,
                    stock_quantity=r.stock_quantity,
                    price=r.price,
                    stock_value=(r.stock_quantity * r.price).quantize(Decimal("0.01")),
                    unit=r.unit,
                )
            )

        # Substitution policy breakdown
        sub_labels = {
            "call": "Позвонить мне",
            "replace": "Заменить на свежий",
            "remove": "Убрать из заказа",
        }
        sub_counts: dict[str, int] = {}
        for o in orders:
            sp = getattr(o, "substitution_policy", "call") or "call"
            sub_counts[sp] = sub_counts.get(sp, 0) + 1

        substitution_split = [
            SubstitutionSplitItem(
                policy=sp,
                label=sub_labels.get(sp, sp),
                count=sub_counts[sp],
                share_percent=round((sub_counts[sp] / orders_count * 100), 1)
                if orders_count
                else 0.0,
            )
            for sp in sub_counts
        ]

        # Market Basket Pairs (Frequent item co-occurrences)
        market_basket = []
        if order_ids:
            other_item = aliased(OrderItem)
            other_product = aliased(Product)
            pairs = await session.execute(
                select(
                    Product.name,
                    other_product.name,
                    func.count(func.distinct(OrderItem.order_id)).label("frequency"),
                )
                .select_from(OrderItem)
                .join(other_item, (other_item.order_id == OrderItem.order_id) & (other_item.product_id > OrderItem.product_id))
                .join(Product, Product.id == OrderItem.product_id)
                .join(other_product, other_product.id == other_item.product_id)
                .where(OrderItem.order_id.in_(order_ids))
                .group_by(Product.id, Product.name, other_product.id, other_product.name)
                .order_by(desc("frequency"), Product.id, other_product.id)
                .limit(5)
            )
            for name_a, name_b, freq in pairs:
                pa, pb = sorted((name_a, name_b))
                market_basket.append(
                    MarketBasketPairItem(
                        product_a=pa,
                        product_b=pb,
                        frequency=freq,
                    )
                )

        # RFM Customer Segmentation
        rfm_segments = RfmSegmentationSummary()
        user_orders_stmt = select(
            Order.user_id,
            func.count(Order.id).label("cnt"),
            func.sum(net_amount).label("spent"),
            func.max(Order.created_date).label("last_order"),
        ).select_from(Order).outerjoin(refunds_by_order, refunds_by_order.c.order_id == Order.id).where(
            order_scope, Order.payment_status.in_(retained_statuses), Order.status.not_in(cancelled_statuses), Order.created_date <= datetime_to,
        ).group_by(Order.user_id)
        user_orders_res = await session.execute(user_orders_stmt)
        try:
            twenty_one_days_ago = datetime_to - timedelta(days=21)
        except OverflowError:
            twenty_one_days_ago = datetime.min.replace(tzinfo=UTC)

        for _uid, cnt, spent, last_order in user_orders_res.all():
            spent_dec = Decimal(str(spent or 0))
            if spent_dec >= 10000 or (cnt or 0) >= 5:
                rfm_segments.vip_count += 1
            elif (cnt or 0) >= 2:
                rfm_segments.regular_count += 1
            else:
                rfm_segments.newbies_count += 1

            if last_order:
                lo_aware = (
                    last_order
                    if last_order.tzinfo is not None
                    else last_order.replace(tzinfo=settings.tz)
                )
                if lo_aware < twenty_one_days_ago:
                    rfm_segments.at_risk_count += 1

        purchase_months_res = await session.execute(select(
            Order.user_id,
            func.date_trunc("month", func.timezone("Europe/Moscow", Order.created_date)).label("purchase_month"),
        ).where(
            order_scope, Order.payment_status.in_(retained_statuses), Order.status.not_in(cancelled_statuses), Order.created_date <= datetime_to,
        ).distinct())
        user_months = {}
        for user_id, purchase_month in purchase_months_res.all():
            user_months.setdefault(user_id, set()).add(purchase_month.date())
        cohorts = {}
        for user_id, months in user_months.items():
            cohorts.setdefault(min(months), []).append(user_id)
        retention_cohorts = []
        report_month = actual_to.replace(day=1)
        for month in sorted(cohorts)[-4:]:
            users = cohorts[month]
            rates = {}
            for offset in range(1, 4):
                absolute_month = month.year * 12 + month.month - 1 + offset
                target_month = date(absolute_month // 12, absolute_month % 12 + 1, 1)
                rates[f"m{offset}"] = (
                    round(sum(target_month in user_months[user_id] for user_id in users) / len(users) * 100, 1)
                    if target_month <= report_month else None
                )
            retention_cohorts.append(RetentionCohortItem(
                cohort_name=month.strftime("%m.%Y"), users_count=len(users), m0=100, **rates,
            ))

        return AdminAnalyticsResponse(
            date_from=actual_from,
            date_to=actual_to,
            period=period,
            financial=financial,
            payment_breakdown=payment_breakdown,
            delivery_breakdown=delivery_breakdown,
            status_funnel=status_funnel,
            category_sales=category_sales,
            top_products=top_products,
            dead_stock=dead_stock,
            zone_sales=zone_sales,
            promo_codes=promo_codes,
            loyalty=loyalty_summary,
            operations=operations,
            market_basket=market_basket,
            rfm_segments=rfm_segments,
            retention_cohorts=retention_cohorts,
            substitution_split=substitution_split,
            hourly_distribution=hourly_distribution,
            customers=customers,
            inventory=inventory,
            sales_timeline=sales_timeline,
            sales_timeline_group_by=timeline_group_by,
        )
