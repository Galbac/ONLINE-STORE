from types import SimpleNamespace

import pytest

from source.schemas.pydantic.legal_document import AdminLegalDocumentUpdateRequest, LegalDocumentResponse


@pytest.mark.parametrize("model", ["update", "response"])
@pytest.mark.parametrize(("html", "unsafe"), [
    ('<p>Текст</p><script>window.auditMarker=1</script>', 'auditmarker'),
    ('<img src="/missing" onerror="window.auditMarker=1">', 'onerror'),
    ('<p onclick="window.auditMarker=1">Текст</p>', 'onclick'),
    ('<svg onload="window.auditMarker=1"><circle /></svg>', '<svg'),
    ('<a href="javascript:alert(1)">Ссылка</a>', 'javascript:'),
    ('<a href="java&#x73;cript:alert(1)">Ссылка</a>', 'javascript:'),
    ('<a href="java&#10;script:alert(1)">Ссылка</a>', 'script:'),
    ('<iframe srcdoc="<script>alert(1)</script>"></iframe>', '<iframe'),
    ('<object data="data:text/html,test"></object>', '<object'),
    ('<img src="data:image/svg+xml,<svg onload=alert(1)>">', 'data:'),
    ('<form action="/api"><input name="admin_access_token"></form>', '<form'),
    ('<p style="text-align:center;background-image:url(https://example.com/private)">Текст</p>', 'url('),
])
def test_legal_html_removes_executable_markup_on_write_and_read(model, html, unsafe):
    fields = {"content_html": html}
    if model == "response":
        fields.update(slug="offer", title="Оферта", is_active=True)
        result = LegalDocumentResponse.model_validate(fields)
    else:
        result = AdminLegalDocumentUpdateRequest.model_validate(fields)
    assert unsafe not in result.content_html.lower()


def test_legal_html_keeps_editor_formatting_and_safe_links():
    html = '<h2>Условия</h2><p style="text-align:center"><b>Жирный</b> <i>Курсив</i> <u>Подчёркнутый</u></p><ul><li>Пункт</li></ul><a href="https://example.com" target="_blank">Ссылка</a>'
    result = AdminLegalDocumentUpdateRequest(content_html=html).content_html
    for fragment in ['<h2>Условия</h2>', 'text-align:', '<b>Жирный</b>', '<i>Курсив</i>', '<u>Подчёркнутый</u>', '<ul><li>Пункт</li></ul>', 'href="https://example.com"', 'target="_blank"', 'noopener', 'noreferrer']:
        assert fragment in result
    assert AdminLegalDocumentUpdateRequest(content_html=result).content_html == result


@pytest.mark.parametrize("href", ["mailto:audit@example.com", "tel:+79990000001", "/privacy", "#conditions"])
def test_legal_html_preserves_contact_and_relative_links(href):
    result = AdminLegalDocumentUpdateRequest(content_html=f'<a href="{href}">Контакт</a>')
    assert f'href="{href}"' in result.content_html


def test_reading_legacy_html_is_safe_without_changing_the_database_object():
    original = '<p>Текст</p><img src="/favicon.svg" onload="window.auditMarker=1">'
    stored = SimpleNamespace(slug="offer", title="Оферта", content_html=original, is_active=True)
    response = LegalDocumentResponse.model_validate(stored)
    assert "onload" not in response.content_html
    assert stored.content_html == original


@pytest.mark.parametrize('title', [' ', '\t', ' \n '])
def test_legal_document_rejects_whitespace_only_title(title):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        AdminLegalDocumentUpdateRequest(title=title)


def test_legal_document_trims_title_before_validation():
    assert AdminLegalDocumentUpdateRequest(title='  Условия магазина  ').title == 'Условия магазина'
