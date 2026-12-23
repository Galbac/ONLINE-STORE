import re
from typing import Any
from pydantic import ValidationError

FIELD_NAMES_RU: dict[str, str] = {
    "app_store_url": "«Ссылка на App Store»",
    "google_play_url": "«Ссылка на Google Play»",
    "mobile_home": "«Мобильное приложение»",
    "cart_shelf": "«Рекомендации в корзине с товарами»",
    "account_tiles": "«Кнопки профиля»",
    "support_topics": "«Темы обращений»",
    "empty_cart_shelf": "«Рекомендации в пустой корзине»",
    "cart_shelf_title": "«Заголовок в корзине с товарами»",
    "empty_cart_shelf_title": "«Заголовок в пустой корзине»",
    "shelf_limit": "«Товаров на полке»",
    "story_seconds": "«Длительность истории в секундах»",
    "collections_title": "«Заголовок подборок»",
    "popular_title": "«Заголовок популярных товаров»",
    "discounts_title": "«Заголовок товаров со скидкой»",
    "order_amount": "«Сумма заказа»",
    "min_order_amount": "«Минимальная сумма заказа»",
    "base_delivery_price": "«Базовая стоимость доставки»",
    "delivery_price": "«Стоимость доставки»",
    "free_delivery_from": "«Порог бесплатной доставки»",
    "quantity": "«Количество»",
    "price": "«Цена»",
    "old_price": "«Старая цена»",
    "quantity_step": "«Шаг количества»",
    "min_quantity": "«Минимальное количество»",
    "stock_quantity": "«Остаток»",
    "low_stock_threshold": "«Порог низкого остатка»",
    "category_id": "«Категория»",
    "parent_id": "«Родительская категория»",
    "sort_order": "«Порядок сортировки»",
    "name": "«Название»",
    "unit": "«Единица измерения»",
    "product_type": "«Тип товара»",
    "slug": "«Адрес страницы»",
    "barcode": "«Штрихкод»",
    "sku": "«Артикул»",
    "inn": "«ИНН»",
    "ogrn": "«ОГРН или ОГРНИП»",
    "legal_name": "«ИП или организация»",
    "registration_verification_methods": "«Подтверждение регистрации»",
    "verification_method": "«Способ подтверждения»",
    "challenge_id": "«Запрос подтверждения»",
    "phone_verification_method": "«Подтверждение телефона»",
    "description": "«Описание»",
    "title": "«Заголовок»",
    "discount_type": "«Тип скидки»",
    "discount_value": "«Величина скидки»",
    "starts_at": "«Начало»",
    "ends_at": "«Окончание»",
    "usage_limit": "«Лимит использований»",
    "per_user_usage_limit": "«Лимит на пользователя»",
    "max_discount_amount": "«Максимальная скидка»",
    "address": "«Адрес»",
    "default_city": "«Город по умолчанию»",
    "amount": "«Сумма»",
    "working_hours": "«Часы работы»",
    "latitude": "«Широта»",
    "longitude": "«Долгота»",
    "otp_code": "«Код подтверждения»",
    "new_password": "«Новый пароль»",
    "old_password": "«Текущий пароль»",
    "comment": "«Комментарий»",
    "free_from_amount": "«Порог бесплатной доставки»",
    "is_active": "«Активность»",
    "is_available": "«Доступность»",
    "role": "«Роль»",
    "schedule": "«График работы»",
    "email_from": "«Почта отправителя»",
    "admin_order_sound_volume": "«Громкость сигнала»",
    "currency": "«Валюта»",
    "cart_total": "«Сумма корзины»",
    "address_id": "«Адрес доставки»",
    "pickup_point_id": "«Пункт выдачи»",
    "city": "«Город»",
    "street": "«Улица»",
    "house": "«Номер дома»",
    "apartment": "«Квартира»",
    "delivery_type": "«Тип доставки»",
    "phone": "«Номер телефона»",
    "email": "«Электронная почта»",
    "login": "«Почта или номер телефона»",
    "password": "«Пароль»",
    "code": "«Код подтверждения»",
    "full_name": "«ФИО»",
    "first_name": "«Имя»",
    "last_name": "«Фамилия»",
    "shop_name": "«Название магазина»",
    "new_password_confirm": "«Повтор нового пароля»",
    "password_confirm": "«Повтор пароля»",
    "is_deleted": "«Удалён»",
    "open_time": "«Время открытия»",
    "close_time": "«Время закрытия»",
    "delivery_title": "«Название доставки»",
    "delivery_description": "«Описание доставки»",
    "pickup_title": "«Название самовывоза»",
    "pickup_description": "«Описание самовывоза»",
    "pickup_price": "«Стоимость самовывоза»",
    "telegram_admin_chat_id": "«Номер чата Telegram»",
    "email_sender_name": "«Имя отправителя»",
    "privacy_policy_url": "«Политика конфиденциальности»",
    "user_agreement_url": "«Публичная оферта»",
    "personal_data_consent_url": "«Согласие на обработку данных»",
    "customer_name": "«Имя покупателя»",
    "customer_phone": "«Телефон покупателя»",
    "customer_email": "«Почта покупателя»",
    "product_id": "«Товар»",
    "category_ids": "«Категории»",
    "product_ids": "«Товары»",
    "promo_code": "«Промокод»",
    "image_url": "«Изображение»",
    "link_url": "«Ссылка»",
    "payment_method": "«Способ оплаты»",
    "content_html": "«Текст документа»",
}


def format_validation_error_message(msg: str) -> str:
    """Локализует сообщения валидации Pydantic на понятный русский язык."""
    if not msg:
        return "Неверные входные данные"

    if msg.startswith("Value error, "):
        return msg[len("Value error, "):]

    msg_lower = msg.lower()

    # Email
    if "value is not a valid email address" in msg_lower or "the part after the @-sign is not valid" in msg_lower:
        if "after the @-sign" in msg_lower or "domain" in msg_lower:
            return "проверьте домен после символа @ (например, example.com)"
        if "before the @-sign" in msg_lower:
            return "проверьте имя перед символом @"
        if "@-sign" in msg_lower or "at-sign" in msg_lower:
            return "отсутствует или некорректен символ @"
        return "некорректный адрес электронной почты"

    # Required fields
    if "field required" in msg_lower:
        return "обязательно для заполнения"

    # Type errors
    if "input should be a valid integer" in msg_lower:
        return "должно быть целым числом"
    if "input should be a valid number" in msg_lower or "input should be a valid decimal" in msg_lower:
        return "должно быть числом"
    if "input should be a finite number" in msg_lower:
        return "должно быть конечным числом"
    if "input should be a valid boolean" in msg_lower:
        return "должно быть логическим (да/нет)"
    if "input should be a valid string" in msg_lower:
        return "должно быть строкой"
    if "input should be a valid url" in msg_lower or "url" in msg_lower and "not valid" in msg_lower:
        return "некорректный URL-адрес"

    # Extra inputs
    if "extra inputs are not permitted" in msg_lower:
        return "переданы непредусмотренные поля"

    # Length constraints
    at_least_match = re.search(r"string should have at least (\d+) characters?", msg_lower)
    if at_least_match:
        return f"минимальная длина: {at_least_match.group(1)} симв."

    at_most_match = re.search(r"string should have at most (\d+) characters?", msg_lower)
    if at_most_match:
        return f"максимальная длина: {at_most_match.group(1)} симв."

    decimal_match = re.match(r"decimal input should have no more than (\d+) (.+)", msg_lower)
    if decimal_match:
        limit, constraint = decimal_match.groups()
        if constraint.startswith("decimal place"):
            return f"не более {limit} знаков после запятой"
        if constraint.endswith("before the decimal point"):
            return f"не более {limit} цифр до запятой"
        if constraint.endswith("in total"):
            return f"не более {limit} цифр всего"

    greater_match = re.search(r"input should be greater than (or equal to )?([-\d.]+)", msg_lower)
    if greater_match:
        relation = "больше или равно" if greater_match.group(1) else "больше"
        return f"должно быть {relation} {greater_match.group(2)}"

    less_match = re.search(r"input should be less than (or equal to )?([-\d.]+)", msg_lower)
    if less_match:
        relation = "меньше или равно" if less_match.group(1) else "меньше"
        return f"должно быть {relation} {less_match.group(2)}"

    return msg


def format_pydantic_validation_error(error: ValidationError) -> str:
    """Извлекает первую ошибку из ValidationError и возвращает понятное локализованное сообщение с указанием поля."""
    if not error.errors():
        return "Неверные входные данные"
    first = error.errors()[0]
    raw_msg = first.get("msg", "")

    # Пользовательские ошибки из валидаторов Pydantic уже содержат целевой текст
    if raw_msg.startswith("Value error, "):
        return raw_msg[len("Value error, "):]

    formatted = format_validation_error_message(raw_msg)
    loc = [str(x) for x in first.get("loc", ()) if x != "__root__"]
    if loc:
        field_key = loc[-1]
        field_title = FIELD_NAMES_RU.get(field_key, "формы")
        if "обязательно для заполнения" in formatted:
            return f"Поле {field_title} обязательно для заполнения"
        return f"Поле {field_title}: {formatted}"

    return formatted


def validate_no_null_characters(value: Any) -> None:
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if "\x00" in item:
                raise ValueError("Текстовые параметры не должны содержать нулевой символ")
            try:
                item.encode("utf-8")
            except UnicodeEncodeError as error:
                raise ValueError("Текстовые параметры содержат некорректные символы Unicode") from error
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
