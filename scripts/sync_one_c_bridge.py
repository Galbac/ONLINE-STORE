"""Exchange worker. No network calls until explicitly started with --apply."""

import argparse
import json
import os
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from source.schemas.pydantic.one_c import OneCPriceImportRequest, OneCProductImportRequest, OneCStockImportRequest


class ExchangeClient:
    def __init__(self, url, token):
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
            raise ValueError("Нужен HTTP(S) URL без встроенного пароля")
        if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("За пределами localhost требуется HTTPS")
        if not token:
            raise ValueError("Не задан токен обмена")
        self.url, self.token = url.rstrip("/"), token

    def request(self, path, payload=None):
        request = Request(
            self.url + path, method="GET" if payload is None else "POST",
            data=None if payload is None else json.dumps(payload, ensure_ascii=False).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        with urlopen(request, timeout=60) as response:
            return json.load(response)


def sync_orders(backend, bridge):
    seen = set()
    for suffix in ("", "&status=error"):
        pending = backend.request("/orders/pending?limit=200" + suffix)
        for order in pending["items"]:
            if order["id"] in seen:
                continue
            seen.add(order["id"])
            version = {"source_updated_at": order["updated_at"]} if order.get("updated_at") else {}
            try:
                result = bridge.request("/orders", order)
                if not result.get("external_1c_id") or result.get("status") not in {"reserved", "cancelled"}:
                    raise ValueError("1С не подтвердила результат")
                expected = "cancelled" if order["status"] == "cancelled" or order["sync_status"] == "pending_cancel" else "reserved"
                if result["status"] != expected:
                    raise ValueError("1С подтвердила другую операцию")
            except Exception:
                backend.request(f'/orders/{order["id"]}/sync-error', {
                    "error": "1С не подтвердила обработку заказа", "error_code": "ONE_C_BRIDGE_ERROR",
                    **version,
                })
                continue
            # A failed acknowledgement is retried next cycle using the same external order key.
            backend.request(f'/orders/{order["id"]}/mark-synced', {
                "external_1c_id": result["external_1c_id"], "message": result["status"],
                **version,
            })


def sync_catalog(backend, bridge, *, batch_size=500):
    models = {"products": OneCProductImportRequest, "prices": OneCPriceImportRequest, "stocks": OneCStockImportRequest}
    # Validate all three responses before changing any site data.
    snapshots = {name: model.model_validate(bridge.request("/" + name)).model_dump(mode="json") for name, model in models.items()}
    for name, snapshot in snapshots.items():
        for offset in range(0, len(snapshot["items"]), batch_size):
            result = backend.request("/" + name, {"items": snapshot["items"][offset:offset + batch_size]})
            if result.get("errors"):
                raise ValueError(f"Сайт отклонил часть данных: {name}; проверьте журнал интеграции")


def main():
    parser = argparse.ArgumentParser(description="Обмен между HTTP-адаптером 1С и GroceryStore")
    parser.add_argument("--apply", action="store_true", help="Разрешить запись на сайт и передачу заказов в адаптер")
    parser.add_argument("--loop", action="store_true", help="Повторять обмен каждые 15 секунд")
    args = parser.parse_args()
    if not args.apply:
        parser.exit(message="Обмен не запущен. Для записи нужен --apply. Настройки берутся из переменных окружения.\n")
    bridge = ExchangeClient(os.environ.get("ONE_C_WORKER_BRIDGE_URL", "http://127.0.0.1:8010"), os.environ.get("ONE_C_BRIDGE_TOKEN", ""))
    backend = ExchangeClient(os.environ["ONE_C_WORKER_BACKEND_URL"], os.environ.get("ONE_C_API_TOKEN", ""))
    next_catalog = 0
    while True:
        try:
            sync_orders(backend, bridge)
            if time.monotonic() >= next_catalog:
                sync_catalog(backend, bridge)
                next_catalog = time.monotonic() + 60
            print("Цикл обмена завершён", flush=True)
        except Exception as error:
            # Do not print exception text: HTTP/COM libraries may include secrets or personal data.
            print(f"Ошибка обмена ({type(error).__name__}); проверьте журнал интеграции", flush=True)
            if not args.loop:
                raise SystemExit(1) from None
        if not args.loop:
            return
        time.sleep(15)


if __name__ == "__main__":
    main()
