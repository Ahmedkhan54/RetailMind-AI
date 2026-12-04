"""Email-OTP registration: policy, state machine and API contract.

No MySQL server is contacted: the service tests use a scripted fake cursor and
the API tests replace the service with a stub. The OTP itself never appears in
a response body or a log record in any of these tests.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import Response
from pydantic import ValidationError
from starlette.requests import Request

from src.auth import api as auth_api
from src.auth import otp as otp_policy
from src.auth.service import AuthService, AuthenticationError, UserProfile

NOW = datetime(2026, 1, 1, 12, 0, 0)


# --- policy ----------------------------------------------------------------


def test_generated_codes_are_six_numeric_digits():
    codes = {otp_policy.generate_otp() for _ in range(200)}
    assert all(len(code) == 6 and code.isdigit() for code in codes)
    assert len(codes) > 150  # not a constant and not a short cycle


def test_only_a_salted_hash_is_stored_and_it_verifies():
    code = "042317"
    salt = otp_policy.new_salt()
    digest = otp_policy.hash_otp(code, salt)
    assert code not in digest
    assert len(digest) == 64
    assert otp_policy.verify_otp(code, salt, digest) is True
    assert otp_policy.verify_otp("999999", salt, digest) is False
    assert otp_policy.hash_otp(code, otp_policy.new_salt()) != digest


def test_otp_normalisation_accepts_spacing_and_rejects_wrong_shapes():
    assert otp_policy.normalise_otp(" 123 456 ") == "123456"
    assert otp_policy.normalise_otp("123-456") == "123456"
    assert otp_policy.normalise_otp("12345") is None
    assert otp_policy.normalise_otp("1234567") is None
    assert otp_policy.normalise_otp("12345a") is None
    assert otp_policy.normalise_otp(None) is None


def test_expiry_is_five_minutes_and_single_boundary():
    expiry = otp_policy.challenge_expiry(NOW)
    assert expiry == NOW + timedelta(minutes=5)
    assert otp_policy.is_expired(expiry, expiry - timedelta(seconds=1)) is False
    assert otp_policy.is_expired(expiry, expiry) is True


def test_resend_cooldown_blocks_for_sixty_seconds():
    state = otp_policy.SendState(sends=1, window_started_at=NOW, last_sent_at=NOW)
    assert otp_policy.send_allowed(state, NOW + timedelta(seconds=30)) is False
    assert otp_policy.cooldown_remaining_seconds(NOW, NOW + timedelta(seconds=30)) == 30
    assert otp_policy.send_allowed(state, NOW + timedelta(seconds=61)) is True


def test_at_most_five_sends_per_hour_then_the_window_resets():
    state = otp_policy.SendState(sends=5, window_started_at=NOW, last_sent_at=NOW)
    assert otp_policy.send_allowed(state, NOW + timedelta(minutes=2)) is False
    later = NOW + timedelta(hours=1, minutes=1)
    assert otp_policy.send_allowed(state, later) is True
    reset = otp_policy.next_send_state(state, later)
    assert reset.sends == 1
    assert reset.window_started_at == later


def test_fifth_wrong_attempt_locks_the_challenge():
    attempts = 0
    for expected in (1, 2, 3, 4):
        attempts, locked = otp_policy.register_attempt(attempts)
        assert attempts == expected and locked is False
    attempts, locked = otp_policy.register_attempt(attempts)
    assert attempts == otp_policy.OTP_MAX_ATTEMPTS and locked is True


# --- verification state machine (scripted fake database) ------------------


class FakeCursor:
    def __init__(self, state: dict):
        self.state = state
        self.calls: list[tuple[str, tuple]] = []
        self.last = ""
        self.rowcount = 1

    def execute(self, query: str, params: tuple = ()) -> None:
        self.calls.append((query, params))
        self.last = query

    def fetchone(self):
        if "FROM registration_otp_challenges" in self.last:
            return self.state.get("challenge")
        if self.last.startswith("SELECT id FROM users"):
            return self.state.get("existing_user")
        if "SELECT id, email, full_name" in self.last:
            return self.state.get("created_user")
        return None

    def close(self) -> None:
        pass


class FakeConnection:
    def __init__(self, state: dict):
        self.cursor_obj = FakeCursor(state)
        self.committed = 0
        self.rolled_back = 0

    def cursor(self, **kwargs):
        return self.cursor_obj

    def commit(self) -> None:
        self.committed += 1

    def rollback(self) -> None:
        self.rolled_back += 1

    def close(self) -> None:
        pass


def _challenge(**overrides):
    code = overrides.pop("code", "123456")
    salt = otp_policy.new_salt()
    row = {
        "id": 11,
        "full_name": "Pending Person",
        "phone": None,
        "password_hash": "$argon2id$fake",
        "otp_salt": salt,
        "otp_hash": otp_policy.hash_otp(code, salt),
        "attempts": 0,
        "sends": 1,
        "window_started_at": datetime.now(timezone.utc).replace(tzinfo=None),
        "last_sent_at": datetime.now(timezone.utc).replace(tzinfo=None),
        "expires_at": datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5),
    }
    row.update(overrides)
    return row


def test_correct_code_creates_the_account_only_at_verification():
    state = {
        "challenge": _challenge(),
        "existing_user": None,
        "created_user": {
            "id": 42, "email": "new@example.com", "full_name": "Pending Person",
            "phone": None, "account_status": "active", "session_version": 1,
            "created_at": None, "last_login_at": None,
        },
    }
    connection = FakeConnection(state)
    service = AuthService(lambda: connection)

    profile = service.verify_registration_otp("new@example.com", "123456")

    assert isinstance(profile, UserProfile) and profile.id == 42
    executed = [query for query, _ in connection.cursor_obj.calls]
    assert any(query.startswith("INSERT INTO users") for query in executed)
    assert any(query.startswith("DELETE FROM registration_otp_challenges") for query in executed)
    insert_index = next(i for i, query in enumerate(executed) if query.startswith("INSERT INTO users"))
    verify_index = next(i for i, query in enumerate(executed) if "FROM registration_otp_challenges" in query)
    assert verify_index < insert_index
    assert connection.committed == 1


def test_wrong_code_increments_attempts_and_creates_nothing():
    state = {"challenge": _challenge(code="111111"), "existing_user": None}
    connection = FakeConnection(state)
    service = AuthService(lambda: connection)

    with pytest.raises(AuthenticationError, match="incorrect"):
        service.verify_registration_otp("new@example.com", "222222")

    executed = [query for query, _ in connection.cursor_obj.calls]
    assert not any(query.startswith("INSERT INTO users") for query in executed)
    assert any(query.startswith("UPDATE registration_otp_challenges SET attempts") for query in executed)
    assert connection.committed == 1


def test_fifth_wrong_code_locks_and_deletes_the_challenge():
    state = {"challenge": _challenge(code="111111", attempts=4), "existing_user": None}
    connection = FakeConnection(state)
    service = AuthService(lambda: connection)

    with pytest.raises(AuthenticationError, match="Too many"):
        service.verify_registration_otp("new@example.com", "222222")

    executed = [query for query, _ in connection.cursor_obj.calls]
    assert any(query.startswith("DELETE FROM registration_otp_challenges") for query in executed)
    assert not any(query.startswith("INSERT INTO users") for query in executed)


def test_expired_code_is_rejected_before_any_account_write():
    expired = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
    state = {"challenge": _challenge(expires_at=expired), "existing_user": None}
    connection = FakeConnection(state)
    service = AuthService(lambda: connection)

    with pytest.raises(AuthenticationError, match="expired"):
        service.verify_registration_otp("new@example.com", "123456")

    executed = [query for query, _ in connection.cursor_obj.calls]
    assert not any(query.startswith("INSERT INTO users") for query in executed)


def test_reused_code_fails_because_the_challenge_is_gone():
    state = {"challenge": None, "existing_user": None}
    connection = FakeConnection(state)
    service = AuthService(lambda: connection)

    with pytest.raises(AuthenticationError, match="invalid or has expired"):
        service.verify_registration_otp("new@example.com", "123456")
    assert connection.rolled_back == 1


# --- API contract (endpoint functions called directly, no HTTP server) -----


def _http_request(ip: str = "203.0.113.9") -> Request:
    """A minimal ASGI request; the routes only read the client address."""
    return Request({
        "type": "http", "method": "POST", "path": "/api/auth/register",
        "headers": [], "query_string": b"", "client": (ip, 54321),
        "server": ("testserver", 80), "scheme": "http", "http_version": "1.1",
    })


class StubService:
    def __init__(self, challenge=None, user=None, error=None):
        self.challenge = challenge
        self.user = user
        self.error = error
        self.calls: list[tuple[str, tuple]] = []
        self.discarded: list[str] = []

    def start_registration_otp(self, *args):
        self.calls.append(("start", args))
        if self.error:
            raise self.error
        return self.challenge

    def begin_registration_otp_resend(self, email):
        self.calls.append(("resend", (email,)))
        if self.error:
            raise self.error
        return self.challenge

    def confirm_registration_otp_resend(self, attempt):
        self.calls.append(("confirm", (attempt.email,)))
        return True

    def abort_registration_otp_resend(self, attempt):
        self.calls.append(("abort", (attempt.email,)))
        return True

    def consume_registration_send_budget(self, buckets):
        self.calls.append(("budget", tuple(bucket for bucket, _, _ in buckets)))
        return True, 0

    def purge_expired_registration_otp_challenges(self):
        self.calls.append(("purge", ()))
        return 0

    def verify_registration_otp(self, email, otp):
        self.calls.append(("verify", (email, otp)))
        if self.error:
            raise self.error
        return self.user

    def discard_registration_otp(self, email):
        self.discarded.append(email)

    def record_activity(self, user_id, event, status="success"):
        return None

    def create_user_session(self, user_id, lifetime):
        return SimpleNamespace(id="6f1a3e9c-1111-4a2b-9d3c-1a2b3c4d5e6f", secret="session-secret")

    def get_current_role(self, user_id):
        return "user"


class Captured:
    def __init__(self):
        self.otp: list[dict] = []
        self.notices: list[dict] = []


@pytest.fixture()
def captured(monkeypatch):
    store = Captured()

    def fake_send_otp(*, recipient, code, expires_minutes):
        store.otp.append({"recipient": recipient, "code": code, "expires": expires_minutes})

    def fake_send_notice(**kwargs):
        store.notices.append(kwargs)
        return True

    monkeypatch.setattr(auth_api, "send_registration_otp", fake_send_otp)
    monkeypatch.setattr(auth_api, "send_account_email", fake_send_notice)
    monkeypatch.setattr(auth_api, "email_delivery_configured", lambda: True)
    # The shared mail gate also insists that email links have a public origin;
    # OTP messages carry no link, but the gate is kept intact.
    monkeypatch.setattr(auth_api, "_public_frontend_url", lambda path, purpose: "https://example.test" + path)
    # The delivery-health flag is process-wide; clear a failure recorded by an
    # earlier test so it cannot mask this one.
    auth_api._note_email_delivery(True)
    return store


def _install(monkeypatch, service: StubService) -> None:
    monkeypatch.setattr(auth_api, "auth_service", lambda: service)


def _registration_request():
    return auth_api.RegistrationRequest(
        full_name="New Person", email="new@example.com",
        phone=None, password="a-long-password-123",
    )


def test_register_starts_verification_without_creating_a_session(monkeypatch, captured):
    service = StubService(challenge=SimpleNamespace(
        email="new@example.com", full_name="New Person", code="482913", existing_account=False,
    ))
    _install(monkeypatch, service)

    body = auth_api.register(_registration_request(), _http_request())

    assert body["verification_required"] is True
    assert captured.otp[0]["code"] == "482913"
    assert "482913" not in str(body)


def test_email_delivery_failure_discards_the_challenge_and_returns_503(monkeypatch, captured):
    service = StubService(challenge=SimpleNamespace(
        email="new@example.com", full_name="New Person", code="482913", existing_account=False,
    ))
    _install(monkeypatch, service)

    def failing_send(**kwargs):
        raise auth_api.EmailDeliveryError("Email delivery is temporarily unavailable.")

    monkeypatch.setattr(auth_api, "send_registration_otp", failing_send)

    with pytest.raises(auth_api.HTTPException) as raised:
        auth_api.register(_registration_request(), _http_request())

    assert raised.value.status_code == 503
    assert service.discarded == ["new@example.com"]
    assert captured.otp == []


def test_existing_email_gets_the_same_response_and_a_notice_not_a_code(monkeypatch, captured):
    service = StubService(challenge=SimpleNamespace(
        email="known@example.com", full_name="Known", code=None, existing_account=True,
    ))
    _install(monkeypatch, service)

    body = auth_api.register(auth_api.RegistrationRequest(
        full_name="Known", email="known@example.com",
        phone=None, password="a-long-password-123",
    ), _http_request())

    assert body["verification_required"] is True
    assert captured.otp == []
    assert captured.notices and "already" in captured.notices[0]["subject"].lower()


def test_verify_creates_the_session_cookie_and_welcome_notice(monkeypatch, captured):
    user = UserProfile(
        id=42, email="new@example.com", full_name="New Person", phone=None,
        account_status="active", session_version=1, created_at=None, last_login_at=None,
    )
    service = StubService(user=user)
    _install(monkeypatch, service)
    response = Response()

    body = auth_api.verify_registration(
        auth_api.RegistrationVerifyRequest(email="new@example.com", otp="482913"), response,
    )

    assert "retailmind_session" in response.headers.get("set-cookie", "")
    assert service.calls == [("verify", ("new@example.com", "482913"))]
    assert body["user"]["email"] == "new@example.com"
    assert captured.notices and "welcome" in captured.notices[0]["subject"].lower()


def test_wrong_or_expired_code_returns_an_error_without_a_cookie(monkeypatch, captured):
    service = StubService(error=AuthenticationError("That code is incorrect. Check the email and try again."))
    _install(monkeypatch, service)
    response = Response()

    with pytest.raises(auth_api.HTTPException) as raised:
        auth_api.verify_registration(
            auth_api.RegistrationVerifyRequest(email="new@example.com", otp="000000"), response,
        )

    assert raised.value.status_code == 422
    assert "set-cookie" not in response.headers
    assert "incorrect" in raised.value.detail


def test_otp_shape_is_validated_before_it_reaches_the_service(monkeypatch, captured):
    service = StubService()
    _install(monkeypatch, service)

    with pytest.raises(ValidationError):
        auth_api.RegistrationVerifyRequest(email="new@example.com", otp="12345")
    assert service.calls == []


def test_resend_is_generic_and_never_echoes_the_code(monkeypatch, captured):
    service = StubService(challenge=SimpleNamespace(
        email="new@example.com", full_name="New Person", code="778811",
    ))
    _install(monkeypatch, service)

    body = auth_api.resend_registration_code(
        auth_api.RegistrationEmailRequest(email="new@example.com"), _http_request(),
    )

    assert captured.otp[0]["code"] == "778811"
    assert "778811" not in str(body)
    assert body["resend_after_seconds"] >= 60


def test_cooldown_response_reports_the_wait_and_sends_nothing(monkeypatch, captured):
    service = StubService(challenge=SimpleNamespace(
        email="new@example.com", full_name="New Person", code=None, retry_after_seconds=37,
    ))
    _install(monkeypatch, service)

    body = auth_api.resend_registration_code(
        auth_api.RegistrationEmailRequest(email="new@example.com"), _http_request(),
    )

    assert captured.otp == []
    assert body["resend_after_seconds"] == 60


def test_otp_is_never_written_to_logs(monkeypatch, captured, caplog):
    service = StubService(challenge=SimpleNamespace(
        email="new@example.com", full_name="New Person", code="909090", existing_account=False,
    ))
    _install(monkeypatch, service)
    with caplog.at_level("DEBUG"):
        auth_api.register(_registration_request(), _http_request())
    assert "909090" not in caplog.text
