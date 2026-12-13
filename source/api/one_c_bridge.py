import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from secrets import compare_digest
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException

from source.schemas.pydantic.one_c import (
    OneCOrderPayloadResponse, OneCPriceImportRequest, OneCProductImportRequest, OneCStockImportRequest,
)
from source.schemas.pydantic.one_c_bridge import (
    OneCAvailabilityRequest, OneCAvailabilityResponse, OneCBridgeOrderResponse, OneCBridgeSettings,
)
from source.services.one_c_bridge import OneCBridgeConflict, OneCBridgeError, OneCBridgeReadOnly, OneCBridgeService
from source.services.one_c_com import connect_one_c


def create_one_c_bridge_app(config: OneCBridgeSettings | None = None, *, gateway_factory=None) -> FastAPI:
    config = config or OneCBridgeSettings()
    gateway_factory = gateway_factory or connect_one_c

    @asynccontextmanager
    async def lifespan(app):
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="one-c-com") as executor:
            app.state.com_executor = executor
            yield

    app = FastAPI(title="GroceryStore — обмен с 1С", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def authorize(authorization: Annotated[str | None, Header()] = None):
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not compare_digest(
            token.encode(), config.token.get_secret_value().encode(),
        ):
            raise HTTPException(401, "Неверный токен обмена", headers={"WWW-Authenticate": "Bearer"})

    async def call(method, *args):
        if method == "sync_order" and not config.writes_enabled:
            raise HTTPException(503, "Запись заказов в 1С отключена")
        def execute():
            with gateway_factory(config) as gateway:
                service = OneCBridgeService(config, gateway)
                return getattr(service, method)(*args)

        try:
            return await asyncio.get_running_loop().run_in_executor(app.state.com_executor, execute)
        except OneCBridgeReadOnly as error:
            raise HTTPException(503, str(error)) from error
        except OneCBridgeConflict as error:
            raise HTTPException(409, str(error)) from error
        except OneCBridgeError as error:
            raise HTTPException(503, str(error)) from error
        except Exception:
            # COM diagnostics can contain connection strings and customer data.
            raise HTTPException(503, "Ошибка выполнения операции в 1С; требуется проверка на тестовой базе") from None

    auth = [Depends(authorize)]

    @app.get("/health", dependencies=auth)
    async def health() -> dict:
        return await call("health")

    @app.get("/products", dependencies=auth)
    async def products(full_sync: bool = False) -> OneCProductImportRequest:
        return await call("products")

    @app.get("/prices", dependencies=auth)
    async def prices(full_sync: bool = False) -> OneCPriceImportRequest:
        return await call("prices")

    @app.get("/stocks", dependencies=auth)
    async def stocks(full_sync: bool = False) -> OneCStockImportRequest:
        return await call("stocks")

    @app.post("/availability", dependencies=auth)
    async def availability(body: OneCAvailabilityRequest) -> OneCAvailabilityResponse:
        return await call("availability", body)

    @app.post("/orders", dependencies=auth)
    async def orders(body: OneCOrderPayloadResponse) -> OneCBridgeOrderResponse:
        return await call("sync_order", body)

    return app
