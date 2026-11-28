import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from source.api.dependencies import validate_text_input


def make_request(body=b'', *, content_type='application/json', query=b'', path_params=None, raw_route=False):
    scope = {'type': 'http', 'method': 'POST', 'path': '/api/test', 'headers': [(b'content-type', content_type.encode())], 'query_string': query, 'path_params': path_params or {}, 'route': SimpleNamespace(body_field=None if raw_route else object())}
    received = False

    async def receive():
        nonlocal received
        if received:
            return {'type': 'http.disconnect'}
        received = True
        return {'type': 'http.request', 'body': body, 'more_body': False}

    return Request(scope, receive)


@pytest.mark.asyncio
@pytest.mark.parametrize('payload', [
    {'name': 'Audit\x00name'}, {'nested': [{'text': '\x00'}]}, {'\x00key': 'value'},
    {'endpoint': '\ud800'}, {'endpoint': '\udfff'},
    {'nested': [{'text': 'before\ud800after'}]}, {'\udfffkey': 'value'},
])
async def test_invalid_json_text_is_rejected_before_database_write(payload):
    request = make_request(json.dumps(payload).encode())
    with pytest.raises(HTTPException) as error:
        await anext(validate_text_input(request))
    assert error.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize('query,path', [(b'q=%00', {}), (b'q=valid&q=%00', {}), (b'', {'slug': 'bad\x00slug'})])
async def test_query_duplicate_values_and_path_null_text_are_rejected(query, path):
    with pytest.raises(HTTPException) as error:
        await anext(validate_text_input(make_request(b'{}', query=query, path_params=path)))
    assert error.value.status_code == 400


@pytest.mark.asyncio
async def test_valid_unicode_newlines_and_literal_escape_are_preserved_for_webhook_signature():
    body = json.dumps({'name': 'Проверка😀', 'message': 'line one\nline two\t', 'literal': r'\u0000', 'surrogate_literal': r'\ud800', 'zero': 0, 'active': False}).encode()
    request = make_request(body, content_type='application/problem+json')
    guard = validate_text_input(request)
    await anext(guard)
    assert await request.body() == body
    assert (await request.json())['literal'] == r'\u0000'
    assert (await request.json())['name'] == 'Проверка😀'
    assert (await request.json())['surrogate_literal'] == r'\ud800'
    await guard.aclose()


@pytest.mark.asyncio
async def test_form_text_null_is_rejected():
    with pytest.raises(HTTPException) as error:
        await anext(validate_text_input(make_request(b'name=Audit%00name', content_type='application/x-www-form-urlencoded')))
    assert error.value.status_code == 400


@pytest.mark.asyncio
async def test_binary_uploaded_file_with_null_bytes_is_allowed_and_closed_after_handler():
    body = b'--audit\r\nContent-Disposition: form-data; name="file"; filename="image.png"\r\nContent-Type: image/png\r\n\r\nx\x00y\r\n--audit--\r\n'
    request = make_request(body, content_type='multipart/form-data; boundary=audit')
    guard = validate_text_input(request)
    await anext(guard)
    file = (await request.form())['file']
    assert await file.read() == b'x\x00y'
    await guard.aclose()
    assert file.file.closed


@pytest.mark.asyncio
async def test_uploaded_filename_with_null_is_rejected():
    body = b'--audit\r\nContent-Disposition: form-data; name="file"; filename="image\x00.png"\r\nContent-Type: image/png\r\n\r\nvalid binary\r\n--audit--\r\n'
    with pytest.raises(HTTPException) as error:
        await anext(validate_text_input(make_request(body, content_type='multipart/form-data; boundary=audit')))
    assert error.value.status_code == 400


@pytest.mark.asyncio
async def test_raw_non_text_payload_is_preserved():
    request = make_request(b'raw\x00binary', content_type='application/octet-stream')
    guard = validate_text_input(request)
    await anext(guard)
    assert await request.body() == b'raw\x00binary'
    await guard.aclose()


@pytest.mark.asyncio
async def test_empty_json_body_header_does_not_invalidate_get_or_optional_body():
    request = make_request()
    guard = validate_text_input(request)
    await anext(guard)
    assert await request.body() == b''
    await guard.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('body', [b'{broken', b' ', b'\xff'])
async def test_malformed_json_is_rejected_without_internal_error(body):
    with pytest.raises(HTTPException) as error:
        await anext(validate_text_input(make_request(body)))
    assert error.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize('content_type,body', [('application/x-www-form-urlencoded', b'OutSum=10&InvId=1&SignatureValue=signature'), ('application/json', b'{"event":"payment.succeeded"}')])
async def test_raw_webhook_routes_keep_stream_unconsumed_for_size_limit_and_signature(content_type, body):
    request = make_request(body, content_type=content_type, raw_route=True)
    guard = validate_text_input(request)
    await anext(guard)
    assert not request._stream_consumed
    assert b''.join([chunk async for chunk in request.stream()]) == body
    await guard.aclose()
