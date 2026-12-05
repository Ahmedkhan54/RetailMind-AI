"""Resend HTTPS delivery. All HTTP calls are mocked; no real email is sent."""
from __future__ import annotations

from email.message import Message
import io
import json
import logging
import urllib.error

import pytest
from fastapi import HTTPException

from src.auth import api as auth_api
from src.auth import email as account_email

RESEND_ENV = {
    "RESEND_API_KEY": "re_test_placeholder_key",
    "SMTP_FROM_EMAIL": "no-reply@retailmind.example",
    "SMTP_FROM_NAME": "RetailMind AI",
    "FRONTEND_URL": "https://retailmind.example.netlify.app",
}
RESET_LINK = "https://retailmind.example.netlify.app/login?action=password-reset&token=reset-token-value"
CLEARED = (
    "RESEND_API_KEY", "SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY", "SMTP_USERNAME",
    "SMTP_PASSWORD", "SMTP_FROM_EMAIL", "SMTP_FROM_NAME", "FRONTEND_URL",
)


class FakeResponse:
    def __init__(self, status: int = 200, body: bytes = b'{"id":"msg_123"}'):
        self.status = status
        self._body = body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        return self._body


# An href must escape & as &amp;; browsers resolve it back to the real link.
ESCAPED_RESET_LINK = RESET_LINK.replace("&", "&amp;")


def _http_error(status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        account_email.RESEND_ENDPOINT, status, "error", Message(), io.BytesIO(b'{"message":"nope"}')
    )


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    for name in CLEARED:
        monkeypatch.delenv(name, raising=False)
    auth_api._EMAIL_FAILED_AT = None
    yield
    auth_api._EMAIL_FAILED_AT = None


@pytest.fixture
def resend_env(monkeypatch):
    for name, value in RESEND_ENV.items():
        monkeypatch.setenv(name, value)


def _send(link: str = RESET_LINK, label: str = "Reset password", heading: str = "Reset your password") -> None:
    account_email.send_account_email(
        recipient="customer@example.com",
        subject="Reset your RetailMind AI password",
        heading=heading,
        body="Use the link below. It expires in 24 hours and can be used once.",
        action_label=label,
        action_url=link,
    )


def test_resend_is_the_preferred_provider(resend_env) -> None:
    assert account_email.resend_configured() is True
    assert account_email.email_provider() == "resend"
    assert account_email.email_delivery_configured() is True


def test_successful_resend_delivery(resend_env, monkeypatch) -> None:
    captured: dict = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["headers"] = {key.lower(): value for key, value in request.header_items()}
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return FakeResponse(200)

    monkeypatch.setattr(account_email.urllib.request, "urlopen", fake_urlopen)

    _send()

    assert captured["url"] == "https://api.resend.com/emails"
    assert captured["method"] == "POST"
    assert captured["headers"]["authorization"] == "Bearer re_test_placeholder_key"
    assert captured["headers"]["content-type"] == "application/json"
    assert captured["timeout"] == account_email.RESEND_TIMEOUT_SECONDS
    assert captured["body"]["to"] == ["customer@example.com"]
    assert captured["body"]["from"] == "RetailMind AI <no-reply@retailmind.example>"
    assert captured["body"]["subject"] == "Reset your RetailMind AI password"
    assert RESET_LINK in captured["body"]["text"]
    assert ESCAPED_RESET_LINK in captured["body"]["html"]


def test_resend_never_uses_plain_http() -> None:
    assert account_email.RESEND_ENDPOINT.startswith("https://")


def test_unauthorized_key_is_not_reported_as_success(resend_env, monkeypatch, caplog) -> None:
    caplog.set_level(logging.WARNING)

    def fake_urlopen(request, timeout=None):
        raise _http_error(401)

    monkeypatch.setattr(account_email.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(account_email.EmailDeliveryError) as caught:
        _send()
    assert str(caught.value) == account_email.DELIVERY_FAILED
    assert "re_test_placeholder_key" not in str(caught.value)
    assert "reset-token-value" not in str(caught.value)
    # Only the status code is logged: never the key, recipient body or token.
    assert "re_test_placeholder_key" not in caplog.text
    assert "reset-token-value" not in caplog.text
    assert "401" in caplog.text


def test_provider_server_error_raises(resend_env, monkeypatch) -> None:
    monkeypatch.setattr(
        account_email.urllib.request, "urlopen", lambda request, timeout=None: (_ for _ in ()).throw(_http_error(500))
    )
    with pytest.raises(account_email.EmailDeliveryError):
        _send()


def test_timeout_raises_delivery_error(resend_env, monkeypatch) -> None:
    def fake_urlopen(request, timeout=None):
        raise TimeoutError("timed out")

    monkeypatch.setattr(account_email.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(account_email.EmailDeliveryError) as caught:
        _send()
    assert str(caught.value) == account_email.DELIVERY_FAILED


def test_unreachable_host_raises_delivery_error(resend_env, monkeypatch) -> None:
    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError("network is unreachable")

    monkeypatch.setattr(account_email.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(account_email.EmailDeliveryError):
        _send()


def test_unexpected_status_is_not_success(resend_env, monkeypatch) -> None:
    monkeypatch.setattr(
        account_email.urllib.request, "urlopen", lambda request, timeout=None: FakeResponse(202)
    )
    _send()  # 2xx is accepted

    monkeypatch.setattr(
        account_email.urllib.request, "urlopen", lambda request, timeout=None: FakeResponse(302)
    )
    with pytest.raises(account_email.EmailDeliveryError):
        _send()


def test_missing_configuration_is_reported() -> None:
    assert account_email.email_provider() == "none"
    assert account_email.email_delivery_configured() is False
    with pytest.raises(account_email.EmailNotConfigured):
        _send()


def test_resend_key_without_sender_is_not_configured(monkeypatch) -> None:
    monkeypatch.setenv("RESEND_API_KEY", "re_test_placeholder_key")
    assert account_email.resend_configured() is False
    assert account_email.email_provider() == "none"


def test_resend_takes_precedence_over_smtp(resend_env, monkeypatch) -> None:
    for name, value in {"SMTP_HOST": "smtp.example.com", "SMTP_PORT": "587",
                        "SMTP_USERNAME": "mailer@example.com", "SMTP_PASSWORD": "secret"}.items():
        monkeypatch.setenv(name, value)

    def forbidden_smtp(*args, **kwargs):
        raise AssertionError("SMTP must not be used while RESEND_API_KEY is set")

    monkeypatch.setattr(account_email.smtplib, "SMTP", forbidden_smtp)
    monkeypatch.setattr(
        account_email.urllib.request, "urlopen", lambda request, timeout=None: FakeResponse(200)
    )
    _send()


def test_password_reset_link_uses_deployed_frontend(resend_env, monkeypatch) -> None:
    captured: dict = {}

    def fake_urlopen(request, timeout=None):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse(200)

    monkeypatch.setattr(account_email.urllib.request, "urlopen", fake_urlopen)
    link = auth_api._public_frontend_url("/login?action=password-reset", "reset-token-value")

    _send(link=link)

    assert link == RESET_LINK
    assert RESET_LINK in captured["body"]["text"]
    assert ESCAPED_RESET_LINK in captured["body"]["html"]
    assert "http://localhost" not in captured["body"]["text"]


class FakeUser:
    id = 7
    email = "customer@example.com"
    full_name = "QA Customer"


class FakeAction:
    raw = "verification-token-value"
    user = FakeUser()


class FakeAuthService:
    def __init__(self) -> None:
        self.events: list[str] = []

    def issue_account_action_token(self, email: str, purpose: str, **kwargs) -> FakeAction:
        self.purpose = purpose
        return FakeAction()

    def record_activity(self, user_id: int, event: str, status: str = "success") -> None:
        self.events.append(event)


def test_email_verification_delivery_uses_verification_link(resend_env, monkeypatch) -> None:
    captured: dict = {}
    service = FakeAuthService()

    def fake_urlopen(request, timeout=None):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse(200)

    monkeypatch.setattr(account_email.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(auth_api, "auth_service", lambda: service)

    delivered = auth_api._deliver_account_action(FakeAction(), purpose="email_verification")

    assert delivered is True
    assert "action=email-verification&token=verification-token-value" in captured["body"]["text"]
    assert "Confirm email" in captured["body"]["text"]
    assert service.events == ["account_email_sent"]


def test_failed_delivery_never_claims_the_email_was_sent(resend_env, monkeypatch) -> None:
    service = FakeAuthService()
    monkeypatch.setattr(auth_api, "auth_service", lambda: service)
    monkeypatch.setattr(
        account_email.urllib.request, "urlopen", lambda request, timeout=None: (_ for _ in ()).throw(_http_error(401))
    )

    response = auth_api.request_password_reset(auth_api.PasswordResetRequest(email="customer@example.com"))

    assert "has been sent" not in response["message"].lower()
    assert "will be sent" in response["message"].lower()
    assert "account_email_failed" in service.events
    # The deployment-wide gate now refuses later attempts for every address.
    assert auth_api._EMAIL_FAILED_AT is not None
    with pytest.raises(HTTPException) as caught:
        auth_api.request_password_reset(auth_api.PasswordResetRequest(email="someone-else@example.com"))
    assert caught.value.status_code == 503


def test_reset_request_is_503_without_a_provider() -> None:
    with pytest.raises(HTTPException) as caught:
        auth_api.request_password_reset(auth_api.PasswordResetRequest(email="customer@example.com"))
    assert caught.value.status_code == 503
    assert "RESEND_API_KEY" in caught.value.detail
