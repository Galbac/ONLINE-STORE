from urllib.parse import urlsplit

from source.config.settings import settings


def validate_push_endpoint(endpoint: str) -> str:
    message = "Адрес подписки должен использовать HTTPS и разрешённый push-сервис"
    try:
        parsed = urlsplit(endpoint)
        hostname = parsed.hostname or ""
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or parsed.fragment
            or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in endpoint)
        ):
            raise ValueError(message)
        allowed = [host.strip().lower() for host in settings.web_push.allowed_endpoint_hosts.split(",") if host.strip()]
        if not any(
            hostname == host
            or (host.startswith("*.") and hostname.endswith(host[1:]))
            for host in allowed
        ):
            raise ValueError(message)
    except ValueError as error:
        raise ValueError(message) from error
    return endpoint
