"""Account action tokens: hashed storage, single use, expiry. No database needed."""
from __future__ import annotations

import hashlib

import pytest

from src.auth.service import AuthService, AuthenticationError

RAW_TOKEN = "raw-reset-token-value-that-must-never-be-stored"


class _Cursor:
    def __init__(self, row=None):
        self.row = row
        self.executed: list[tuple[str, tuple]] = []

    def execute(self, query: str, params: tuple = ()) -> None:
        self.executed.append((query, params))

    def fetchone(self):
        return self.row

    def close(self) -> None:
        return None


class _Connection:
    def __init__(self, cursor: _Cursor):
        self._cursor = cursor
        self.committed = False
        self.rolled_back = False

    def cursor(self, **kwargs) -> _Cursor:
        return self._cursor

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        return None


def _service(row):
    cursor = _Cursor(row)
    connection = _Connection(cursor)
    return AuthService(lambda: connection), cursor, connection


def test_invalid_reset_token_is_rejected_without_writes() -> None:
    service, cursor, connection = _service(None)

    with pytest.raises(AuthenticationError) as caught:
        service.reset_password_with_token(RAW_TOKEN, "a sufficiently long password")

    assert "invalid or has expired" in str(caught.value)
    assert connection.committed is False
    assert "UPDATE users" not in " ".join(query for query, _ in cursor.executed)


def test_invalid_verification_token_is_rejected_without_writes() -> None:
    service, cursor, connection = _service(None)

    with pytest.raises(AuthenticationError) as caught:
        service.verify_email_token(RAW_TOKEN)

    assert "invalid or has expired" in str(caught.value)
    assert connection.committed is False
    assert not any(query.startswith("UPDATE users") for query, _ in cursor.executed)


@pytest.mark.parametrize("purpose", ["reset", "verify"])
def test_token_lookup_enforces_expiry_and_single_use(purpose: str) -> None:
    service, cursor, _connection = _service(None)

    with pytest.raises(AuthenticationError):
        if purpose == "reset":
            service.reset_password_with_token(RAW_TOKEN, "a sufficiently long password")
        else:
            service.verify_email_token(RAW_TOKEN)

    query, params = cursor.executed[0]
    assert "token_hash = %s" in query
    assert "used_at IS NULL" in query
    assert "expires_at > CURRENT_TIMESTAMP" in query
    if purpose == "reset":
        assert "purpose = 'password_reset'" in query
    else:
        assert "purpose = 'email_verification'" in query
    # Only the SHA-256 digest is ever sent to the database.
    assert params == (hashlib.sha256(RAW_TOKEN.encode("utf-8")).hexdigest(),)
    assert RAW_TOKEN not in str(params)


def test_expired_verification_token_does_not_mark_the_email_verified() -> None:
    """The expiry filter is in SQL, so an expired row can never reach the UPDATE."""
    service, cursor, connection = _service(None)

    with pytest.raises(AuthenticationError):
        service.verify_email_token(RAW_TOKEN)

    assert not any("email_verified_at" in query for query, _ in cursor.executed)
    assert connection.committed is False
