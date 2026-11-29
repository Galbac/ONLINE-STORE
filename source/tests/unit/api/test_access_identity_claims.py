import pytest
from fastapi import HTTPException

from source.api.dependencies import resolve_access_token
from source.db.models.choises.enum import UserRole
from source.services.auth import AuthService


@pytest.mark.asyncio
@pytest.mark.parametrize('user_id', [None, False, True, 0, -1, 1.0, 1.25, 2**63, 2**80, 'not-an-id', {}, [], [1], str(2**80), '', '1.0', 'NaN'])
async def test_signed_access_tokens_reject_invalid_identity_claims(user_id):
    token = AuthService().create_access_token(user_id=user_id, role=UserRole.CUSTOMER)
    with pytest.raises(HTTPException) as error:
        await resolve_access_token(authorization='Bearer ' + token)
    assert error.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize('user_id', [1, 2**63 - 1, '1', str(2**63 - 1)])
async def test_signed_access_tokens_preserve_supported_integer_identities(user_id):
    token = AuthService().create_access_token(user_id=user_id, role=UserRole.CUSTOMER)
    payload = await resolve_access_token(authorization='Bearer ' + token)
    assert payload['user_id'] == int(user_id)
    assert type(payload['user_id']) is int
