import pytest
from passlib.hash import bcrypt

from source.services.auth import AuthService
from source.services.password import PasswordService


@pytest.mark.parametrize('password_service', [AuthService, PasswordService])
@pytest.mark.parametrize('prefix', ['Aa1'+'x'*69, 'Я'*36, 'Aa1'+'🎁'*18], ids=['ascii72', 'cyrillic72', 'emoji75'])
def test_new_password_hashes_distinguish_suffixes_after_72_utf8_bytes(password_service, prefix):
    first = prefix+'First123'
    second = prefix+'Second456'
    assert len(prefix.encode('utf-8')) >= 72
    encoded = password_service().hash_password(first)
    verifier = AuthService()
    assert verifier.verify_password(first, encoded)
    assert not verifier.verify_password(second, encoded)


@pytest.mark.parametrize('password', ['LegacyPassword123', 'СтарыйПароль123'])
def test_existing_bcrypt_password_hashes_remain_usable(password):
    encoded = bcrypt.using(rounds=4).hash(password)
    verifier = AuthService()
    assert verifier.verify_password(password, encoded)
    assert not verifier.verify_password('WrongPassword123', encoded)
