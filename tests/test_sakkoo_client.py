"""Metadata HTTP safety and extraction errors. Synthetic responses only."""

from unittest.mock import MagicMock

import pytest
import requests

from app.sakkoo.client import SakkooClient, SakkooError, SessionExpired
from tests.conftest import CURRENT_PACKAGE_HTML, LOGGED_IN_SUFFIX

PACKAGE_URL = "https://sakkoo.ir/student/order-package/42/"


@pytest.fixture(autouse=True)
def synthetic_package(monkeypatch):
    monkeypatch.setenv("SAKKOO_PACKAGE_ID", "42")


def response(status=200, html=LOGGED_IN_SUFFIX, location=None):
    res = MagicMock(status_code=status, text=html)
    res.headers = {"Location": location} if location else {}
    return res


def client_with(*responses):
    session = MagicMock()
    session.get.side_effect = responses
    return SakkooClient(cookie="synthetic-test-cookie", session=session), session


@pytest.mark.parametrize(
    "url",
    [
        "https://stream.sakkoo.ir/course/260/",
        "http://sakkoo.ir/course/260/",
        "https://elsewhere.invalid/course/260/",
        "https://sakkoo.ir/api/video-watched/123/",
        "https://sakkoo.ir/video.mp4",
        "https://sakkoo.ir/student/logout/",
        "https://test-user@example.invalid/course/260/",
    ],
)
def test_forbidden_destination_never_requested(url):
    client, session = client_with()
    with pytest.raises(SakkooError):
        client.get(url)
    session.get.assert_not_called()


def test_redirect_checked_before_cookie_sent(monkeypatch):
    client, session = client_with(response(302, location="https://stream.sakkoo.ir/file.mp4"))
    monkeypatch.setattr(client, "_throttle", MagicMock())
    with pytest.raises(SakkooError):
        client.get(PACKAGE_URL)
    assert session.get.call_count == 1
    assert session.get.call_args.kwargs["allow_redirects"] is False


def test_every_redirect_is_throttled(monkeypatch):
    client, session = client_with(response(302, location="/login/"), response(html="login form"))
    throttle = MagicMock()
    monkeypatch.setattr(client, "_throttle", throttle)
    res = client.get(PACKAGE_URL)
    assert res.final_url == "https://sakkoo.ir/login/"
    assert not res.logged_in
    assert throttle.call_count == session.get.call_count == 2
    assert all(call.kwargs["allow_redirects"] is False for call in session.get.call_args_list)


def test_throttle_waits_at_least_minimum(monkeypatch):
    client, _ = client_with()
    client._last_req = 100.0
    monkeypatch.setattr("app.sakkoo.client.time.monotonic", lambda: 100.25)
    sleep = MagicMock()
    monkeypatch.setattr("app.sakkoo.client.time.sleep", sleep)
    client._throttle()
    sleep.assert_called_once_with(1.25)


def test_retry_is_throttled(monkeypatch):
    client, session = client_with(requests.Timeout(), response())
    monkeypatch.setattr("app.sakkoo.client.time.sleep", lambda _: None)
    throttle = MagicMock()
    monkeypatch.setattr(client, "_throttle", throttle)
    assert client.get(PACKAGE_URL).status == 200
    assert session.get.call_count == throttle.call_count == 2


@pytest.mark.parametrize("html", [LOGGED_IN_SUFFIX, "<div>no contents</div>" + LOGGED_IN_SUFFIX])
def test_empty_authenticated_package_is_error(html):
    client, _ = client_with(response(html=html))
    with pytest.raises(SakkooError, match="No courses"):
        client.fetch_package()


def test_current_package_extracted():
    client, _ = client_with(response(html=CURRENT_PACKAGE_HTML + LOGGED_IN_SUFFIX))
    assert [c.id for c in client.fetch_package()] == [260, 140]


def test_logged_out_package_is_session_expired():
    client, _ = client_with(response(html="login form"))
    with pytest.raises(SessionExpired):
        client.fetch_package()


def test_empty_course_is_error():
    client, _ = client_with(response())
    with pytest.raises(SakkooError, match="No videos"):
        client.fetch_course(260)


def test_malformed_course_is_actionable_error():
    from tests.conftest import COURSE_HTML

    client, _ = client_with(response(html=COURSE_HTML.replace("(۲ ویدیو)", "(۳ ویدیو)") + LOGGED_IN_SUFFIX))
    with pytest.raises(SakkooError, match="not changed"):
        client.fetch_course(260)

def test_package_url_must_be_configured(monkeypatch):
    monkeypatch.delenv("SAKKOO_PACKAGE_ID", raising=False)
    client, session = client_with()
    with pytest.raises(SakkooError, match="SAKKOO_PACKAGE_ID"):
        client.fetch_package()
    assert "SAKKOO_PACKAGE_ID" in client.check_cookie()[1]
    session.get.assert_not_called()


@pytest.mark.parametrize("value", ["0", "abc", "-1", "1/../login", "1?x=2", "12" * 10])
def test_invalid_package_id_never_sends_request(monkeypatch, value):
    monkeypatch.setenv("SAKKOO_PACKAGE_ID", value)
    client, session = client_with()
    with pytest.raises(SakkooError, match="SAKKOO_PACKAGE_ID"):
        client.fetch_package()
    session.get.assert_not_called()


def test_uses_the_configured_package_id(monkeypatch):
    monkeypatch.setenv("SAKKOO_PACKAGE_ID", "73")
    client, session = client_with(response(html=CURRENT_PACKAGE_HTML + LOGGED_IN_SUFFIX))
    assert client.fetch_package()
    assert session.get.call_args.args == ("https://sakkoo.ir/student/order-package/73/",)
