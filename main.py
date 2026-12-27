import asyncio
import mimetypes
from contextlib import asynccontextmanager, suppress

from dishka.integrations import fastapi as fastapi_integration
from fastapi import FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from source.api.api_v1.views.realtime import router as realtime_router
from source.services.realtime import RealtimeHub
from source.api.routers.http import router as http_router
from source.config.logging import setup_app_logging, setup_uvicorn_logging
from source.config.settings import settings
from source.db.db_helper import db_helper
from source.ioc import setup_di


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        settings.media.root.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    app.state.realtime = RealtimeHub()
    live_task = asyncio.create_task(app.state.realtime.run())
    stop_event = asyncio.Event()
    delivery_tasks = []
    if settings.app.environment in ("prod", "production"):
        from source.services.address_monitor import run_monitor
        delivery_tasks.append(asyncio.create_task(run_monitor(stop_event, db_helper.session_factory)))
    from source.services.web_push import WebPushService
    if settings.fcm.project_id or WebPushService.is_configured():
        from source.services.mobile_push import run_push_delivery
        delivery_tasks.append(asyncio.create_task(run_push_delivery(stop_event, db_helper.session_factory)))
    if settings.stock_alert_delivery.enabled and (settings.email_notifications.enabled or settings.sms.enabled):
        from source.services.stock_alert_delivery import run_stock_alert_delivery
        delivery_tasks.append(asyncio.create_task(run_stock_alert_delivery(stop_event=stop_event, session_factory=db_helper.session_factory)))
    try:
        yield
    finally:
        stop_event.set()
        live_task.cancel()
        with suppress(asyncio.CancelledError):
            await live_task
        for delivery_task in delivery_tasks:
            try:
                await asyncio.wait_for(delivery_task, timeout=15)
            except TimeoutError:
                delivery_task.cancel()
                with suppress(asyncio.CancelledError):
                    await delivery_task
        await db_helper.dispose()
        await app.state.dishka_container.close()


class StorefrontCompression(GZipMiddleware):
    paths = frozenset(
        f"{settings.api.prefix}/{path}" for path in (
            "mobile/home", "settings", "delivery/pickup-points", "categories", "products", "banners",
        )
    )

    async def __call__(self, scope, receive, send):
        if scope.get("method") == "GET" and scope["path"] in self.paths:
            await super().__call__(scope, receive, send)
        else:
            await self.app(scope, receive, send)


class CachedStaticFiles(StaticFiles):
    def is_not_modified(self, response_headers, request_headers) -> bool:
        return super().is_not_modified(response_headers, request_headers)

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def create_app() -> FastAPI:
    mimetypes.add_type("image/webp", ".webp")
    if getattr(settings.app, "sentry_dsn", None):
        try:
            import sentry_sdk
            sentry_sdk.init(
                dsn=settings.app.sentry_dsn,
                environment=settings.app.environment,
                traces_sample_rate=0.1,
            )
        except Exception:
            pass

    container = setup_di()
    setup_app_logging()
    setup_uvicorn_logging()
    app = FastAPI(
        title=settings.names.title,
        lifespan=lifespan,
    )
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")
    app.add_middleware(StorefrontCompression, minimum_size=1024, compresslevel=4)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.middleware.cors_origins,
        allow_credentials=settings.middleware.allow_credentials,
        allow_methods=settings.middleware.allow_methods,
        allow_headers=settings.middleware.allow_headers,
    )
    try:
        settings.media.root.mkdir(parents=True, exist_ok=True)
        app.mount(settings.media.url, CachedStaticFiles(directory=str(settings.media.root)), name="media")
    except OSError:
        import tempfile
        from pathlib import Path
        fallback_dir = Path(tempfile.gettempdir()) / "grocery_media"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        app.mount(settings.media.url, CachedStaticFiles(directory=str(fallback_dir)), name="media")
    app.include_router(http_router)
    app.include_router(realtime_router)
    fastapi_integration.setup_dishka(container, app)

    @app.middleware("http")
    async def track_metrics(request, call_next):
        import time
        from source.utils.metrics import metrics_collector
        start = time.perf_counter()
        status_code = None
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        except Exception:
            status_code = 500
            raise
        finally:
            if status_code is not None:
                metrics_collector.record_request(
                    method=request.method,
                    endpoint=getattr(request.scope.get("route"), "path", None) or "unmatched",
                    status_code=status_code,
                    duration=time.perf_counter() - start,
                )

    return app


app = create_app()


from source.utils.validation import FIELD_NAMES_RU, format_validation_error_message
from source.errors.auth import CalculatedAmountLimitError


@app.exception_handler(CalculatedAmountLimitError)
async def calculated_amount_exception_handler(_request, _exc) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={"detail": "Сумма превышает допустимый предел. Уменьшите количество товаров."},
    )

def format_pydantic_error_msg(error: dict) -> str:
    msg = str(error.get("msg", ""))
    return format_validation_error_message(msg)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _request,
    exc: RequestValidationError,
) -> JSONResponse:
    from fastapi.encoders import jsonable_encoder

    cleaned_errors = []
    first_readable_message = None
    for err in exc.errors():
        err_copy = dict(err)
        err_copy.pop("input", None)
        cleaned_msg = format_pydantic_error_msg(err_copy)
        err_copy["msg"] = cleaned_msg
        if "ctx" in err_copy and isinstance(err_copy["ctx"], dict):
            err_copy["ctx"] = {k: str(v) for k, v in err_copy["ctx"].items()}
        cleaned_errors.append(err_copy)
        if first_readable_message is None:
            loc_items = [str(item) for item in err_copy.get("loc", []) if str(item) and str(item) not in ("body", "query", "path")]
            loc = " -> ".join(loc_items)
            field_title = next((FIELD_NAMES_RU[key] for key in reversed(loc_items) if key in FIELD_NAMES_RU), "формы")
            first_readable_message = f"Поле {field_title}: {cleaned_msg}" if loc else cleaned_msg

    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content=jsonable_encoder({
            "detail": cleaned_errors,
            "message": first_readable_message or "Ошибка валидации данных",
        }),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    import traceback
    tb = traceback.format_exc()
    error_msg = f"Unhandled {type(exc).__name__}: {exc}\n{tb}"
    try:
        with open("/tmp/last_backend_error.log", "w", encoding="utf-8") as f:
            f.write(error_msg)
    except Exception:
        pass
    print(error_msg, flush=True)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Внутренняя ошибка сервера"},
    )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/metrics", response_class=Response, responses={
    200: {"description": "Метрики Prometheus",
          "content": {"text/plain": {"schema": {"type": "string"}}}},
})
async def get_prometheus_metrics():
    from source.utils.metrics import metrics_collector
    return Response(
        content=metrics_collector.export_prometheus(),
        media_type="text/plain; version=0.0.4",
    )


_framework_openapi = app.openapi


def _document_access(path: str, method: str, operation: dict) -> None:
    headers = {"authorization", "x-internal-token"}
    parameters = operation.get("parameters", [])
    remaining = [
        item for item in parameters
        if item.get("in") != "header" or item["name"].lower() not in headers
    ]
    if len(remaining) == len(parameters):
        return
    # OpenAPI clients send Authorization through security schemes, not header parameters.
    operation["parameters"] = remaining
    responses = operation["responses"]
    if path.startswith("/health/"):
        unavailable = responses.setdefault("503", {"description": "Проверяемый сервис недоступен"})
        if path == "/health/redis":
            unavailable["content"] = {"application/json": {"schema": {
                "type": "object", "required": ["status", "message"],
                "properties": {"status": {"type": "string"}, "message": {"type": "string"}},
            }}}
        else:
            unavailable["content"] = responses["200"]["content"]
        if not settings.app.health_protect_internal_endpoints:
            return
        operation["security"] = [{"HealthToken": []}, {"HealthBearer": []}]
    elif path.startswith("/integration/1c/"):
        operation["security"] = [{"OneCToken": []}]
    else:
        operation["security"] = [{"AccessToken": []}]
        if (method, path) in {
            ("post", "/delivery/calculate"), ("post", "/promo-codes/check"), ("get", "/uploads/{file_id}"),
        }:
            operation["security"].insert(0, {})
        if path.startswith("/admin/"):
            responses.setdefault("403", {"description": "Недостаточно прав для этого действия"})
    responses.setdefault("401", {"description": "Нужна авторизация или передан недействительный токен"})


def _openapi_with_validation_responses() -> dict:
    """Документирует проверку заголовков и ответ обработчика RequestValidationError."""
    schema = _framework_openapi()
    models = schema["components"]["schemas"]
    models["ApiError"] = {
        "type": "object",
        "required": ["detail"],
        "properties": {"detail": {"type": "string"}, "code": {"type": "string"}},
    }
    models["RequestError"] = {
        "type": "object",
        "required": ["detail"],
        "properties": {
            "detail": {"anyOf": [
                {"type": "string"},
                {"type": "array", "items": {"$ref": "#/components/schemas/ValidationError"}},
            ]},
            "message": {"type": "string"},
            "code": {"type": "string"},
        },
    }
    schemes = schema["components"].setdefault("securitySchemes", {})
    schemes.update({
        "AccessToken": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
        "OneCToken": {"type": "http", "scheme": "bearer", "description": "Токен обмена с 1С"},
    })
    if settings.app.health_protect_internal_endpoints:
        schemes["HealthToken"] = {"type": "apiKey", "in": "header", "name": "X-Internal-Token"}
        schemes["HealthBearer"] = {"type": "http", "scheme": "bearer", "description": "Токен проверки сервисов"}
    for path, methods in schema.get("paths", {}).items():
        for method, operation in methods.items():
            if not isinstance(operation, dict):
                continue
            _document_access(path.removeprefix(settings.api.prefix), method, operation)
            responses = operation.get("responses", {})
            validation_schema = responses.get("422", {}).get("content", {}).get("application/json", {}).get("schema", {})
            if validation_schema.get("$ref") == "#/components/schemas/HTTPValidationError":
                responses.pop("422")
                responses.setdefault("400", {"description": "Некорректные данные запроса"})
            for code, response in responses.items():
                if not code.startswith(("4", "5")):
                    continue
                media = response.setdefault("content", {}).setdefault("application/json", {})
                model = "RequestError" if code == "400" else "ApiError"
                media.setdefault("schema", {"$ref": f"#/components/schemas/{model}"})
    return schema


app.openapi = _openapi_with_validation_responses
