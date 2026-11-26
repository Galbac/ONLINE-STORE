import asyncio
import json

from main import unhandled_exception_handler


def test_unhandled_exception_does_not_expose_internal_details():
    try:
        raise RuntimeError("database password=secret")
    except RuntimeError as exc:
        response = asyncio.run(unhandled_exception_handler(None, exc))

    assert response.status_code == 500
    assert json.loads(response.body) == {"detail": "Внутренняя ошибка сервера"}
