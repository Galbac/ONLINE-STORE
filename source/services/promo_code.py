from datetime import datetime
from decimal import Decimal

from source.config.settings import settings
from source.errors.auth import (
    CartPromoCodeAlreadyAppliedError,
    CartPromoCodeExpiredError,
    CartPromoCodeInactiveError,
    CartPromoCodeLimitExceededError,
    CartPromoCodeMinAmountError,
    CartPromoCodeNotApplicableError,
    CartPromoCodeNotFoundError,
)
from source.schemas.pydantic.promo_code import AppCoupon, AppCouponPage, PromoCodeCheckRequest, PromoCodeCheckResponse
from source.utils.promo_code import calculate_promo_discount, promo_minimum_message


class PromoCodeService:
    async def list_app_coupons(self, *, session, promo_code_repository, user_id: int,
                               used: bool, page: int, limit: int, coupon_id: int | None = None) -> AppCouponPage:
        coupons, total = await promo_code_repository.app_coupons(
            session=session, user_id=user_id, used=used, page=page, limit=limit, coupon_id=coupon_id,
        )
        restrictions = []
        for promo in coupons:
            products = {link.product_id for link in promo.product_links}
            categories = {link.category_id for link in promo.category_links}
            if promo.applicable_product_id:
                products.add(promo.applicable_product_id)
            if promo.applicable_category_id:
                categories.add(promo.applicable_category_id)
            restrictions.append((promo, products, categories))
        product_names, category_names = await promo_code_repository.coupon_names(
            session=session,
            product_ids={i for _, ids, _ in restrictions for i in ids},
            category_ids={i for _, _, ids in restrictions for i in ids},
        )
        items = [
            AppCoupon(
                code=promo.code, name=promo.name, description=promo.description,
                discount_type=promo.discount_type, discount_value=promo.discount_value,
                min_order_amount=promo.min_order_amount, max_discount_amount=promo.max_discount_amount,
                ends_at=promo.ends_at, allow_discounted_products=promo.allow_discounted_products,
                products=[product_names.get(i, "Товар недоступен") for i in sorted(products)],
                categories=[category_names.get(i, "Категория недоступна") for i in sorted(categories)],
            )
            for promo, products, categories in restrictions
        ]
        return AppCouponPage(items=items, total=total, page=page, limit=limit, pages=(total + limit - 1) // limit)

    async def check_promo_code(
        self,
        *,
        session,
        promo_code_repository,
        promo_code_usage_repository,
        user_id: int | None,
        data: PromoCodeCheckRequest,
    ) -> PromoCodeCheckResponse:
        promo_code = await promo_code_repository.get_by_code(session=session, code=data.code)
        if promo_code is None:
            raise CartPromoCodeNotFoundError

        now = datetime.now(settings.tz)
        if getattr(promo_code, "is_deleted", False) or not promo_code.is_active or (promo_code.starts_at is not None and promo_code.starts_at > now):
            raise CartPromoCodeInactiveError
        if promo_code.ends_at is not None and promo_code.ends_at <= now:
            raise CartPromoCodeExpiredError

        total_usage_count = await promo_code_usage_repository.count_by_code(session=session, promo_code_id=promo_code.id)
        if promo_code.usage_limit is not None and total_usage_count >= promo_code.usage_limit:
            raise CartPromoCodeLimitExceededError
        if user_id is not None and promo_code.per_user_usage_limit is not None:
            user_usage_count = await promo_code_usage_repository.count_by_user_and_code(
                session=session,
                user_id=user_id,
                promo_code_id=promo_code.id,
            )
            if user_usage_count >= promo_code.per_user_usage_limit:
                raise CartPromoCodeLimitExceededError(personal=True)

        if (
            data.cart_total is not None
            and promo_code.min_order_amount is not None
            and data.cart_total < promo_code.min_order_amount
        ):
            return PromoCodeCheckResponse(
                valid=False,
                code=promo_code.code,
                min_order_amount=promo_code.min_order_amount,
                amount_left=promo_code.min_order_amount - data.cart_total,
                message=promo_minimum_message(promo_code.min_order_amount, data.cart_total),
            )

        return PromoCodeCheckResponse(
            valid=True,
            code=promo_code.code,
            discount_type=promo_code.discount_type,
            discount_value=promo_code.discount_value,
            discount_amount=self.calculate_preview_discount(promo_code=promo_code, cart_total=data.cart_total),
            min_order_amount=promo_code.min_order_amount,
            message="Промокод доступен",
        )

    def calculate_preview_discount(self, *, promo_code, cart_total: Decimal | None) -> Decimal | None:
        if cart_total is None:
            return None
        return calculate_promo_discount(
            discount_type=promo_code.discount_type,
            discount_value=promo_code.discount_value,
            amount=cart_total,
            max_discount_amount=getattr(promo_code, "max_discount_amount", None),
        )

    def validate_for_cart(
        self,
        **kwargs,
    ) -> None:
        return self.validate_promo_code(**kwargs)

    def validate_promo_code(
        self,
        *,
        promo_code,
        cart,
        cart_items: list,
        products_by_id: dict,
        subtotal: Decimal,
        discount_amount: Decimal = Decimal("0"),
        total_usage_count: int,
        user_usage_count: int,
    ) -> None:
        now = datetime.now(settings.tz)
        if cart.promo_code_id == promo_code.id:
            raise CartPromoCodeAlreadyAppliedError
        if getattr(promo_code, "is_deleted", False) or not promo_code.is_active or (promo_code.starts_at is not None and promo_code.starts_at > now):
            raise CartPromoCodeInactiveError
        if promo_code.ends_at is not None and promo_code.ends_at <= now:
            raise CartPromoCodeExpiredError
        if promo_code.usage_limit is not None and total_usage_count >= promo_code.usage_limit:
            raise CartPromoCodeLimitExceededError
        if promo_code.per_user_usage_limit is not None and user_usage_count >= promo_code.per_user_usage_limit:
            raise CartPromoCodeLimitExceededError(personal=True)
        if promo_code.min_order_amount is not None and subtotal < promo_code.min_order_amount:
            raise CartPromoCodeMinAmountError(promo_minimum_message(promo_code.min_order_amount, subtotal))
        product_ids = {link.product_id for link in getattr(promo_code, "product_links", [])}
        category_ids = {link.category_id for link in getattr(promo_code, "category_links", [])}
        if promo_code.applicable_product_id is not None:
            product_ids.add(promo_code.applicable_product_id)
        if promo_code.applicable_category_id is not None:
            category_ids.add(promo_code.applicable_category_id)
        if product_ids and not any(
            item.product_id in product_ids
            for item in cart_items
        ):
            raise CartPromoCodeNotApplicableError
        if category_ids and not any(
            products_by_id.get(item.product_id) is not None
            and products_by_id[item.product_id].category_id in category_ids
            for item in cart_items
        ):
            raise CartPromoCodeNotApplicableError
        if not promo_code.allow_discounted_products and (discount_amount > 0 or any(
            products_by_id.get(item.product_id) is not None
            and products_by_id[item.product_id].old_price is not None
            and products_by_id[item.product_id].old_price > products_by_id[item.product_id].price
            for item in cart_items
        )):
            raise CartPromoCodeNotApplicableError

    def calculate_discount(self, *, promo_code, amount: Decimal) -> Decimal:
        return calculate_promo_discount(
            discount_type=promo_code.discount_type,
            discount_value=promo_code.discount_value,
            amount=amount,
            max_discount_amount=getattr(promo_code, "max_discount_amount", None),
        )

    def validate_for_order(
        self,
        *,
        promo_code,
        cart,
        cart_items: list,
        products_by_id: dict,
        subtotal: Decimal,
        discount_amount: Decimal = Decimal("0"),
        total_usage_count: int,
        user_usage_count: int,
    ) -> None:
        now = datetime.now(settings.tz)
        if getattr(promo_code, "is_deleted", False) or not promo_code.is_active or (promo_code.starts_at is not None and promo_code.starts_at > now):
            raise CartPromoCodeInactiveError
        if promo_code.ends_at is not None and promo_code.ends_at <= now:
            raise CartPromoCodeExpiredError
        if promo_code.usage_limit is not None and total_usage_count >= promo_code.usage_limit:
            raise CartPromoCodeLimitExceededError
        if promo_code.per_user_usage_limit is not None and user_usage_count >= promo_code.per_user_usage_limit:
            raise CartPromoCodeLimitExceededError(personal=True)
        if promo_code.min_order_amount is not None and subtotal < promo_code.min_order_amount:
            raise CartPromoCodeMinAmountError(promo_minimum_message(promo_code.min_order_amount, subtotal))
        product_ids = {link.product_id for link in getattr(promo_code, "product_links", [])}
        category_ids = {link.category_id for link in getattr(promo_code, "category_links", [])}
        if promo_code.applicable_product_id is not None:
            product_ids.add(promo_code.applicable_product_id)
        if promo_code.applicable_category_id is not None:
            category_ids.add(promo_code.applicable_category_id)
        if product_ids and not any(
            item.product_id in product_ids
            for item in cart_items
        ):
            raise CartPromoCodeNotApplicableError
        if category_ids and not any(
            products_by_id.get(item.product_id) is not None
            and products_by_id[item.product_id].category_id in category_ids
            for item in cart_items
        ):
            raise CartPromoCodeNotApplicableError
        if not promo_code.allow_discounted_products and (discount_amount > 0 or any(
            products_by_id.get(item.product_id) is not None
            and products_by_id[item.product_id].old_price is not None
            and products_by_id[item.product_id].old_price > products_by_id[item.product_id].price
            for item in cart_items
        )):
            raise CartPromoCodeNotApplicableError

    async def reserve_usage(
        self,
        *,
        promo_code_usage_repository,
        session,
        promo_code_id: int,
        user_id: int,
        order_id: int | None = None,
    ):
        return await promo_code_usage_repository.create(
            session=session,
            promo_code_id=promo_code_id,
            user_id=user_id,
            order_id=order_id,
            status="reserved",
        )

    async def cancel_usage(self, *, promo_code_usage_repository, session, order_id: int) -> None:
        await promo_code_usage_repository.cancel_by_order_id(session=session, order_id=order_id)
