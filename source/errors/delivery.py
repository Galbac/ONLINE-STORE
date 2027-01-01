class StoreHoursChangedError(Exception):
    pass


class DeliveryDisabledError(Exception):
    pass


class DeliveryMinOrderAmountError(Exception):
    def __init__(self, *, min_amount=None, current_amount=None):
        super().__init__()
        self.min_amount = min_amount
        self.current_amount = current_amount


class DeliveryUnavailableError(Exception):
    pass


class DeliveryAddressNotFoundError(Exception):
    pass


class DeliveryAddressAccessDeniedError(Exception):
    pass


class PickupPointNotFoundError(Exception):
    pass


class PickupPointInactiveError(Exception):
    pass


class PickupDisabledError(Exception):
    pass


class DeliveryDateInPastError(Exception):
    pass


class DeliveryTimeSlotUnavailableError(Exception):
    pass


class InvalidFreeDeliveryThresholdError(ValueError):
    pass


class EmptyDeliverySettingsUpdateError(Exception):
    pass


class DeliveryZoneAlreadyExistsError(Exception):
    pass


class DeliveryZoneNotFoundError(Exception):
    pass


class EmptyDeliveryZoneUpdateError(Exception):
    pass


class DeliveryZoneActiveOrdersError(Exception):
    pass


class PickupPointAlreadyExistsError(Exception):
    pass


class PickupPointAdminNotFoundError(Exception):
    pass


class EmptyPickupPointUpdateError(Exception):
    pass


class PickupPointActiveOrdersError(Exception):
    pass
