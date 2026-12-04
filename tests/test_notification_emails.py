"""Account activity notifications. Provider HTTP calls are mocked; nothing is sent."""
from __future__ import annotations

from dataclasses import dataclass
from email.message import Message
import io
import json
import logging
import urllib.error

import pytest
from fastapi import HTTPException, Response
from starlette.requests import Request

from src.auth import api as auth_api
from src.auth import email as account_email
from src.auth.service import AuthenticationError, DeletedAccount

BREVO_ENV = {
    "BREVO_API_KEY": "xkeysib-test-placeholder-key",
    "BREVO_SENDER_EMAIL": "no-reply@retailmind.example",
    "BREVO_SENDER_NAME": "RetailMind AI",
    "FRONTEND_URL": "https://retailmind.example.netlify.app",
}
CLEARED = (
    "BREVO_API_KEY", "BREVO_SENDER_EMAIL", "BREVO_SENDER_NAME", "SUPPORT_EMAIL",
    "RESEND_API_KEY", "SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY", "SMTP_USERNAME",
    "SMTP_PASSWORD", "SMTP_FROM_EMAIL", "SMTP_FROM_NAME", "FRONTEND_URL",
    "RENDER", "SMTP_ALLOW_ON_RENDER",
)


class FakeResponse:
    def __init__(self, status: int = 201):
        self.status = status

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        return b'{"messageId":"<2026@retailmind>"}'


def _http_error(status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        account_email.BREVO_ENDPOINT, status, "error", Message(), io.BytesIO(b'{"message":"nope"}')
    )


@dataclass(frozen=True)
class FakeUser:
    id: int = 11
    email: str = "customer@example.com"
    full_name: str = "QA Customer"
    phone: str | None = None
    account_status: str = "active"
    session_version: int = 1
    created_at: object = None
    last_login_at: object = None


class FakeSession:
    id = "session-id"
    secret = "session-secret"


class FakeAction:
    raw = "verification-token-value"
    user = FakeUser()


@dataclass(frozen=True)
class FakeChallenge:
    email: str = FakeUser.email
    full_name: str = FakeUser.full_name
    code: str | None = "482913"
    existing_account: bool = False
    expires_at: object = None


class FakeAuthService:
    """Records audits and preserves the real route contracts."""

    def __init__(self, *, failures: int = 0, account_id: int | None = 11, reset_recipient: str | None = None):
        self.events: list[str] = []
        self.failures = failures
        self.account_id = account_id
        self.reset_recipient = reset_recipient
        self.issued: list[str] = []
        self.password_changes = 0
        self.deletions = 0
        self.discarded: list[str] = []

    def record_activity(self, user_id, event: str, status: str = "success") -> None:
        self.events.append(event)

    def record_login_failure(self, email: str) -> int | None:
        self.events.append("login_failed")
        return self.account_id

    def recent_failed_login_count(self, user_id: int, *, minutes: int = 15) -> int:
        return self.failures

    def issue_account_action_token(self, email: str, purpose: str, **kwargs) -> FakeAction | None:
        self.issued.append(purpose)
        return FakeAction()

    def register(self, full_name: str, email: str, phone, password: str) -> FakeUser:
        self.events.append("account_registered")
        return FakeUser(full_name=full_name, email=email.strip().casefold())

    def start_registration_otp(self, full_name: str, email: str, phone, password: str) -> FakeChallenge:
        """A pending registration: no account row, only a hashed code."""
        self.events.append("registration_code_issued")
        return FakeChallenge(full_name=full_name, email=email.strip().casefold())

    def discard_registration_otp(self, email: str) -> None:
        self.discarded.append(email)

    def begin_registration_otp_resend(self, email: str) -> FakeChallenge:
        self.events.append("registration_code_issued")
        return FakeChallenge(full_name=FakeUser.full_name, email=email.strip().casefold())

    def confirm_registration_otp_resend(self, attempt) -> bool:
        return True

    def abort_registration_otp_resend(self, attempt) -> bool:
        return True

    def consume_registration_send_budget(self, buckets):
        return True, 0

    def purge_expired_registration_otp_challenges(self) -> int:
        return 0

    def login(self, email: str, password: str) -> FakeUser:
        if password == "wrong":
            raise AuthenticationError("Invalid email or password.")
        return FakeUser()

    def create_user_session(self, user_id: int, lifetime_seconds: int = 28800) -> FakeSession:
        return FakeSession()

    def get_current_role(self, user_id: int) -> str:
        return "user"

    def reset_password_with_token(self, token: str, new_password: str) -> str:
        return self.reset_recipient or FakeUser.email

    def change_password(self, user_id: int, current_password: str, new_password: str) -> None:
        self.password_changes += 1

    def delete_own_account(self, user_id: int, current_password: str) -> DeletedAccount:
        self.deletions += 1
        return DeletedAccount(storage_keys=())


class FakeStorage:
    def delete(self, user_id: int, storage_key: str) -> None:
        return None


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    for name in CLEARED:
        monkeypatch.delenv(name, raising=False)
    auth_api._EMAIL_FAILED_AT = None
    auth_api._LOGIN_NOTICE_SENT.clear()
    auth_api._SECURITY_ALERT_SENT.clear()
    account_email._WARNED.clear()
    yield
    auth_api._EMAIL_FAILED_AT = None
    auth_api._LOGIN_NOTICE_SENT.clear()
    auth_api._SECURITY_ALERT_SENT.clear()
    account_email._WARNED.clear()


@pytest.fixture
def brevo_env(monkeypatch):
    for name, value in BREVO_ENV.items():
        monkeypatch.setenv(name, value)


def _capture(monkeypatch, *, status: int = 201) -> list[dict]:
    captured: list[dict] = []

    def fake_urlopen(request, timeout=None):
        captured.append(
            {
                "url": request.full_url,
                "method": request.get_method(),
                "headers": {key.lower(): value for key, value in request.header_items()},
                "body": json.loads(request.data.decode("utf-8")),
                "timeout": timeout,
            }
        )
        return FakeResponse(status)

    monkeypatch.setattr(account_email.urllib.request, "urlopen", fake_urlopen)
    return captured


def _use(monkeypatch, service: FakeAuthService) -> FakeAuthService:
    monkeypatch.setattr(auth_api, "auth_service", lambda: service)
    return service


def _http_request() -> Request:
    """Minimal ASGI request for the routes that charge the per-IP budget."""
    return Request({
        "type": "http", "method": "POST", "path": "/api/auth/register",
        "headers": [], "query_string": b"", "client": ("203.0.113.9", 54321),
        "server": ("testserver", 80), "scheme": "http", "http_version": "1.1",
    })


def test_registration_sends_the_verification_code_only(brevo_env, monkeypatch) -> None:
    """The code email replaces the old welcome+link pair: no account exists yet."""
    captured = _capture(monkeypatch)
    service = _use(monkeypatch, FakeAuthService())

    result = auth_api.register(
        auth_api.RegistrationRequest(full_name="QA Customer", email="customer@example.com", password="a-long-password-1"),
        _http_request(),
    )

    assert result["verification_required"] is True
    assert "user" not in result
    assert service.events == ["registration_code_issued"]
    assert service.discarded == []
    assert len(captured) == 1
    body = captured[0]["body"]
    assert body["subject"] == "Your RetailMind AI verification code"
    assert "482913" in body["textContent"]
    assert "5 minutes" in body["textContent"]
    assert "Welcome" not in body["subject"]
    assert body["to"] == [{"email": "customer@example.com"}]


def test_registration_code_email_is_branded_and_carries_no_token_link(brevo_env, monkeypatch) -> None:
    captured = _capture(monkeypatch)
    _use(monkeypatch, FakeAuthService())

    auth_api.register(
        auth_api.RegistrationRequest(full_name="QA Customer", email="customer@example.com", password="a-long-password-1"),
        _http_request(),
    )

    html = captured[0]["body"]["htmlContent"]
    assert "482913" in html
    assert "color:#1e5233" in html  # RetailMind green heading
    assert "Confirm your email address" in html
    assert "action=email-verification" not in html
    assert "token=" not in html
    assert "Welcome to RetailMind AI, QA Customer" not in html


def test_registration_discards_the_code_when_delivery_fails(monkeypatch) -> None:
    for name, value in BREVO_ENV.items():
        monkeypatch.setenv(name, value)
    service = _use(monkeypatch, FakeAuthService())
    monkeypatch.setattr(
        account_email.urllib.request, "urlopen", lambda request, timeout=None: (_ for _ in ()).throw(_http_error(500))
    )

    with pytest.raises(HTTPException) as error:
        auth_api.register(
            auth_api.RegistrationRequest(full_name="QA Customer", email="customer@example.com", password="a-long-password-1"),
            _http_request(),
        )

    assert error.value.status_code == 503
    assert "could not send" in error.value.detail
    # No account was created, and the unsent code is gone so a retry is immediate.
    assert "account_registered" not in service.events
    assert service.discarded == ["customer@example.com"]


def test_successful_login_sends_sign_in_notification(brevo_env, monkeypatch) -> None:
    captured = _capture(monkeypatch)
    service = _use(monkeypatch, FakeAuthService())

    auth_api.login(auth_api.LoginRequest(email="customer@example.com", password="correct"), Response())

    assert len(captured) == 1
    body = captured[0]["body"]
    assert body["subject"] == "New sign-in to your RetailMind AI account"
    assert "signed in to successfully" in body["textContent"]
    assert "Date and time" in body["textContent"]
    assert "UTC" in body["textContent"]
    assert body["to"] == [{"email": "customer@example.com"}]
    assert "account_email_sent" in service.events


def test_login_notification_is_throttled(brevo_env, monkeypatch) -> None:
    captured = _capture(monkeypatch)
    _use(monkeypatch, FakeAuthService())

    auth_api.login(auth_api.LoginRequest(email="customer@example.com", password="correct"), Response())
    auth_api.login(auth_api.LoginRequest(email="customer@example.com", password="correct"), Response())

    assert len(captured) == 1


def test_failed_login_sends_no_email(brevo_env, monkeypatch) -> None:
    captured = _capture(monkeypatch)
    _use(monkeypatch, FakeAuthService())

    with pytest.raises(HTTPException) as caught:
        auth_api.login(auth_api.LoginRequest(email="customer@example.com", password="wrong"), Response())

    assert caught.value.status_code == 401
    assert captured == []


def test_repeated_failed_logins_raise_a_security_alert(brevo_env, monkeypatch) -> None:
    captured = _capture(monkeypatch)
    _use(monkeypatch, FakeAuthService(failures=5))

    with pytest.raises(HTTPException):
        auth_api.login(auth_api.LoginRequest(email="customer@example.com", password="wrong"), Response())

    assert len(captured) == 1
    body = captured[0]["body"]
    assert body["subject"] == "Repeated sign-in attempts on your RetailMind AI account"
    assert "5 failed sign-in attempts" in body["textContent"]
    assert body["to"] == [{"email": "customer@example.com"}]


def test_unknown_account_failure_sends_no_alert(brevo_env, monkeypatch) -> None:
    captured = _capture(monkeypatch)
    _use(monkeypatch, FakeAuthService(failures=9, account_id=None))

    with pytest.raises(HTTPException):
        auth_api.login(auth_api.LoginRequest(email="nobody@example.com", password="wrong"), Response())

    assert captured == []


def test_failed_logins_cannot_be_used_to_enumerate(brevo_env, monkeypatch) -> None:
    _capture(monkeypatch)
    _use(monkeypatch, FakeAuthService(failures=9, account_id=None))
    with pytest.raises(HTTPException) as unknown:
        auth_api.login(auth_api.LoginRequest(email="nobody@example.com", password="wrong"), Response())

    auth_api._SECURITY_ALERT_SENT.clear()
    _use(monkeypatch, FakeAuthService(failures=9))
    with pytest.raises(HTTPException) as known:
        auth_api.login(auth_api.LoginRequest(email="customer@example.com", password="wrong"), Response())

    assert unknown.value.status_code == known.value.status_code == 401
    assert unknown.value.detail == known.value.detail


def test_password_change_sends_confirmation(brevo_env, monkeypatch) -> None:
    captured = _capture(monkeypatch)
    service = _use(monkeypatch, FakeAuthService())

    result = auth_api.update_password(
        auth_api.PasswordUpdate(current_password="old-password-1", new_password="new-password-12"),
        Response(),
        FakeUser(),
    )

    assert result["ok"] is True
    assert service.password_changes == 1
    body = captured[0]["body"]
    assert body["subject"] == "Your RetailMind AI password was changed"
    assert "Date and time" in body["textContent"]


def test_password_reset_confirmation_is_emailed(brevo_env, monkeypatch) -> None:
    captured = _capture(monkeypatch)
    _use(monkeypatch, FakeAuthService(reset_recipient="customer@example.com"))

    auth_api.confirm_password_reset(
        auth_api.PasswordResetConfirm(token="t" * 40, new_password="new-password-12")
    )

    assert captured[0]["body"]["subject"] == "Your RetailMind AI password was reset"
    assert captured[0]["body"]["to"] == [{"email": "customer@example.com"}]


def test_account_deletion_sends_confirmation(brevo_env, monkeypatch) -> None:
    captured = _capture(monkeypatch)
    service = _use(monkeypatch, FakeAuthService())
    monkeypatch.setattr(auth_api, "storage_from_environment", lambda root: FakeStorage())

    auth_api.delete_account(
        auth_api.AccountDeletionRequest(current_password="current-password-1", confirmation="DELETE MY ACCOUNT"),
        Response(),
        FakeUser(),
    )

    assert service.deletions == 1
    assert captured[0]["body"]["subject"] == "Your RetailMind AI account was deleted"


def test_brevo_is_preferred_and_uses_api_key_header(brevo_env, monkeypatch) -> None:
    monkeypatch.setenv("RESEND_API_KEY", "re_test_placeholder_key")
    captured = _capture(monkeypatch)

    assert account_email.email_provider() == "brevo"
    account_email.send_account_email(
        recipient="customer@example.com",
        subject="Subject",
        heading="Heading",
        body="Body text.",
    )

    request = captured[0]
    assert request["url"] == "https://api.brevo.com/v3/smtp/email"
    assert request["method"] == "POST"
    assert request["headers"]["api-key"] == "xkeysib-test-placeholder-key"
    assert request["timeout"] == account_email.BREVO_TIMEOUT_SECONDS
    assert request["body"]["sender"] == {"email": "no-reply@retailmind.example", "name": "RetailMind AI"}
    assert request["body"]["to"] == [{"email": "customer@example.com"}]


def test_brevo_failure_and_timeout_never_look_successful(brevo_env, monkeypatch, caplog) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(
        account_email.urllib.request, "urlopen", lambda request, timeout=None: (_ for _ in ()).throw(_http_error(401))
    )
    with pytest.raises(account_email.EmailDeliveryError) as rejected:
        account_email.send_account_email(recipient="c@example.com", subject="s", heading="h", body="b")
    assert str(rejected.value) == account_email.DELIVERY_FAILED
    assert "xkeysib-test-placeholder-key" not in caplog.text

    monkeypatch.setattr(
        account_email.urllib.request, "urlopen", lambda request, timeout=None: (_ for _ in ()).throw(TimeoutError("slow"))
    )
    with pytest.raises(account_email.EmailDeliveryError):
        account_email.send_account_email(recipient="c@example.com", subject="s", heading="h", body="b")


def test_brevo_requires_key_and_sender(monkeypatch) -> None:
    monkeypatch.setenv("BREVO_API_KEY", "xkeysib-test-placeholder-key")
    assert account_email.brevo_configured() is False
    assert account_email.email_provider() == "none"

    monkeypatch.setenv("BREVO_SENDER_EMAIL", "no-reply@retailmind.example")
    assert account_email.brevo_configured() is True


def test_support_line_only_when_a_real_address_is_configured(brevo_env, monkeypatch) -> None:
    captured = _capture(monkeypatch)
    account_email.send_account_email(recipient="c@example.com", subject="s", heading="h", body="b")
    assert "Need help?" not in captured[-1]["body"]["textContent"]

    monkeypatch.setenv("SUPPORT_EMAIL", "not-an-address")
    account_email.send_account_email(recipient="c@example.com", subject="s", heading="h", body="b")
    assert "Need help?" not in captured[-1]["body"]["textContent"]

    monkeypatch.setenv("SUPPORT_EMAIL", "support@retailmind.example")
    account_email.send_account_email(recipient="c@example.com", subject="s", heading="h", body="b")
    assert "support@retailmind.example" in captured[-1]["body"]["textContent"]
    assert "support@retailmind.example" in captured[-1]["body"]["htmlContent"]


def test_password_reset_does_not_reveal_whether_an_account_exists(brevo_env, monkeypatch) -> None:
    captured = _capture(monkeypatch)

    class NoAccountService(FakeAuthService):
        def issue_account_action_token(self, email: str, purpose: str, **kwargs) -> None:
            return None

    _use(monkeypatch, NoAccountService())
    unknown = auth_api.request_password_reset(auth_api.PasswordResetRequest(email="nobody@example.com"))
    assert captured == []

    _use(monkeypatch, FakeAuthService())
    known = auth_api.request_password_reset(auth_api.PasswordResetRequest(email="customer@example.com"))

    assert unknown == known
    assert len(captured) == 1
    assert "has been sent" not in known["message"].lower()


def test_notifications_never_change_the_api_response_when_provider_fails(brevo_env, monkeypatch) -> None:
    monkeypatch.setattr(
        account_email.urllib.request, "urlopen", lambda request, timeout=None: (_ for _ in ()).throw(_http_error(503))
    )
    service = _use(monkeypatch, FakeAuthService())

    result = auth_api.login(auth_api.LoginRequest(email="customer@example.com", password="correct"), Response())

    assert result["user"]["email"] == "customer@example.com"
    assert "account_email_failed" in service.events


def test_no_secret_leaks_into_notification_logs(brevo_env, monkeypatch, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(
        account_email.urllib.request, "urlopen", lambda request, timeout=None: (_ for _ in ()).throw(_http_error(500))
    )
    _use(monkeypatch, FakeAuthService())

    auth_api.login(auth_api.LoginRequest(email="customer@example.com", password="correct"), Response())

    assert "xkeysib-test-placeholder-key" not in caplog.text
    assert "customer@example.com" not in caplog.text


def test_render_ignores_smtp_unless_explicitly_allowed(monkeypatch) -> None:
    """A complete SMTP setup must not look usable on a host that blocks SMTP."""
    monkeypatch.setenv("RENDER", "true")
    _smtp_env(monkeypatch)

    assert account_email.smtp_settings_present() is True
    assert account_email.smtp_configured() is False
    assert account_email.email_provider() == "none"
    assert account_email.email_delivery_configured() is False
    assert account_email.email_status()["smtp_suppressed_on_render"] is True

    monkeypatch.setenv("SMTP_ALLOW_ON_RENDER", "1")
    assert account_email.smtp_configured() is True
    assert account_email.email_provider() == "smtp"


def test_unconfigured_email_reports_the_blocked_smtp_reason(monkeypatch) -> None:
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USERNAME", "mailer")
    monkeypatch.setenv("SMTP_PASSWORD", "placeholder-password")
    monkeypatch.setenv("SMTP_FROM_EMAIL", "no-reply@retailmind.example")
    monkeypatch.setenv("FRONTEND_URL", "https://retailmind.example.netlify.app")

    with pytest.raises(HTTPException) as refused:
        auth_api._require_account_email()

    assert refused.value.status_code == 503
    assert "Render blocks outbound SMTP" in refused.value.detail
    assert "placeholder-password" not in refused.value.detail


def test_brevo_sender_fallback_is_warned_once(monkeypatch, caplog) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setenv("BREVO_API_KEY", "xkeysib-test-placeholder-key")
    monkeypatch.setenv("SMTP_FROM_EMAIL", "no-reply@retailmind.example")

    assert account_email.brevo_configured() is True
    assert account_email.brevo_sender_source() == "shared"
    account_email._brevo_sender()
    account_email._brevo_sender()

    assert caplog.text.count("BREVO_SENDER_EMAIL is not set") == 1
    assert "xkeysib-test-placeholder-key" not in caplog.text


def test_email_status_reports_no_addresses_or_keys(brevo_env) -> None:
    status = account_email.email_status()

    assert status == {
        "provider": "brevo",
        "configured": True,
        "brevo": True,
        "resend": False,
        "smtp": False,
        "brevo_sender_source": "brevo",
        "smtp_suppressed_on_render": False,
    }
    assert "no-reply@retailmind.example" not in json.dumps(status)
    assert "xkeysib-test-placeholder-key" not in json.dumps(status)


def test_rejection_log_explains_the_likely_cause(brevo_env, monkeypatch, caplog) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(
        account_email.urllib.request, "urlopen", lambda request, timeout=None: (_ for _ in ()).throw(_http_error(400))
    )

    with pytest.raises(account_email.EmailDeliveryError):
        account_email.send_account_email(recipient="c@example.com", subject="s", heading="h", body="b")

    assert "Brevo rejected account email: HTTP 400" in caplog.text
    assert "BREVO_SENDER_EMAIL" in caplog.text
    assert "xkeysib-test-placeholder-key" not in caplog.text
    assert "c@example.com" not in caplog.text


def test_failed_notice_trips_the_account_email_gate(brevo_env, monkeypatch) -> None:
    monkeypatch.setattr(
        account_email.urllib.request, "urlopen", lambda request, timeout=None: (_ for _ in ()).throw(_http_error(503))
    )
    _use(monkeypatch, FakeAuthService())

    auth_api.login(auth_api.LoginRequest(email="customer@example.com", password="correct"), Response())

    assert auth_api._EMAIL_FAILED_AT is not None
    with pytest.raises(HTTPException) as refused:
        auth_api.request_password_reset(auth_api.PasswordResetRequest(email="customer@example.com"))
    assert refused.value.status_code == 503
    assert "temporarily unavailable" in refused.value.detail


def test_successful_notice_clears_the_gate(brevo_env, monkeypatch) -> None:
    auth_api._note_email_delivery(False)
    captured = _capture(monkeypatch)
    _use(monkeypatch, FakeAuthService())

    auth_api.login(auth_api.LoginRequest(email="customer@example.com", password="correct"), Response())

    assert len(captured) == 1
    assert auth_api._EMAIL_FAILED_AT is None


# --- Render detection ------------------------------------------------------
# Render documents RENDER as always the string "true" on every service. These
# tests pin how that flag is read and what each configuration resolves to when
# RENDER is actually set, because a local run without RENDER looks different.
SMTP_ENV = {
    "SMTP_HOST": "smtp.example.com",
    "SMTP_PORT": "587",
    "SMTP_USERNAME": "mailer",
    "SMTP_PASSWORD": "placeholder-password",
    "SMTP_FROM_EMAIL": "no-reply@retailmind.example",
}


def _smtp_env(monkeypatch) -> None:
    for name, value in SMTP_ENV.items():
        monkeypatch.setenv(name, value)


def test_on_render_reads_only_affirmative_values(monkeypatch) -> None:
    for value in ("true", "TRUE", "True", "1", "yes", "on"):
        monkeypatch.setenv("RENDER", value)
        assert account_email.on_render() is True, value
    for value in ("", "false", "FALSE", "0", "no", "off"):
        monkeypatch.setenv("RENDER", value)
        assert account_email.on_render() is False, value
    monkeypatch.delenv("RENDER")
    assert account_email.on_render() is False


@pytest.mark.parametrize(
    "case,brevo_key,brevo_sender,allow_smtp,expected_provider,expected_sender_source",
    [
        ("brevo-and-smtp-configured", True, True, False, "brevo", "brevo"),
        ("smtp-only", False, False, False, "none", "none"),
        ("brevo-key-without-brevo-sender", True, False, False, "brevo", "shared"),
        ("smtp-allowed-on-render", False, False, True, "smtp", "none"),
    ],
)
def test_render_provider_matrix(
    monkeypatch, caplog, case, brevo_key, brevo_sender, allow_smtp, expected_provider, expected_sender_source
) -> None:
    # INFO captures the "provider: brevo (HTTPS API)" line as well as warnings.
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("RENDER", "true")
    _smtp_env(monkeypatch)
    if brevo_key:
        monkeypatch.setenv("BREVO_API_KEY", "xkeysib-test-placeholder-key")
    if brevo_sender:
        monkeypatch.setenv("BREVO_SENDER_EMAIL", "no-reply@retailmind.example")
    if allow_smtp:
        monkeypatch.setenv("SMTP_ALLOW_ON_RENDER", "1")

    status = account_email.email_status()

    assert status["provider"] == expected_provider, case
    assert status["configured"] == (expected_provider != "none"), case
    assert status["smtp"] == (expected_provider == "smtp"), case
    assert status["smtp_suppressed_on_render"] == (not allow_smtp), case
    assert status["brevo_sender_source"] == expected_sender_source, case
    assert account_email.log_email_configuration() == expected_provider, case

    if case == "brevo-and-smtp-configured":
        assert "Account email provider: brevo (HTTPS API)" in caplog.text
        assert "SMTP settings are present but ignored because Render blocks outbound SMTP" in caplog.text
    elif case == "smtp-only":
        assert "Account email is NOT configured" in caplog.text
        assert "ignored because Render blocks outbound SMTP" in caplog.text
    elif case == "brevo-key-without-brevo-sender":
        assert "BREVO_SENDER_EMAIL is not set" in caplog.text
    else:
        assert "SMTP because SMTP_ALLOW_ON_RENDER is set" in caplog.text

    assert "xkeysib-test-placeholder-key" not in caplog.text
    assert "placeholder-password" not in caplog.text
    assert "no-reply@retailmind.example" not in caplog.text


def test_smtp_without_render_is_not_suppressed_and_the_log_says_so(monkeypatch, caplog) -> None:
    """Reproduces the local smoke test: RENDER unset, SMTP complete."""
    caplog.set_level(logging.WARNING)
    _smtp_env(monkeypatch)

    status = account_email.email_status()
    assert account_email.on_render() is False
    assert status["provider"] == "smtp"
    assert status["smtp_suppressed_on_render"] is False
    assert account_email.log_email_configuration() == "smtp"

    assert "not on Render" in caplog.text
    assert "ignored because Render" not in caplog.text


def test_render_with_brevo_sends_over_https_instead_of_smtp(monkeypatch) -> None:
    monkeypatch.setenv("RENDER", "true")
    _smtp_env(monkeypatch)
    monkeypatch.setenv("BREVO_API_KEY", "xkeysib-test-placeholder-key")
    monkeypatch.setenv("BREVO_SENDER_EMAIL", "no-reply@retailmind.example")
    captured = _capture(monkeypatch)

    account_email.send_account_email(recipient="c@example.com", subject="s", heading="h", body="b")

    assert len(captured) == 1
    assert captured[0]["url"] == account_email.BREVO_ENDPOINT
    assert captured[0]["headers"]["api-key"] == "xkeysib-test-placeholder-key"
