class CalculatedAmountLimitError(Exception):
    pass


class UserPhoneAlreadyExistsError(Exception):
    pass


class UserEmailAlreadyExistsError(Exception):
    pass


class InvalidCredentialsError(Exception):
    pass


class AdminAuthAccessDeniedError(Exception):
    pass


class AdminAuthRateLimitExceededError(Exception):
    pass


class InactiveUserError(Exception):
    pass


class RefreshTokenNotFoundError(Exception):
    pass


class RefreshTokenAlreadyRevokedError(Exception):
    pass


class InvalidRefreshTokenError(Exception):
    pass


class InvalidRefreshTokenTypeError(Exception):
    pass


class RefreshTokenExpiredError(Exception):
    pass


class RefreshTokenRateLimitExceededError(Exception):
    pass


class RefreshTokenUserNotFoundError(Exception):
    pass


class PasswordResetRateLimitExceededError(Exception):
    pass


class InvalidPasswordResetTokenError(Exception):
    pass


class PasswordResetUserNotFoundError(Exception):
    pass


class NewPasswordSameAsOldError(Exception):
    pass


class InvalidCurrentPasswordError(Exception):
    pass


class ChangePasswordRateLimitExceededError(Exception):
    pass


class CurrentUserNotFoundError(Exception):
    pass


class AdminCurrentUserNotFoundError(Exception):
    pass


class AdminUserNotFoundError(Exception):
    pass


class AdminUserAlreadyBlockedError(Exception):
    pass


class AdminUserNotBlockedError(Exception):
    pass


class AdminStaffInvalidRoleError(Exception):
    pass


class AdminStaffNotFoundError(Exception):
    pass


class EmptyAdminStaffUpdateError(Exception):
    pass


class LastActiveAdminDeactivationError(Exception):
    pass


class AdminStaffSelfDeleteError(Exception):
    pass


class LastActiveAdminDeleteError(Exception):
    pass


class AdminStaffSelfRoleChangeError(Exception):
    pass


class LastActiveAdminRoleChangeError(Exception):
    pass


class AdminRoleNotFoundError(Exception):
    pass


class EmptyUserProfileUpdateError(Exception):
    pass


class UserDeleteConfirmationRequiredError(Exception):
    pass


class ActiveOrdersExistError(Exception):
    pass


class UserAddressesLimitExceededError(Exception):
    pass


class AddressNotFoundError(Exception):
    pass


class AddressAccessDeniedError(Exception):
    pass


class AddressActiveOrderExistsError(Exception):
    pass


class OrderNotFoundError(Exception):
    pass


class OrderAccessDeniedError(Exception):
    pass


class OrderPrintFormatError(Exception):
    pass


class OrderItemsNotFoundError(Exception):
    pass


class RepeatOrderUnavailableError(Exception):
    pass


class CartProductNotFoundError(Exception):
    pass


class CartProductUnavailableError(Exception):
    pass


from decimal import Decimal


class CartInsufficientStockError(Exception):
    def __init__(
        self,
        message: str = "Недостаточно товара на складе",
        available_quantity: Decimal | None = None,
        requested_quantity: Decimal | None = None,
        unit: str | None = None,
        product_name: str | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.available_quantity = available_quantity
        self.requested_quantity = requested_quantity
        self.unit = unit
        self.product_name = product_name


class CartPieceQuantityMustBeIntegerError(Exception):
    pass


class CartQuantityStepError(Exception):
    pass


class CartQuantityBelowMinimumError(Exception):
    pass


class CartItemNotFoundError(Exception):
    pass


class CartItemAccessDeniedError(Exception):
    pass


class CartEmptyError(Exception):
    pass


class CartPromoCodeNotFoundError(Exception):
    pass


class CartPromoCodeInactiveError(Exception):
    pass


class CartPromoCodeExpiredError(Exception):
    pass


class CartPromoCodeLimitExceededError(Exception):
    def __init__(self, *, personal: bool = False) -> None:
        super().__init__(
            "Лимит применений для вашего аккаунта исчерпан." if personal else "Лимит применений промокода исчерпан."
        )


class CartPromoCodeAlreadyAppliedError(Exception):
    pass


class CartPromoCodeMinAmountError(Exception):
    pass


class CartPromoCodeNotApplicableError(Exception):
    pass


class OrderCartNotFoundError(Exception):
    pass


class OrderAddressRequiredError(Exception):
    pass


class OrderPickupPointRequiredError(Exception):
    pass


class OrderAddressNotFoundError(Exception):
    pass


class OrderAddressAccessDeniedError(Exception):
    pass


class OrderPickupPointNotFoundError(Exception):
    pass


class OrderPickupPointInactiveError(Exception):
    pass


class OrderUnavailableItemsError(Exception):
    def __init__(self, items: list) -> None:
        self.items = items


class OrderDeliveryPriceChangedError(Exception):
    pass


class OrderCartItemsChangedError(Exception):
    pass


class OrderPriceChangedError(Exception):
    pass


class OrderPromoCodeInvalidError(Exception):
    pass


class OrderAlreadyCancelledError(Exception):
    pass


class OrderCompletedCancellationError(Exception):
    pass


class OrderCancellationNotAllowedError(Exception):
    pass


class OneCIntegrationDisabledError(Exception):
    pass


class OrderAlreadySyncedError(Exception):
    pass


class OneCSyncError(Exception):
    pass


class OneCIntegrationDisabledError(Exception):
    pass


class OneCSyncAlreadyRunningError(Exception):
    pass


class OrderPaidCancellationRequiresManagerError(Exception):
    pass


class OrderActivePaymentCancellationError(Exception):
    pass


class OrderPaymentMethodNotOnlineError(Exception):
    pass


class OrderMaintenanceError(Exception):
    pass


class OrderPaymentMethodUnavailableError(Exception):
    pass


class OrderLoyaltyProgramDisabledError(Exception):
    pass


class OrderLoyaltyBalanceChangedError(Exception):
    def __init__(self, available_points: int):
        self.available_points = available_points
        super().__init__("Изменилось количество доступных бонусов")


class OrderAlreadyPaidError(Exception):
    pass


class OrderPaymentStatusNotAllowedError(Exception):
    pass


class OrderInvalidStatusError(Exception):
    pass


class OrderStatusTransitionError(Exception):
    pass


class EmptyOrderUpdateError(Exception):
    pass


class OrderFieldNotEditableError(Exception):
    pass


class OrderUpdateNotAllowedError(Exception):
    pass


class OrderConfirmNotAllowedError(Exception):
    def __init__(self, current_status: str | None = None) -> None:
        super().__init__(current_status)
        self.current_status = current_status


class PaymentProviderCreateError(Exception):
    pass


class PaymentNotFoundError(Exception):
    pass


class PaymentAccessDeniedError(Exception):
    pass


class PaymentConfirmationNotSupportedError(Exception):
    pass


class PaymentConfirmationStatusNotAllowedError(Exception):
    pass


class PaymentConfirmationAmountMismatchError(Exception):
    pass


class PaymentAlreadyConfirmedError(Exception):
    pass


class PaymentProviderConfirmError(Exception):
    pass


class InvalidPaymentWebhookSignatureError(Exception):
    pass


class InvalidPaymentWebhookPayloadError(Exception):
    pass


class PaymentCancellationStatusNotAllowedError(Exception):
    pass


class PaymentAlreadyPaidError(Exception):
    pass


class PaymentProviderCancelError(Exception):
    pass


class RefundAccessDeniedError(Exception):
    pass


class PaymentNotPaidError(Exception):
    pass


class InvalidRefundAmountError(Exception):
    pass


class RefundAmountExceedsAvailableError(Exception):
    pass


class PaymentProviderRefundError(Exception):
    pass


class RegisterOtpRateLimitError(Exception):
    pass


class RegisterOtpInvalidError(Exception):
    pass


class RegisterOtpExpiredError(Exception):
    pass


class RegisterOtpMaxAttemptsError(Exception):
    pass


class RegisterEmailRequiredError(Exception):
    pass


class PhoneVerificationRequiredError(Exception):
    pass


class PhoneOtpRateLimitError(Exception):
    pass


class PhoneOtpInvalidError(Exception):
    pass


class PhoneOtpExpiredError(Exception):
    pass


class PhoneNumberRejectedError(Exception):
    pass


class PhoneVerificationUnavailableError(Exception):
    pass
