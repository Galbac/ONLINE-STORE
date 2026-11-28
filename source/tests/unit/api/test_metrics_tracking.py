from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request
from starlette.responses import Response

from main import app
from source.config.settings import settings
from source.utils import metrics


def dispatch():
    return next(m.kwargs['dispatch'] for m in app.user_middleware if m.kwargs.get('dispatch') and m.kwargs['dispatch'].__name__ == 'track_metrics')


def request(path, template=None):
    scope = {'type': 'http', 'method': 'GET', 'path': path, 'headers': [], 'query_string': b''}
    if template is not None:
        scope['route'] = SimpleNamespace(path=template)
    return Request(scope)


@pytest.mark.asyncio
async def test_metrics_use_route_template_and_one_bucket_for_unmatched_urls(monkeypatch):
    collector = metrics.MetricsCollector()
    monkeypatch.setattr(metrics, 'metrics_collector', collector)
    handler = dispatch()
    for index in range(20):
        await handler(request(f'/api/products/{index}', '/api/products/{product_id}'), AsyncMock(return_value=Response(status_code=200)))
        await handler(request(f'/api/not-found/{index}'), AsyncMock(return_value=Response(status_code=404)))
    assert collector.request_counts == {('GET', '/api/products/{product_id}', '200'): 20, ('GET', 'unmatched', '404'): 20}


@pytest.mark.asyncio
async def test_unhandled_application_error_is_counted_and_reraised(monkeypatch):
    collector = metrics.MetricsCollector()
    monkeypatch.setattr(metrics, 'metrics_collector', collector)
    with pytest.raises(RuntimeError, match='test failure'):
        await dispatch()(request('/api/test', '/api/test'), AsyncMock(side_effect=RuntimeError('test failure')))
    assert collector.request_counts[('GET', '/api/test', '500')] == 1


def test_prometheus_labels_escape_quotes_backslashes_and_newlines():
    collector = metrics.MetricsCollector()
    collector.record_request('GET', '/bad"\\\nname', 200, 0.01)
    line = next(line for line in collector.export_prometheus().splitlines() if line.startswith('http_requests_total{'))
    assert r'endpoint="/bad\"\\\nname"' in line
    assert line.endswith('status="200"} 1')


def test_unknown_methods_share_one_bucket_and_environment_comes_from_settings(monkeypatch):
    monkeypatch.setattr(settings.app, 'environment', 'test')
    collector = metrics.MetricsCollector()
    for method in ['CUSTOM-A', 'CUSTOM-B']:
        collector.record_request(method, 'unmatched', 405, 0.01)
    assert collector.request_counts == {('OTHER', 'unmatched', '405'): 2}
    assert 'env="test"' in collector.export_prometheus()
