"""Account email configuration and delivery behaviour. No real email is sent."""
from __future__ import annotations

import smtplib

import pytest
from fastapi import HTTPException

from src.auth import api as auth_api
from src.auth import email as account_email

SMTP_ENV = {
    "SMTP_HOST": "smtp.example.com",
    "SMTP_PORT": "587",
    "SMTP_USERNAME": "mailer@example.com",
    "SMTP_PASSWORD": "test-only-password",
    "SMTP_FROM_EMAIL": "no-reply@example.com",
    "FRONTEND_URL": "https://retailmind.example.netlify.app",
}
SETTING_NAMES = (
    "SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY", "SMTP_USERNAME",
    "SMTP_PASSWORD", "SMTP_FROM_EMAIL", "SMTP_FROM_NAME", "FRONTEND_URL",
    "RESEND_API_KEY",
)


class RecordingSMTP:
    """Stand-in for smtplib.SMTP that records the protocol steps taken."""

    instances: list["RecordingSMTP"] = []

    def __init__(self, host: str, port: int, timeout: float | None = None, context=None):
        self.host, self.port = host, port
        self.calls: list[str] = []
        self.message = None
        RecordingSMTP.instances.append(self)

    def __enter__(self) -> "RecordingSMTP":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    def ehlo(self) -> None:
        self.calls.append("ehlo")

    def starttls(self, context=None) -> None:
        self.calls.append("starttls")

    def login(self, username: str, password: str) -> None:
        self.calls.append("login")

    def send_message(self, message) -> None:
        self.calls.append("send")
        self.message = message


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    for name in SETTING_NAMES:
        monkeypatch.delenv(name, raising=False)
    RecordingSMTP.instances = []
    auth_api._EMAIL_FAILED_AT = None
    yield
    auth_api._EMAIL_FAILED_AT = None


def _send() -> None:
    account_email.send_account_email(
        recipient="customer@example.com",
        subject="Reset your RetailMind AI password",
        heading="Reset your password",
        body="Use the link below.",
        action_label="Reset password",
        action_url="https://retailmind.example.netlify.app/login?action=password-reset&token=abc",
    )


def test_smtp_is_not_configured_without_settings() -> None:
    assert account_email.smtp_configured() is False
    with pytest.raises(account_email.EmailNotConfigured):
        _send()


def test_smtp_configuration_needs_every_value(monkeypatch) -> None:
    for name, value in SMTP_ENV.items():
        monkeypatch.setenv(name, value)
    assert account_email.smtp_configured() is True

    monkeypatch.delenv("SMTP_FROM_EMAIL")
    assert account_email.smtp_configured() is False


def test_port_465_uses_implicit_tls(monkeypatch) -> None:
    assert account_email.uses_implicit_tls(465) is True
    assert account_email.uses_implicit_tls(587) is False

    monkeypatch.setenv("SMTP_SECURITY", "ssl")
    assert account_email.uses_implicit_tls(587) is True

    monkeypatch.setenv("SMTP_SECURITY", "starttls")
    assert account_email.uses_implicit_tls(465) is False


def test_starttls_is_used_on_port_587(monkeypatch) -> None:
    for name, value in SMTP_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(account_email.smtplib, "SMTP", RecordingSMTP)

    _send()

    client = RecordingSMTP.instances[0]
    assert client.port == 587
    assert client.calls == ["ehlo", "starttls", "login", "send"]
    assert client.message["To"] == "customer@example.com"
    assert client.message["Subject"] == "Reset your RetailMind AI password"


def test_port_465_skips_starttls(monkeypatch) -> None:
    for name, value in SMTP_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("SMTP_PORT", "465")
    monkeypatch.setattr(account_email.smtplib, "SMTP_SSL", RecordingSMTP)

    _send()

    client = RecordingSMTP.instances[0]
    assert client.port == 465
    assert client.calls == ["ehlo", "login", "send"]


def test_delivery_failure_is_reported_not_swallowed(monkeypatch) -> None:
    for name, value in SMTP_ENV.items():
        monkeypatch.setenv(name, value)

    class BrokenSMTP(RecordingSMTP):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            raise OSError("network unreachable")

    monkeypatch.setattr(account_email.smtplib, "SMTP", BrokenSMTP)

    with pytest.raises(account_email.EmailDeliveryError) as caught:
        _send()
    message = str(caught.value)
    assert "test-only-password" not in message
    assert "abc" not in message


def test_reset_request_refuses_when_smtp_is_missing() -> None:
    with pytest.raises(HTTPException) as caught:
        auth_api.request_password_reset(auth_api.PasswordResetRequest(email="person@example.com"))
    assert caught.value.status_code == 503
    assert "SMTP_HOST" in caught.value.detail


def test_reset_request_refuses_without_public_frontend_url(monkeypatch) -> None:
    for name, value in SMTP_ENV.items():
        if name != "FRONTEND_URL":
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("FRONTEND_URL", "")
    with pytest.raises(HTTPException) as caught:
        auth_api.request_password_reset(auth_api.PasswordResetRequest(email="person@example.com"))
    assert caught.value.status_code == 503
    assert "FRONTEND_URL" in caught.value.detail


def test_broken_transport_gate_applies_to_every_address(monkeypatch) -> None:
    """A failed send blocks the next attempt for any address alike, so the
    response cannot reveal whether an account exists."""
    for name, value in SMTP_ENV.items():
        monkeypatch.setenv(name, value)

    auth_api._note_email_delivery(False)
    with pytest.raises(HTTPException) as caught:
        auth_api._require_account_email()
    assert caught.value.status_code == 503

    auth_api._note_email_delivery(True)
    auth_api._require_account_email()


def test_frontend_url_must_be_https_or_loopback(monkeypatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", "https://retailmind.netlify.app/")
    assert auth_api._public_frontend_url("/login?action=password-reset", "tok") == (
        "https://retailmind.netlify.app/login?action=password-reset&token=tok"
    )
    monkeypatch.setenv("FRONTEND_URL", "retailmind.netlify.app")
    with pytest.raises(auth_api.AuthenticationError):
        auth_api._public_frontend_url("/login", "tok")
