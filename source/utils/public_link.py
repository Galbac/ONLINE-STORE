from urllib.parse import urlsplit


def validate_public_link(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in value) or "\\" in value:
        raise ValueError("Укажите ссылку без управляющих символов")
    try:
        parsed = urlsplit(value)
        _ = parsed.port
        if parsed.scheme:
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError
        elif parsed.netloc or value.startswith("//"):
            raise ValueError
    except ValueError as error:
        raise ValueError("Укажите путь внутри сайта или полную ссылку http:// или https://") from error
    return value
