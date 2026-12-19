import pytest
from pydantic import ValidationError
from source.schemas.pydantic.settings import AdminSettingsUpdateRequest

FIELDS = ['privacy_policy_url', 'user_agreement_url', 'personal_data_consent_url']

@pytest.mark.parametrize('field', FIELDS)
@pytest.mark.parametrize('value', ['javascript:alert(1)', 'data:text/html,test', '//example.com/doc', 'https://', 'https://user:password@example.com/doc', '/privacy\\evil', '/pri\nvacy', 'https://example.com:bad/doc'])
def test_settings_reject_document_links_unusable_or_unsafe_for_customer_navigation(field, value):
    with pytest.raises(ValidationError):
        AdminSettingsUpdateRequest(**{field: value})

@pytest.mark.parametrize('field', FIELDS)
@pytest.mark.parametrize('value', ['/privacy?version=2', 'https://example.com/document', 'http://localhost:3000/document', 'documents/privacy', None])
def test_settings_reject_even_valid_document_link_overrides(field, value):
    with pytest.raises(ValidationError):
        AdminSettingsUpdateRequest(**{field: value})
