from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from source.schemas.pydantic.app_update import Policy, UpdateRequest
from source.services.app_update import validate_update

NOW = datetime(2026, 12, 31, tzinfo=UTC)
RELEASE = dict(
    enabled=True, build=25, version="1.2.0", minimum=20, mandatory=True,
    support_phone="+79990000000", url="https://apps.apple.com/ru/app/id123456789",
)


@pytest.mark.parametrize(("build", "result"), [
    (19, "required"), (20, "optional"), (24, "optional"), (25, "current"), (26, "current"),
])
def test_decision(build, result):
    assert Policy(**RELEASE).decision(build, NOW) == result


def test_activation_time_uses_absolute_time():
    rule = Policy(**RELEASE, mandatory_from="2026-12-31T03:00:00+03:00")
    assert rule.decision(19, NOW - timedelta(seconds=1)) == "optional"
    assert rule.decision(19, NOW) == "required"
    assert Policy().decision(1, NOW) == "disabled"
    assert Policy(**{**RELEASE, "mandatory": False}).decision(1, NOW) == "optional"


@pytest.mark.parametrize("bad", [
    {"minimum": 26}, {"build": 0}, {"version": "v2"}, {"version": None},
    {"url": ""}, {"mandatory_from": "2026-12-31T00:00"}, {"support_phone": ""},
])
def test_invalid_release(bad):
    with pytest.raises(ValidationError):
        Policy(**{**RELEASE, **bad})


def test_force_requires_exact_confirmation_and_market():
    request = UpdateRequest(revision=0, policy=Policy(**RELEASE), confirmed_build=25)
    validate_update("app_store", request)
    with pytest.raises(ValueError):
        validate_update("rustore", request)
    for build in (None, 24):
        with pytest.raises(ValueError):
            validate_update("app_store", request.model_copy(update={"confirmed_build": build}))


@pytest.mark.parametrize("store,url", [
    ("rustore", "https://www.rustore.ru/catalog/app/ru.pobeda.pobeda"),
    ("google_play", "https://play.google.com/store/apps/details?id=ru.pobeda.pobeda"),
])
def test_android_package(store, url):
    for link in (url + "x", "https://example.org", url.replace("https:", "http:")):
        with pytest.raises(ValueError):
            validate_update(store, UpdateRequest(revision=0, policy=Policy(url=link)))
    validate_update(store, UpdateRequest(revision=0, policy=Policy(url=url)))
