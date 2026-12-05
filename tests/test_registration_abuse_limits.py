"""Registration abuse limits, resend safety and challenge retention.

No MySQL server is contacted: the service tests use stateful fake cursors and the
route tests replace the service with a stub. No email is sent.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.auth import api as auth_api
from src.auth import otp as otp_policy
from src.auth import service as auth_service_module
from src.auth.service import AuthService, AuthenticationError, ResendAttempt


NOW = datetime(2026, 1, 1, 12, 0, 0)


# --- fixed window policy ---------------------------------------------------


def test_a_fresh_window_allows_one_and_counts_up():
    counter, allowed = otp_policy.consume_window(None, NOW, limit=3, window_seconds=3600)
    assert allowed is True and counter.count == 1 and counter.window_started_at == NOW

    counter, allowed = otp_policy.consume_window(counter, NOW + timedelta(seconds=5), limit=3, window_seconds=3600)
    assert allowed is True and counter.count == 2
    assert counter.window_started_at == NOW


def test_the_limit_blocks_without_extending_the_window():
    state = otp_policy.WindowCounter(count=3, window_started_at=NOW)
    counter, allowed = otp_policy.consume_window(state, NOW + timedelta(minutes=1), limit=3, window_seconds=3600)
    assert allowed is False
    assert counter == state  # a refused attempt must not push the reset further out
    assert otp_policy.window_reset_seconds(state, NOW + timedelta(minutes=1), 3600) == 3540


def test_a_fully_elapsed_window_starts_again():
    state = otp_policy.WindowCounter(count=3, window_started_at=NOW)
    counter, allowed = otp_policy.consume_window(state, NOW + timedelta(hours=1), limit=3, window_seconds=3600)
    assert allowed is True and counter.count == 1
    assert counter.window_started_at == NOW + timedelta(hours=1)


# --- durable budget --------------------------------------------------------


class _BudgetCursor:
    """Models the small ``registration_send_limits`` table."""

    def __init__(self, rows: dict[str, dict] | None = None, fail: bool = False):
        self.rows = {key: dict(value) for key, value in (rows or {}).items()}
        self.fail = fail
        self.calls: list[tuple[str, tuple]] = []
        self.last = ""
        self.rowcount = 0
        self._selected: dict | None = None

    def execute(self, query: str, params: tuple = ()) -> None:
        self.calls.append((query, params))
        self.last = query
        if self.fail:
            raise RuntimeError("registration_send_limits is missing")
        if query.startswith("INSERT IGNORE INTO registration_send_limits"):
            bucket, window = params
            self.rows.setdefault(bucket, {"window_started_at": window, "sends": 0})
        elif query.startswith("SELECT window_started_at, sends FROM registration_send_limits"):
            self._selected = self.rows.get(params[0])
        elif query.startswith("UPDATE registration_send_limits"):
            window, sends, bucket = params
            self.rows[bucket] = {"window_started_at": window, "sends": sends}
            self.rowcount = 1

    def fetchone(self):
        return dict(self._selected) if self._selected is not None else None

    def close(self) -> None:
        pass


class _Connection:
    def __init__(self, cursor):
        self.cursor_obj = cursor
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


def _service(cursor):
    connection = _Connection(cursor)
    return AuthService(lambda: connection), connection


def test_budget_charges_the_bucket_and_commits():
    cursor = _BudgetCursor()
    service, connection = _service(cursor)

    allowed, retry_after = service.consume_registration_send_budget([("ip:203.0.113.9", 10, 3600)])

    assert allowed is True and retry_after == 0
    assert cursor.rows["ip:203.0.113.9"]["sends"] == 1
    assert connection.committed == 1


def test_budget_refuses_at_the_limit_and_reports_the_wait():
    cursor = _BudgetCursor({"ip:203.0.113.9": {
        "window_started_at": datetime.now(timezone.utc).replace(tzinfo=None),
        "sends": 10,
    }})
    service, connection = _service(cursor)

    allowed, retry_after = service.consume_registration_send_budget([("ip:203.0.113.9", 10, 3600)])

    assert allowed is False
    assert 0 < retry_after <= 3600
    assert connection.committed == 0
    assert not any(query.startswith("UPDATE registration_send_limits") for query, _ in cursor.calls)


def test_budget_is_all_or_nothing_across_buckets():
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cursor = _BudgetCursor({"global:registration-otp": {"window_started_at": now, "sends": 120}})
    service, connection = _service(cursor)

    allowed, _ = service.consume_registration_send_budget([
        ("ip:203.0.113.9", 10, 3600),
        ("global:registration-otp", 120, 3600),
    ])

    # The IP unit charged first is rolled back (the fake records the rollback
    # rather than reverting its own rows), so a refused request cannot leak it.
    assert allowed is False
    assert connection.rolled_back == 1
    assert connection.committed == 0
    assert any(
        query.startswith("UPDATE registration_send_limits") and params[2] == "ip:203.0.113.9"
        for query, params in cursor.calls
    )


def test_budget_fails_open_when_the_limit_table_is_unavailable(caplog):
    cursor = _BudgetCursor(fail=True)
    service, _ = _service(cursor)

    allowed, _ = service.consume_registration_send_budget([("ip:203.0.113.9", 10, 3600)])

    # A missing migration must not take registration down; the per-address cap
    # in the challenge table still applies.
    assert allowed is True


# --- resend keeps the delivered code valid ---------------------------------


class _ChallengeCursor:
    """Models one ``registration_otp_challenges`` row and records every write."""

    def __init__(self, challenge: dict | None, deny: bool = False):
        self.challenge = challenge
        self.deny = deny
        self.calls: list[tuple[str, tuple]] = []
        self.updates: list[tuple[str, tuple]] = []
        self.last = ""
        self.rowcount = 1

    def execute(self, query: str, params: tuple = ()) -> None:
        self.calls.append((query, params))
        self.last = query
        if query.startswith("UPDATE registration_otp_challenges") or query.startswith("INSERT INTO audit_logs"):
            self.updates.append((query, params))
        if query.startswith("DELETE FROM registration_otp_challenges"):
            self.challenge = None

    def fetchone(self):
        if "FROM registration_otp_challenges" in self.last:
            return dict(self.challenge) if self.challenge else None
        return None

    def close(self) -> None:
        pass


def _row(code: str = "123456", *, sends: int = 1, last_sent_at: datetime | None = None, attempts: int = 0) -> dict:
    salt = otp_policy.new_salt()
    return {
        "id": 11,
        "full_name": "Pending Person",
        "phone": None,
        "password_hash": "$argon2id$fake",
        "otp_salt": salt,
        "otp_hash": otp_policy.hash_otp(code, salt),
        "attempts": attempts,
        "sends": sends,
        "window_started_at": datetime.now(timezone.utc).replace(tzinfo=None),
        "last_sent_at": last_sent_at or datetime.now(timezone.utc).replace(tzinfo=None),
        "expires_at": datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5),
    }


def test_begin_resend_charges_the_send_but_keeps_the_old_hash():
    row = _row("123456", last_sent_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5))
    original = dict(row)
    cursor = _ChallengeCursor(row)
    service, _ = _service(cursor)

    attempt = service.begin_registration_otp_resend("pending@example.com")

    assert attempt.code and len(attempt.code) == 6
    assert attempt.sends == original["sends"] + 1
    # The hash on disk is untouched, so the code already in the inbox still works.
    assert otp_policy.verify_otp("123456", original["otp_salt"], original["otp_hash"]) is True
    assert not any("otp_hash" in query for query, _ in cursor.updates)


def test_confirm_resend_replaces_the_code_only_after_delivery():
    row = _row("123456", last_sent_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5))
    cursor = _ChallengeCursor(row)
    service, _ = _service(cursor)
    attempt = service.begin_registration_otp_resend("pending@example.com")

    # Make the stored row reflect the charge the service just committed.
    row["sends"] = attempt.sends
    row["last_sent_at"] = attempt.issued_at

    assert service.confirm_registration_otp_resend(attempt) is True
    stored = [params for query, params in cursor.updates if "otp_salt = %s" in query][0]
    new_salt, new_hash = stored[0], stored[1]
    assert otp_policy.verify_otp(attempt.code, new_salt, new_hash) is True
    assert otp_policy.verify_otp("123456", new_salt, new_hash) is False
    assert stored[3] == row["id"]


def test_confirm_resend_never_overwrites_a_row_that_changed():
    row = _row("123456", last_sent_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5))
    cursor = _ChallengeCursor(row)
    service, _ = _service(cursor)
    attempt = service.begin_registration_otp_resend("pending@example.com")

    # A concurrent verify/resend advanced the row while the mail was in flight.
    row["sends"] = attempt.sends + 7

    assert service.confirm_registration_otp_resend(attempt) is False
    assert not any("otp_salt = %s" in query for query, _ in cursor.updates)


def test_abort_restores_the_cooldown_and_the_hourly_unit():
    previous = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=10)
    row = _row("123456", last_sent_at=previous)
    cursor = _ChallengeCursor(row)
    service, _ = _service(cursor)
    attempt = service.begin_registration_otp_resend("pending@example.com")

    row["sends"] = attempt.sends
    row["last_sent_at"] = attempt.issued_at

    assert service.abort_registration_otp_resend(attempt) is True
    query, params = [entry for entry in cursor.updates if "GREATEST" in entry[0]][0]
    assert "sends - 1" in query
    assert params[0].replace(microsecond=0) == previous.replace(microsecond=0)
    assert not any("otp_hash" in query for query, _ in cursor.updates)


def test_abort_without_a_previous_send_does_not_impose_a_cooldown():
    row = _row("123456")
    row["last_sent_at"] = None  # first send in this window
    cursor = _ChallengeCursor(row)
    service, _ = _service(cursor)
    attempt = service.begin_registration_otp_resend("pending@example.com")

    assert attempt.previous_last_sent_at is None
    row["sends"] = attempt.sends
    row["last_sent_at"] = attempt.issued_at
    assert service.abort_registration_otp_resend(attempt) is True

    _, params = [entry for entry in cursor.updates if "GREATEST" in entry[0]][0]
    restored = params[0].replace(microsecond=0)
    assert restored == attempt.issued_at - timedelta(seconds=otp_policy.OTP_RESEND_COOLDOWN_SECONDS)


def test_begin_resend_honours_the_cooldown_without_writing():
    row = _row("123456", last_sent_at=datetime.now(timezone.utc).replace(tzinfo=None))
    cursor = _ChallengeCursor(row)
    service, _ = _service(cursor)

    attempt = service.begin_registration_otp_resend("pending@example.com")

    assert attempt.code is None
    assert 0 < attempt.retry_after_seconds <= otp_policy.OTP_RESEND_COOLDOWN_SECONDS
    assert not any(query.startswith("UPDATE registration_otp_challenges") for query, _ in cursor.calls)


def test_begin_resend_without_a_pending_challenge_is_silent():
    cursor = _ChallengeCursor(None)
    service, _ = _service(cursor)

    attempt = service.begin_registration_otp_resend("nobody@example.com")

    assert attempt.code is None and attempt.retry_after_seconds == 0


# --- retention -------------------------------------------------------------


class _PurgeCursor:
    def __init__(self, batches: list[int]):
        self.batches = list(batches)
        self.calls: list[tuple[str, tuple]] = []
        self.last = ""
        self.rowcount = 0

    def execute(self, query: str, params: tuple = ()) -> None:
        self.calls.append((query, params))
        self.last = query
        if query.startswith("DELETE FROM registration_otp_challenges"):
            self.rowcount = self.batches.pop(0) if self.batches else 0
        else:
            self.rowcount = 0

    def fetchone(self):
        return None

    def close(self) -> None:
        pass


def test_purge_deletes_only_long_expired_rows_in_bounded_batches():
    cursor = _PurgeCursor([200, 200, 45])
    service, connection = _service(cursor)

    removed = service.purge_expired_registration_otp_challenges(batch_size=200, max_batches=10)

    assert removed == 445
    deletes = [(query, params) for query, params in cursor.calls if query.startswith("DELETE FROM registration_otp_challenges")]
    assert len(deletes) == 3
    for query, params in deletes:
        assert query.endswith("ORDER BY id LIMIT %s")
        assert "NOW()" not in query
        assert params[1] == 200
    # The cutoff is 24 h in the past: an active five-minute challenge can never
    # satisfy `expires_at < cutoff`, and only expired rows are ever removed.
    cutoff = deletes[0][1][0]
    expected = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=otp_policy.OTP_CHALLENGE_RETENTION_HOURS)
    assert abs((cutoff - expected).total_seconds()) < 120
    live_expiry = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5)
    assert not (live_expiry < cutoff)  # a live five-minute challenge is never eligible
    assert connection.committed >= 3


def test_purge_is_capped_by_max_batches():
    cursor = _PurgeCursor([200] * 10)
    service, _ = _service(cursor)

    removed = service.purge_expired_registration_otp_challenges(batch_size=200, max_batches=2)

    assert removed == 400
    assert len([1 for query, _ in cursor.calls if query.startswith("DELETE FROM registration_otp_challenges")]) == 2


def test_purge_refuses_a_retention_that_could_touch_live_challenges():
    cursor = _PurgeCursor([])
    service, _ = _service(cursor)

    with pytest.raises(ValueError):
        service.purge_expired_registration_otp_challenges(retention_hours=0)


# --- routes ----------------------------------------------------------------


class _Captured:
    def __init__(self):
        self.otp: list[dict] = []
        self.notices: list[dict] = []


@pytest.fixture()
def captured(monkeypatch):
    store = _Captured()

    monkeypatch.setattr(auth_api, "send_registration_otp",
                        lambda *, recipient, code, expires_minutes: store.otp.append({"recipient": recipient, "code": code}))
    monkeypatch.setattr(auth_api, "send_account_email", lambda **kwargs: store.notices.append(kwargs) or True)
    monkeypatch.setattr(auth_api, "email_delivery_configured", lambda: True)
    auth_api._note_email_delivery(True)
    auth_api._LAST_PURGE_AT = None
    yield store
    auth_api._LAST_PURGE_AT = None


def _request(ip: str = "203.0.113.9", header_ip: str | None = None) -> Request:
    headers = [(b"x-retailmind-client-ip", header_ip.encode())] if header_ip else []
    return Request({
        "type": "http", "method": "POST", "path": "/api/auth/register",
        "headers": headers, "query_string": b"", "client": (ip, 54321),
        "server": ("testserver", 80), "scheme": "http", "http_version": "1.1",
    })


class _RouteStub:
    def __init__(self, challenge=None, budgets=None, user=None, error=None):
        self.challenge = challenge
        self.budgets = list(budgets or [])
        self.user = user
        self.error = error
        self.calls: list[tuple] = []
        self.aborted: list = []
        self.confirmed: list = []
        self.purges = 0

    def consume_registration_send_budget(self, buckets):
        self.calls.append(("budget", tuple(bucket for bucket, _, _ in buckets)))
        if self.budgets:
            return self.budgets.pop(0)
        return True, 0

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
        self.confirmed.append(attempt)
        return True

    def abort_registration_otp_resend(self, attempt):
        self.aborted.append(attempt)
        return True

    def discard_registration_otp(self, email):
        self.calls.append(("discard", (email,)))

    def purge_expired_registration_otp_challenges(self):
        self.purges += 1
        return 0


def _install(monkeypatch, service) -> None:
    monkeypatch.setattr(auth_api, "auth_service", lambda: service)


def _registration(email: str = "new@example.com"):
    return auth_api.RegistrationRequest(
        full_name="New Person", email=email, phone=None, password="a-long-password-123",
    )


def test_a_refused_ip_budget_returns_429_and_sends_nothing(monkeypatch, captured):
    service = _RouteStub(challenge=SimpleNamespace(email="new@example.com", code="482913", existing_account=False))
    _install(monkeypatch, service)

    # The real helper charges through the service; make the FIRST bucket refuse.
    service.budgets = [(False, 42)]
    with pytest.raises(HTTPException) as raised:
        auth_api.register(_registration(), _request())

    assert raised.value.status_code == 429
    assert raised.value.headers["Retry-After"] == "42"
    assert captured.otp == []
    assert not any(call[0] == "start" for call in service.calls)


def test_the_per_ip_and_global_buckets_are_both_charged(monkeypatch, captured):
    service = _RouteStub(challenge=SimpleNamespace(email="new@example.com", code="482913", existing_account=False))
    _install(monkeypatch, service)

    auth_api.register(_registration(), _request(header_ip="198.51.100.7"))

    buckets = [call for call in service.calls if call[0] == "budget"][0][1]
    assert buckets == ("ip:198.51.100.7", "global:registration-otp")


def test_an_invalid_forwarded_value_collapses_to_one_shared_bucket(monkeypatch, captured):
    service = _RouteStub(challenge=SimpleNamespace(email="new@example.com", code="482913", existing_account=False))
    _install(monkeypatch, service)

    auth_api.register(_registration(), _request(header_ip="1.2.3.4, 5.6.7.8"))

    buckets = [call for call in service.calls if call[0] == "budget"][0][1]
    assert buckets[0] == "ip:unknown"


def test_notice_for_an_existing_account_is_sent_once_per_window(monkeypatch, captured):
    challenge = SimpleNamespace(email="known@example.com", code=None, existing_account=True)
    # First call: registration budget allowed, notice budget allowed.
    allowed_service = _RouteStub(challenge=challenge, budgets=[(True, 0), (True, 0)])
    _install(monkeypatch, allowed_service)
    first = auth_api.register(_registration("known@example.com"), _request())
    assert len(captured.notices) == 1

    # Second call inside the cooldown: the notice budget refuses, nothing is sent.
    blocked_service = _RouteStub(challenge=challenge, budgets=[(True, 0), (False, 900)])
    _install(monkeypatch, blocked_service)
    second = auth_api.register(_registration("known@example.com"), _request())

    assert len(captured.notices) == 1
    # Identical response: the cooldown cannot be used to detect the account.
    assert second == first


def test_registration_does_not_require_frontend_url(monkeypatch, captured):
    service = _RouteStub(challenge=SimpleNamespace(email="new@example.com", code="482913", existing_account=False))
    _install(monkeypatch, service)

    def no_links(path, token):
        raise AuthenticationError("The account email link is not configured.")

    monkeypatch.setattr(auth_api, "_public_frontend_url", no_links)

    body = auth_api.register(_registration(), _request())
    assert body["verification_required"] is True
    assert captured.otp and captured.otp[0]["code"] == "482913"


def test_password_reset_still_requires_frontend_url(monkeypatch):
    def no_links(path, token):
        raise AuthenticationError("The account email link is not configured.")

    monkeypatch.setattr(auth_api, "email_delivery_configured", lambda: True)
    monkeypatch.setattr(auth_api, "_public_frontend_url", no_links)
    auth_api._note_email_delivery(True)

    with pytest.raises(HTTPException) as raised:
        auth_api.request_password_reset(auth_api.PasswordResetRequest(email="known@example.com"))

    assert raised.value.status_code == 503
    assert "FRONTEND_URL" in raised.value.detail


def test_a_failed_resend_keeps_the_old_code_and_returns_503(monkeypatch, captured):
    attempt = ResendAttempt(
        email="pending@example.com", code="778811", salt="salt-value",
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5),
        issued_at=datetime.now(timezone.utc).replace(tzinfo=None),
        previous_last_sent_at=None, sends=2,
    )
    service = _RouteStub(challenge=attempt)
    _install(monkeypatch, service)

    def failing_send(**kwargs):
        raise auth_api.EmailDeliveryError("Email delivery is temporarily unavailable.")

    monkeypatch.setattr(auth_api, "send_registration_otp", failing_send)

    with pytest.raises(HTTPException) as raised:
        auth_api.resend_registration_code(auth_api.RegistrationEmailRequest(email="pending@example.com"), _request())

    assert raised.value.status_code == 503
    assert "existing code is still valid" in raised.value.detail
    assert service.aborted == [attempt]
    assert service.confirmed == []


def test_a_delivered_resend_is_confirmed(monkeypatch, captured):
    attempt = ResendAttempt(
        email="pending@example.com", code="778811", salt="salt-value",
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5),
        issued_at=datetime.now(timezone.utc).replace(tzinfo=None),
        previous_last_sent_at=None, sends=2,
    )
    service = _RouteStub(challenge=attempt)
    _install(monkeypatch, service)

    body = auth_api.resend_registration_code(auth_api.RegistrationEmailRequest(email="pending@example.com"), _request())

    assert captured.otp and captured.otp[0]["code"] == "778811"
    assert service.confirmed == [attempt] and service.aborted == []
    assert "778811" not in str(body)


def test_purge_runs_at_most_once_per_process_hour(monkeypatch, captured):
    service = _RouteStub(challenge=SimpleNamespace(email="new@example.com", code="482913", existing_account=False))
    _install(monkeypatch, service)

    auth_api.register(_registration(), _request())
    auth_api.register(_registration(), _request())

    assert service.purges == 1


def test_client_ip_rejects_a_chain_and_accepts_one_address():
    assert auth_api._client_ip(_request(header_ip="198.51.100.7")) == "198.51.100.7"
    assert auth_api._client_ip(_request(header_ip="1.2.3.4, 5.6.7.8")) == "unknown"
    assert auth_api._client_ip(_request(header_ip="not-an-ip")) == "unknown"
    assert auth_api._client_ip(_request(ip="192.0.2.5")) == "192.0.2.5"
    assert auth_api._client_ip(None) == "unknown"


def test_otp_send_limits_are_configurable_and_clamped(monkeypatch):
    monkeypatch.setenv("RETAILMIND_OTP_IP_HOURLY_LIMIT", "3")
    monkeypatch.setenv("RETAILMIND_OTP_GLOBAL_HOURLY_LIMIT", "not-a-number")
    assert auth_api._otp_send_limits() == (3, otp_policy.OTP_GLOBAL_HOURLY_LIMIT)

    monkeypatch.setenv("RETAILMIND_OTP_IP_HOURLY_LIMIT", "0")
    assert auth_api._otp_send_limits()[0] == 1


def test_warning_is_logged_only_once_when_limits_are_missing(caplog):
    auth_service_module._WARNED_LIMITS_UNAVAILABLE = False
    with caplog.at_level("WARNING"):
        auth_service_module._warn_limits_unavailable()
        auth_service_module._warn_limits_unavailable()
    assert caplog.text.count("Registration send limits are unavailable") == 1


def test_a_new_worker_reads_the_same_durable_counter():
    """A restarted or second worker must see the counter the first one wrote."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # This row is what a previous worker/process left behind in MySQL.
    cursor = _BudgetCursor({"ip:203.0.113.9": {"window_started_at": now, "sends": 10}})
    fresh_service, connection = _service(cursor)

    allowed, retry_after = fresh_service.consume_registration_send_budget([("ip:203.0.113.9", 10, 3600)])

    assert allowed is False and retry_after > 0
    assert connection.committed == 0
    assert cursor.rows["ip:203.0.113.9"]["sends"] == 10  # nothing was spent by the refusal


def test_a_concurrent_resend_is_refused_by_the_charged_cooldown():
    row = _row("123456", last_sent_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5))
    cursor = _ChallengeCursor(row)
    service, _ = _service(cursor)
    first = service.begin_registration_otp_resend("pending@example.com")
    assert first.code

    # The first attempt committed the charge; the second sees that state.
    row["sends"] = first.sends
    row["last_sent_at"] = first.issued_at

    second = service.begin_registration_otp_resend("pending@example.com")

    assert second.code is None
    assert 0 < second.retry_after_seconds <= otp_policy.OTP_RESEND_COOLDOWN_SECONDS
    # Only the first attempt wrote the counters.
    assert len([1 for query, _ in cursor.calls if query.startswith("UPDATE registration_otp_challenges")]) == 1


def test_purge_only_touches_the_two_retention_tables():
    cursor = _PurgeCursor([3])
    service, _ = _service(cursor)

    service.purge_expired_registration_otp_challenges()

    tables = [query.split("FROM ", 1)[1].split(" ", 1)[0] for query, _ in cursor.calls]
    assert set(tables) == {"registration_otp_challenges", "registration_send_limits"}
    # Accounts and every other record are never candidates for deletion.
    assert not any("users" in query for query, _ in cursor.calls)
    assert not any("account_" in query for query, _ in cursor.calls)


# --- scheduled cleanup entry point ----------------------------------------


class _CleanupService:
    def __init__(self, removed: int = 0, fail: bool = False):
        self.removed = removed
        self.fail = fail

    def purge_expired_registration_otp_challenges(self) -> int:
        if self.fail:
            raise RuntimeError("database unavailable")
        return self.removed


def test_cleanup_command_reports_the_removed_count(monkeypatch, caplog):
    from src.auth import cleanup

    monkeypatch.setattr(cleanup, "auth_service", lambda: _CleanupService(removed=7))
    with caplog.at_level("INFO"):
        assert cleanup.main() == 0
    assert "7 expired registration challenges" in caplog.text


def test_cleanup_command_fails_loudly_and_deletes_nothing_extra(monkeypatch, caplog):
    from src.auth import cleanup

    monkeypatch.setattr(cleanup, "auth_service", lambda: _CleanupService(fail=True))
    with caplog.at_level("WARNING"):
        assert cleanup.main() == 1
    assert "cleanup failed" in caplog.text.lower()
    assert "Traceback" not in caplog.text
