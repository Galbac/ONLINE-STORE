import pytest
from pydantic import ValidationError

from source.db import models
from source.schemas.pydantic import admin_product,admin_staff,user,banner,promo_code,discount,order,legal_document,profile,notifications,admin_category,delivery


@pytest.mark.parametrize('schema,model', [
    (admin_product.AdminProductUpdateRequest,models.Product),
    (admin_category.AdminCategoryUpdateRequest,models.Category),
    (admin_staff.AdminStaffUpdateRequest,models.User),
    (user.UserMeUpdateRequest,models.User),(user.AdminUserUpdateRequest,models.User),
    (banner.BannerUpdateRequest,models.Banner),(promo_code.AdminPromoCodeUpdateRequest,models.PromoCode),
    (discount.AdminDiscountUpdateRequest,models.Discount),(order.AdminOrderUpdateRequest,models.Order),
    (legal_document.AdminLegalDocumentUpdateRequest,models.LegalDocument),
    (profile.AddressUpdateRequest,models.Address),
    (notifications.AdminNotificationSettingsUpdateRequest,models.NotificationSettings),
    (delivery.AdminDeliveryZoneUpdateRequest,models.DeliveryZone),
    (delivery.AdminPickupPointUpdateRequest,models.PickupPoint),
])
def test_patch_rejects_null_for_non_nullable_columns(schema,model):
    for name in schema.model_fields:
        if name not in model.__mapper__.columns or model.__mapper__.columns[name].nullable:
            continue
        with pytest.raises(ValidationError, match=name):
            schema.model_validate({name: None})
