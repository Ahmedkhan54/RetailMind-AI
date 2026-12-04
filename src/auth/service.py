"""Database-backed authentication using Argon2id and parameterised SQL only."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
import secrets
from typing import Callable, Protocol
from uuid import UUID, uuid4

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

from . import otp as otp_policy

logger = logging.getLogger(__name__)
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_WARNED_LIMITS_UNAVAILABLE = False


def _warn_limits_unavailable() -> None:
    """One warning per process when the durable limit table cannot be used."""
    global _WARNED_LIMITS_UNAVAILABLE
    if _WARNED_LIMITS_UNAVAILABLE:
        return
    _WARNED_LIMITS_UNAVAILABLE = True
    logger.warning(
        "Registration send limits are unavailable (the registration_send_limits table "
        "could not be read). Registration continues, but only the per-address hourly "
        "cap is enforced until the table exists."
    )
PASSWORD_HASHER = PasswordHasher()  # argon2-cffi defaults use Argon2id.
OWNER_ADMIN_ROLE = "owner_admin"
USER_ROLE = "user"
SAFE_AUDIT_EVENTS = frozenset({
    "account_registered", "login_succeeded", "login_failed", "logout", "session_created",
    "session_revoked", "session_expired", "dashboard_accessed", "filters_applied",
    "upload_validated", "upload_recorded", "persistent_upload_created", "upload_downloaded",
    "persistent_upload_deleted", "report_generated", "report_downloaded", "report_saved",
    "report_deleted", "goal_saved", "goal_deleted", "profile_updated", "password_changed",
    "owner_admin_dashboard_accessed", "owner_admin_assigned",
    "password_reset_requested", "password_reset_completed", "email_verification_requested",
    "email_verified", "account_email_sent", "account_email_failed",
    "account_deleted", "registration_otp_requested", "registration_otp_verified",
    "registration_otp_locked",
})
_PROFILE_FIELDS = (
    "id", "email", "full_name", "phone", "account_status", "session_version",
    "created_at", "last_login_at",
)


class Cursor(Protocol):
    def execute(self, query: str, params: tuple = ()) -> None: ...
    def fetchone(self): ...
    def close(self) -> None: ...


class Connection(Protocol):
    def cursor(self, **kwargs) -> Cursor: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def close(self) -> None: ...


class AuthenticationError(Exception):
    """A user-safe authentication failure."""


@dataclass(frozen=True)
class UserProfile:
    id: int
    email: str
    full_name: str
    phone: str | None
    account_status: str
    session_version: int
    created_at: object
    last_login_at: object


@dataclass(frozen=True)
class UserSession:
    id: str
    secret: str
    expires_at: datetime


@dataclass(frozen=True)
class AccountActionToken:
    raw: str
    user: UserProfile


@dataclass(frozen=True)
class DeletedAccount:
    """The only external-storage identifiers needed after a DB deletion commits."""
    storage_keys: tuple[str, ...]


def normalise_email(email: str) -> str:
    return email.strip().casefold()


def _now_seconds() -> datetime:
    """Current UTC time truncated to a whole second.

    MySQL TIMESTAMP(0) rounds fractional seconds on the way in, so comparing a
    value written here with the value read back only works if both are stored to
    the same precision. Every new OTP path uses this clock.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None).replace(microsecond=0)


def _validate_registration(full_name: str, email: str, password: str) -> None:
    if not full_name.strip() or len(full_name.strip()) > 150:
        raise AuthenticationError("Enter a name of up to 150 characters.")
    if len(email) > 254 or not EMAIL_PATTERN.fullmatch(normalise_email(email)):
        raise AuthenticationError("Enter a valid email address.")
    if len(password) < 12:
        raise AuthenticationError("Password must contain at least 12 characters.")


@dataclass(frozen=True)
class RegistrationChallenge:
    """Outcome of a registration start/resend.

    ``code`` is populated only when a new code was generated and must be
    delivered. ``existing_account`` is internal routing information: the API
    answers every address with the same words so this cannot enumerate users.
    """

    email: str
    full_name: str
    code: str | None
    existing_account: bool = False
    retry_after_seconds: int = 0


@dataclass(frozen=True)
class ResendAttempt:
    """One resend that has been charged but not yet delivered.

    The new code exists only in memory until ``confirm_registration_otp_resend``
    writes it, so a transport failure leaves the code already in the user's
    inbox working. ``sends``/``issued_at`` are the compare-and-set token: a row
    that changed underneath us (a concurrent resend, or a successful verify that
    removed it) must not be overwritten.
    """

    email: str
    code: str | None = None
    salt: str = ""
    expires_at: datetime | None = None
    issued_at: datetime | None = None
    previous_last_sent_at: datetime | None = None
    sends: int = 0
    retry_after_seconds: int = 0


class AuthService:
    """All writes use one short transaction and all queries use MySQL placeholders."""

    def __init__(self, connection_factory: Callable[[], Connection]):
        self._connection_factory = connection_factory

    @staticmethod
    def _profile(row) -> UserProfile:
        payload = dict(row)
        return UserProfile(**{field: payload.get(field) for field in _PROFILE_FIELDS})

    def _audit(self, cursor: Cursor, user_id: int | None, event: str, status: str = "success") -> None:
        cursor.execute(
            "INSERT INTO audit_logs (user_id, event_type, status, event_details) VALUES (%s, %s, %s, %s)",
            (user_id, event, status, json.dumps({})),
        )

    def record_activity(self, user_id: int | None, event: str, status: str = "success") -> None:
        """Append a named, metadata-free audit event; never accepts secrets/details."""
        if event not in SAFE_AUDIT_EVENTS or status not in {"success", "failure", "info"}:
            raise ValueError("Unsupported audit event.")
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            self._audit(cursor, user_id, event, status)
            connection.commit()
        except Exception as error:
            connection.rollback(); logger.exception("Activity audit write failed")
            raise AuthenticationError("Activity tracking is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def record_login_failure(self, email: str) -> int | None:
        """Record a failed attempt without persisting a password or email address.

        Returns the matching account id when one exists, so the API layer can
        decide (without changing its response) whether repeated failures merit a
        security notice to the account owner.
        """
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id FROM users WHERE email = %s", (normalise_email(email),))
            row = cursor.fetchone()
            self._audit(cursor, row["id"] if row else None, "login_failed", "failure")
            connection.commit()
            return int(row["id"]) if row else None
        except Exception:
            connection.rollback()
            logger.exception("Login-failure audit write failed")
            return None
        finally:
            cursor.close(); connection.close()

    def recent_failed_login_count(self, user_id: int, *, minutes: int = 15) -> int:
        """Count this account's recorded failures inside a short recent window."""
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=max(1, minutes))
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT COUNT(*) AS total FROM audit_logs WHERE user_id = %s AND event_type = 'login_failed' AND created_at >= %s",
                (user_id, cutoff),
            )
            row = cursor.fetchone()
            return int(row["total"]) if row else 0
        except Exception:
            logger.exception("Login-failure count failed")
            return 0
        finally:
            cursor.close(); connection.close()

    def get_current_role(self, user_id: int) -> str:
        """Reload role from the database; all unassigned accounts are normal users."""
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT 1 FROM users u INNER JOIN owner_admin_assignment o ON o.user_id = u.id WHERE u.id = %s AND u.account_status = 'active'",
                (user_id,),
            )
            return OWNER_ADMIN_ROLE if cursor.fetchone() else USER_ROLE
        finally:
            cursor.close(); connection.close()

    def is_owner_admin(self, user_id: int) -> bool:
        return self.get_current_role(user_id) == OWNER_ADMIN_ROLE

    def require_owner_admin(self, user_id: int) -> None:
        """Server-side guard for every future admin service/UI action."""
        if not self.is_owner_admin(user_id):
            raise AuthenticationError("Owner administrator access is required.")

    def _require_owner_on_cursor(self, cursor: Cursor, user_id: int) -> None:
        cursor.execute(
            "SELECT 1 FROM users u INNER JOIN owner_admin_assignment o ON o.user_id = u.id WHERE u.id = %s AND u.account_status = 'active'",
            (user_id,),
        )
        if cursor.fetchone() is None:
            raise AuthenticationError("Owner administrator access is required.")

    def list_owner_accounts(self, actor_user_id: int) -> list[dict]:
        """Owner-only account directory. Password hashes are never selected."""
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            self._require_owner_on_cursor(cursor, actor_user_id)
            cursor.execute(
                "SELECT u.id, u.email, u.full_name, u.account_status, u.created_at, u.last_login_at, "
                "CASE WHEN o.user_id IS NULL THEN %s ELSE %s END AS assigned_role "
                "FROM users u LEFT JOIN owner_admin_assignment o ON o.user_id = u.id "
                "ORDER BY u.created_at DESC, u.id DESC",
                (USER_ROLE, OWNER_ADMIN_ROLE),
            )
            return [dict(row) for row in cursor.fetchall()]
        except AuthenticationError:
            raise
        except Exception as error:
            logger.exception("Owner account listing failed")
            raise AuthenticationError("Owner monitoring is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def list_owner_sessions(self, actor_user_id: int) -> list[dict]:
        """Owner-only session inventory. Session secrets and hashes are never selected."""
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            self._require_owner_on_cursor(cursor, actor_user_id)
            cursor.execute(
                "SELECT s.id, s.user_id, u.email, s.created_at, s.last_activity_at, s.expires_at, s.revoked_at "
                "FROM user_sessions s INNER JOIN users u ON u.id = s.user_id "
                "ORDER BY s.last_activity_at DESC, s.id DESC"
            )
            return [dict(row) for row in cursor.fetchall()]
        except AuthenticationError:
            raise
        except Exception as error:
            logger.exception("Owner session listing failed")
            raise AuthenticationError("Owner monitoring is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def list_owner_audit_events(self, actor_user_id: int, event_type: str | None = None, limit: int = 200) -> list[dict]:
        """Owner-only audit feed. Event details, IPs, hashes, and secrets are never selected."""
        if event_type is not None and event_type not in SAFE_AUDIT_EVENTS:
            raise AuthenticationError("Unsupported audit event.")
        limit = max(1, min(int(limit), 500))
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            self._require_owner_on_cursor(cursor, actor_user_id)
            if event_type:
                cursor.execute(
                    "SELECT id, user_id, event_type, status, created_at FROM audit_logs "
                    "WHERE event_type = %s ORDER BY created_at DESC, id DESC LIMIT %s",
                    (event_type, limit),
                )
            else:
                cursor.execute(
                    "SELECT id, user_id, event_type, status, created_at FROM audit_logs "
                    "ORDER BY created_at DESC, id DESC LIMIT %s",
                    (limit,),
                )
            return [dict(row) for row in cursor.fetchall()]
        except AuthenticationError:
            raise
        except Exception as error:
            logger.exception("Owner audit listing failed")
            raise AuthenticationError("Owner monitoring is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def list_owner_event_counts(self, actor_user_id: int) -> list[dict]:
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            self._require_owner_on_cursor(cursor, actor_user_id)
            cursor.execute(
                "SELECT event_type, status, COUNT(*) AS event_count FROM audit_logs "
                "GROUP BY event_type, status ORDER BY event_type, status"
            )
            return [dict(row) for row in cursor.fetchall()]
        except AuthenticationError:
            raise
        except Exception as error:
            logger.exception("Owner audit summary failed")
            raise AuthenticationError("Owner monitoring is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def has_owner_admin(self) -> bool:
        """Check whether an owner administrator has been assigned."""
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT 1 FROM owner_admin_assignment WHERE singleton = 1")
            return cursor.fetchone() is not None
        except Exception as error:
            logger.exception("Owner status check failed")
            raise AuthenticationError("Owner status is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def get_assigned_owner_admin(self) -> dict | None:
        """Fetch the current owner administrator profile (excluding secrets/hashes)."""
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT u.id, u.email, u.full_name, u.account_status, o.assigned_at "
                "FROM owner_admin_assignment o INNER JOIN users u ON u.id = o.user_id "
                "WHERE o.singleton = 1"
            )
            row = cursor.fetchone()
            return dict(row) if row else None
        except Exception as error:
            logger.exception("Owner lookup failed")
            raise AuthenticationError("Owner details are temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def revoke_session_as_owner(self, actor_user_id: int, session_id: str) -> None:
        """Owner-only revocation of any active user session."""
        try:
            UUID(session_id)
        except (ValueError, TypeError) as error:
            raise AuthenticationError("Session is unavailable.") from error
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            self._require_owner_on_cursor(cursor, actor_user_id)
            cursor.execute("SELECT user_id FROM user_sessions WHERE id = %s AND revoked_at IS NULL", (session_id,))
            session_row = cursor.fetchone()
            if not session_row:
                raise AuthenticationError("Session is unavailable.")
            target_user_id = session_row["user_id"]
            cursor.execute("UPDATE user_sessions SET revoked_at = CURRENT_TIMESTAMP WHERE id = %s AND revoked_at IS NULL", (session_id,))
            self._audit(cursor, target_user_id, "session_revoked", "info")
            connection.commit()
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Owner session revocation failed")
            raise AuthenticationError("Session is unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def assign_initial_owner_admin(self, user_id: int) -> None:
        """Controlled bootstrap only; this method is deliberately not exposed by UI."""
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id FROM users WHERE id = %s AND account_status = 'active'", (user_id,))
            if not cursor.fetchone():
                raise AuthenticationError("The selected account is unavailable.")
            # singleton=1 is the database-enforced one-owner guarantee.
            cursor.execute("INSERT INTO owner_admin_assignment (singleton, user_id) VALUES (1, %s)", (user_id,))
            self._audit(cursor, user_id, "owner_admin_assigned")
            connection.commit()
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Owner bootstrap failed")
            raise AuthenticationError("An owner administrator is already assigned or unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def create_user_session(self, user_id: int, lifetime_seconds: int = 8 * 60 * 60) -> UserSession:
        if lifetime_seconds <= 0 or lifetime_seconds > 7 * 24 * 60 * 60:
            raise AuthenticationError("Invalid session lifetime.")
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id, session_version FROM users WHERE id = %s AND account_status = 'active'", (user_id,))
            user = cursor.fetchone()
            if not user:
                raise AuthenticationError("Account is unavailable.")
            session = UserSession(str(uuid4()), secrets.token_urlsafe(32), datetime.now(timezone.utc) + timedelta(seconds=lifetime_seconds))
            secret_hash = hashlib.sha256(session.secret.encode("utf-8")).hexdigest()
            cursor.execute(
                "INSERT INTO user_sessions (id, user_id, session_secret_hash, session_version, expires_at) VALUES (%s, %s, %s, %s, %s)",
                (session.id, user_id, secret_hash, user["session_version"], session.expires_at.replace(tzinfo=None)),
            )
            self._audit(cursor, user_id, "session_created")
            connection.commit()
            return session
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Session creation failed")
            raise AuthenticationError("Sign-in is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def validate_user_session(self, session_id: str, secret: str) -> UserProfile:
        """Validate a hashed bearer secret plus live account/session-version state."""
        try:
            UUID(session_id)
        except (ValueError, TypeError) as error:
            raise AuthenticationError("Session is unavailable.") from error
        secret_hash = hashlib.sha256(secret.encode("utf-8")).hexdigest()
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT u.id, u.email, u.full_name, u.phone, u.account_status, u.session_version, u.created_at, u.last_login_at, s.expires_at, s.revoked_at, s.last_activity_at, s.session_version AS stored_session_version FROM user_sessions s INNER JOIN users u ON u.id = s.user_id WHERE s.id = %s AND s.session_secret_hash = %s",
                (session_id, secret_hash),
            )
            row = cursor.fetchone()
            if not row or row["revoked_at"] is not None or row["account_status"] != "active" or row["stored_session_version"] != row["session_version"]:
                raise AuthenticationError("Session is unavailable.")
            expires_at = row["expires_at"]
            if isinstance(expires_at, datetime):
                now = datetime.now(timezone.utc) if expires_at.tzinfo is not None else datetime.now(timezone.utc).replace(tzinfo=None)
                is_expired = expires_at <= now
            else:
                is_expired = False
            if is_expired:
                cursor.execute("UPDATE user_sessions SET revoked_at = CURRENT_TIMESTAMP WHERE id = %s AND revoked_at IS NULL", (session_id,))
                self._audit(cursor, row["id"], "session_expired", "info")
                connection.commit()
                raise AuthenticationError("Session has expired. Please sign in again.")
            # `last_activity_at` is diagnostic only. Writing it on every API call
            # creates a database write per request, so record it at most once a
            # minute while still verifying expiry and revocation every time.
            now = datetime.now(timezone.utc)
            last_activity = row.get("last_activity_at")
            if not isinstance(last_activity, datetime) or (now.replace(tzinfo=None) - last_activity).total_seconds() >= 60:
                cursor.execute("UPDATE user_sessions SET last_activity_at = CURRENT_TIMESTAMP WHERE id = %s", (session_id,))
                connection.commit()
            return self._profile(row)
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Session validation failed")
            raise AuthenticationError("Session is unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def revoke_user_session(self, user_id: int, session_id: str) -> None:
        try:
            UUID(session_id)
        except (ValueError, TypeError) as error:
            raise AuthenticationError("Session is unavailable.") from error
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("UPDATE user_sessions SET revoked_at = CURRENT_TIMESTAMP WHERE id = %s AND user_id = %s AND revoked_at IS NULL", (session_id, user_id))
            if not getattr(cursor, "rowcount", 1):
                raise AuthenticationError("Session is unavailable.")
            self._audit(cursor, user_id, "session_revoked", "info")
            connection.commit()
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Session revocation failed")
            raise AuthenticationError("Session is unavailable.") from error
        finally:
            cursor.close(); connection.close()

    @staticmethod
    def _load_otp_challenge(cursor: Cursor, email: str):
        cursor.execute(
            "SELECT id, full_name, phone, password_hash, otp_salt, otp_hash, attempts, sends, "
            "window_started_at, last_sent_at, expires_at FROM registration_otp_challenges "
            "WHERE email = %s FOR UPDATE",
            (email,),
        )
        return cursor.fetchone()

    @staticmethod
    def _send_state(row) -> otp_policy.SendState | None:
        if not row:
            return None
        return otp_policy.SendState(
            sends=int(row.get("sends") or 0),
            window_started_at=row["window_started_at"],
            last_sent_at=row.get("last_sent_at"),
        )

    def _write_otp_challenge(self, cursor: Cursor, email: str, full_name: str, phone: str | None,
                             password_hash: str, state: otp_policy.SendState | None, now) -> RegistrationChallenge:
        """Create or replace the single live challenge for one address.

        Replacing the row is what invalidates the previous code: only the newest
        hash can ever verify.
        """
        code = otp_policy.generate_otp()
        salt = otp_policy.new_salt()
        counters = otp_policy.next_send_state(state, now)
        expires_at = otp_policy.challenge_expiry(now)
        cursor.execute(
            "INSERT INTO registration_otp_challenges "
            "(email, full_name, phone, password_hash, otp_salt, otp_hash, attempts, sends, "
            " window_started_at, last_sent_at, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, 0, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE full_name = VALUES(full_name), phone = VALUES(phone), "
            " password_hash = VALUES(password_hash), otp_salt = VALUES(otp_salt), "
            " otp_hash = VALUES(otp_hash), attempts = 0, sends = VALUES(sends), "
            " window_started_at = VALUES(window_started_at), last_sent_at = VALUES(last_sent_at), "
            " expires_at = VALUES(expires_at)",
            (
                email, full_name, phone, password_hash, salt,
                otp_policy.hash_otp(code, salt), counters.sends,
                counters.window_started_at, counters.last_sent_at, expires_at,
            ),
        )
        self._audit(cursor, None, "registration_otp_requested")
        return RegistrationChallenge(email=email, full_name=full_name, code=code)

    def start_registration_otp(self, full_name: str, email: str, phone: str | None, password: str) -> RegistrationChallenge:
        """Begin an email-verified registration without creating an account.

        A pending registration is a challenge row, never a ``users`` row, so an
        unverified address cannot sign in and never receives a session.
        """
        _validate_registration(full_name, email, password)
        normalised = normalise_email(email)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id FROM users WHERE email = %s", (normalised,))
            if cursor.fetchone() is not None:
                connection.commit()
                return RegistrationChallenge(normalised, full_name.strip(), None, existing_account=True)
            row = self._load_otp_challenge(cursor, normalised)
            state = self._send_state(row)
            if not otp_policy.send_allowed(state, now):
                connection.commit()
                retry_after = otp_policy.cooldown_remaining_seconds(state.last_sent_at if state else None, now)
                return RegistrationChallenge(normalised, full_name.strip(), None, retry_after_seconds=retry_after)
            challenge = self._write_otp_challenge(
                cursor, normalised, full_name.strip(), phone, PASSWORD_HASHER.hash(password), state, now,
            )
            connection.commit()
            return challenge
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Registration OTP start failed")
            raise AuthenticationError("Registration is temporarily unavailable. Please try again.") from error
        finally:
            cursor.close(); connection.close()

    # --- durable send limits -------------------------------------------

    @staticmethod
    def _same_moment(left, right) -> bool:
        """Compare two database datetimes at the precision actually stored."""
        if left is None or right is None:
            return False
        return left.replace(microsecond=0) == right.replace(microsecond=0)

    def _consume_limit(self, cursor: Cursor, bucket: str, now, *, limit: int, window_seconds: int) -> tuple[bool, int]:
        """Charge one unit to ``bucket`` inside the caller's transaction.

        ``INSERT IGNORE`` creates the row once; the following ``FOR UPDATE``
        serialises every worker that shares the bucket, so two instances cannot
        both spend the last unit.
        """
        cursor.execute(
            "INSERT IGNORE INTO registration_send_limits (bucket, window_started_at, sends) "
            "VALUES (%s, %s, 0)",
            (bucket, now),
        )
        cursor.execute(
            "SELECT window_started_at, sends FROM registration_send_limits WHERE bucket = %s FOR UPDATE",
            (bucket,),
        )
        row = cursor.fetchone()
        counter = None
        if row:
            counter = otp_policy.WindowCounter(
                count=int(row.get("sends") or 0), window_started_at=row["window_started_at"],
            )
        updated, allowed = otp_policy.consume_window(
            counter, now, limit=max(1, int(limit)), window_seconds=max(1, int(window_seconds)),
        )
        if not allowed:
            return False, otp_policy.window_reset_seconds(counter, now, window_seconds)
        cursor.execute(
            "UPDATE registration_send_limits SET window_started_at = %s, sends = %s WHERE bucket = %s",
            (updated.window_started_at, updated.count, bucket),
        )
        return True, 0

    def consume_registration_send_budget(
        self, buckets: list[tuple[str, int, int]],
    ) -> tuple[bool, int]:
        """Charge every bucket or none of them, and report the wait when refused.

        All-or-nothing matters: a request refused by the per-IP bucket must not
        also spend the deployment-wide budget (or vice versa). A failure of the
        limit table itself fails **open** with one warning, so a missing
        migration cannot take registration down; the per-address 5/hour cap in
        the challenge row still applies in that case.
        """
        now = _now_seconds()
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            for bucket, limit, window_seconds in buckets:
                allowed, retry_after = self._consume_limit(
                    cursor, bucket, now, limit=limit, window_seconds=window_seconds,
                )
                if not allowed:
                    # Undo the units already charged to earlier buckets.
                    connection.rollback()
                    return False, retry_after
            connection.commit()
            return True, 0
        except Exception:
            connection.rollback()
            _warn_limits_unavailable()
            return True, 0
        finally:
            cursor.close(); connection.close()

    # --- resend without invalidating the delivered code -----------------

    def begin_registration_otp_resend(self, email: str) -> ResendAttempt:
        """Charge a resend and mint a new code without storing it yet.

        The row's send counters are updated immediately (so a concurrent resend
        is refused by the 60 s cooldown), but ``otp_hash`` is deliberately left
        alone: the code already in the inbox keeps working until the replacement
        is accepted by the mail provider.
        """
        normalised = normalise_email(email)
        now = _now_seconds()
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            row = self._load_otp_challenge(cursor, normalised)
            if not row:
                connection.commit()
                return ResendAttempt(email=normalised)
            state = self._send_state(row)
            if not otp_policy.send_allowed(state, now):
                connection.commit()
                retry_after = otp_policy.cooldown_remaining_seconds(state.last_sent_at if state else None, now)
                return ResendAttempt(email=normalised, retry_after_seconds=retry_after)
            counters = otp_policy.next_send_state(state, now)
            code = otp_policy.generate_otp()
            salt = otp_policy.new_salt()
            cursor.execute(
                "UPDATE registration_otp_challenges SET sends = %s, window_started_at = %s, "
                "last_sent_at = %s WHERE id = %s",
                (counters.sends, counters.window_started_at, now, row["id"]),
            )
            connection.commit()
            return ResendAttempt(
                email=normalised, code=code, salt=salt,
                expires_at=otp_policy.challenge_expiry(now), issued_at=now,
                previous_last_sent_at=row.get("last_sent_at"), sends=counters.sends,
            )
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Registration OTP resend start failed")
            raise AuthenticationError("Registration is temporarily unavailable. Please try again.") from error
        finally:
            cursor.close(); connection.close()

    def confirm_registration_otp_resend(self, attempt: ResendAttempt) -> bool:
        """Store the newly delivered code, but only if the row is still ours."""
        if not attempt.code or not attempt.salt or attempt.expires_at is None or attempt.issued_at is None:
            return False
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            row = self._load_otp_challenge(cursor, attempt.email)
            if (
                not row
                or int(row.get("sends") or 0) != attempt.sends
                or not self._same_moment(row.get("last_sent_at"), attempt.issued_at)
            ):
                # The challenge was verified, replaced or removed while the mail
                # was in flight: never overwrite that newer state.
                connection.commit()
                return False
            cursor.execute(
                "UPDATE registration_otp_challenges SET otp_salt = %s, otp_hash = %s, "
                "attempts = 0, expires_at = %s WHERE id = %s",
                (
                    attempt.salt, otp_policy.hash_otp(attempt.code, attempt.salt),
                    attempt.expires_at, row["id"],
                ),
            )
            self._audit(cursor, None, "registration_otp_requested")
            connection.commit()
            return True
        except Exception:
            connection.rollback()
            logger.warning("New registration code was delivered but could not be stored")
            return False
        finally:
            cursor.close(); connection.close()

    def abort_registration_otp_resend(self, attempt: ResendAttempt) -> bool:
        """Give the charged send back after a transport failure.

        The previous code was never replaced, so the user is not locked out; this
        only removes the 60 s cooldown and the hourly unit the failed attempt
        consumed, so an immediate retry is allowed.
        """
        if attempt.issued_at is None:
            return False
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            row = self._load_otp_challenge(cursor, attempt.email)
            if not row or not self._same_moment(row.get("last_sent_at"), attempt.issued_at):
                connection.commit()
                return False
            previous = attempt.previous_last_sent_at
            if previous is None:
                # No earlier send in this window: restore a moment that is already
                # past its cooldown rather than the window start.
                previous = attempt.issued_at - timedelta(seconds=otp_policy.OTP_RESEND_COOLDOWN_SECONDS)
            cursor.execute(
                "UPDATE registration_otp_challenges SET sends = GREATEST(sends - 1, 0), "
                "last_sent_at = %s WHERE id = %s",
                (previous, row["id"]),
            )
            connection.commit()
            return True
        except Exception:
            connection.rollback()
            logger.warning("Registration resend counter could not be rolled back")
            return False
        finally:
            cursor.close(); connection.close()

    # --- retention ------------------------------------------------------

    def purge_expired_registration_otp_challenges(
        self,
        *,
        retention_hours: int = otp_policy.OTP_CHALLENGE_RETENTION_HOURS,
        batch_size: int = otp_policy.OTP_PURGE_BATCH_SIZE,
        max_batches: int = otp_policy.OTP_PURGE_MAX_BATCHES,
    ) -> int:
        """Delete abandoned challenges in bounded batches.

        Only rows that expired more than ``retention_hours`` ago are eligible, so
        a live five-minute challenge can never be deleted here. Each batch is its
        own committed transaction and the loop is capped, so a large backlog is
        drained over several runs instead of holding one long lock.
        """
        if retention_hours < 1:
            raise ValueError("Retention must be at least one hour.")
        batch_size = max(1, int(batch_size))
        cutoff = _now_seconds() - timedelta(hours=retention_hours)
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        removed_total = 0
        try:
            for _ in range(max(1, int(max_batches))):
                cursor.execute(
                    "DELETE FROM registration_otp_challenges WHERE expires_at < %s "
                    "ORDER BY id LIMIT %s",
                    (cutoff, batch_size),
                )
                removed = int(getattr(cursor, "rowcount", 0) or 0)
                connection.commit()
                removed_total += removed
                if removed < batch_size:
                    break
            # Counter rows for windows that ended long ago are equally stale.
            cursor.execute(
                "DELETE FROM registration_send_limits WHERE window_started_at < %s", (cutoff,),
            )
            connection.commit()
            return removed_total
        except Exception:
            connection.rollback()
            logger.warning("Expired registration challenge cleanup failed")
            return removed_total
        finally:
            cursor.close(); connection.close()

    def discard_registration_otp(self, email: str) -> None:
        """Remove a challenge whose email could not be delivered."""
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("DELETE FROM registration_otp_challenges WHERE email = %s", (normalise_email(email),))
            connection.commit()
        except Exception:
            connection.rollback(); logger.exception("Registration OTP cleanup failed")
        finally:
            cursor.close(); connection.close()

    def verify_registration_otp(self, email: str, code: str) -> UserProfile:
        """Verify a code and only then create the account, in one transaction."""
        normalised = normalise_email(email)
        cleaned = otp_policy.normalise_otp(code)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            if cleaned is None:
                raise AuthenticationError("Enter the six-digit code from your email.")
            row = self._load_otp_challenge(cursor, normalised)
            if not row:
                raise AuthenticationError("This verification code is invalid or has expired. Request a new code.")
            if otp_policy.is_expired(row["expires_at"], now):
                cursor.execute("DELETE FROM registration_otp_challenges WHERE id = %s", (row["id"],))
                connection.commit()
                raise AuthenticationError("This verification code has expired. Request a new code.")
            if int(row.get("attempts") or 0) >= otp_policy.OTP_MAX_ATTEMPTS:
                cursor.execute("DELETE FROM registration_otp_challenges WHERE id = %s", (row["id"],))
                connection.commit()
                raise AuthenticationError("Too many incorrect attempts. Request a new code.")
            if not otp_policy.verify_otp(cleaned, str(row["otp_salt"]), str(row["otp_hash"])):
                attempts, locked = otp_policy.register_attempt(int(row.get("attempts") or 0))
                if locked:
                    cursor.execute("DELETE FROM registration_otp_challenges WHERE id = %s", (row["id"],))
                    self._audit(cursor, None, "registration_otp_locked", "failure")
                else:
                    cursor.execute(
                        "UPDATE registration_otp_challenges SET attempts = %s WHERE id = %s",
                        (attempts, row["id"]),
                    )
                connection.commit()
                raise AuthenticationError(
                    "Too many incorrect attempts. Request a new code." if locked
                    else "That code is incorrect. Check the email and try again."
                )
            # The code is correct: create the account only now.
            cursor.execute("SELECT id FROM users WHERE email = %s", (normalised,))
            if cursor.fetchone() is not None:
                cursor.execute("DELETE FROM registration_otp_challenges WHERE id = %s", (row["id"],))
                connection.commit()
                raise AuthenticationError("An account with that email already exists. Sign in instead.")
            cursor.execute(
                "INSERT INTO users (email, full_name, phone, password_hash, email_verified_at) "
                "VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP)",
                (normalised, str(row["full_name"]), row.get("phone"), str(row["password_hash"])),
            )
            cursor.execute(
                "SELECT id, email, full_name, phone, account_status, session_version, created_at, last_login_at "
                "FROM users WHERE email = %s",
                (normalised,),
            )
            created = cursor.fetchone()
            cursor.execute("DELETE FROM registration_otp_challenges WHERE id = %s", (row["id"],))
            self._audit(cursor, created["id"], "account_registered")
            self._audit(cursor, created["id"], "email_verified")
            self._audit(cursor, created["id"], "registration_otp_verified")
            connection.commit()
            return self._profile(created)
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Registration OTP verification failed")
            raise AuthenticationError("We could not complete registration. Please try again.") from error
        finally:
            cursor.close(); connection.close()

    def register(self, full_name: str, email: str, phone: str | None, password: str) -> UserProfile:
        _validate_registration(full_name, email, password)
        connection = self._connection_factory()
        cursor = connection.cursor(dictionary=True)
        try:
            normalised = normalise_email(email)
            cursor.execute("SELECT id FROM users WHERE email = %s", (normalised,))
            if cursor.fetchone() is not None:
                raise AuthenticationError("An account with that email already exists.")
            password_hash = PASSWORD_HASHER.hash(password)
            cursor.execute(
                "INSERT INTO users (email, full_name, phone, password_hash) VALUES (%s, %s, %s, %s)",
                (normalised, full_name.strip(), phone.strip() if phone and phone.strip() else None, password_hash),
            )
            cursor.execute("SELECT id, email, full_name, phone, account_status, session_version, created_at, last_login_at FROM users WHERE email = %s", (normalised,))
            row = cursor.fetchone()
            self._audit(cursor, row["id"], "account_registered")
            connection.commit()
            return self._profile(row)
        except AuthenticationError:
            connection.rollback()
            raise
        except Exception as error:
            connection.rollback()
            logger.exception("Registration failed")
            raise AuthenticationError("We could not create the account. Please try again.") from error
        finally:
            cursor.close(); connection.close()

    def login(self, email: str, password: str) -> UserProfile:
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id, email, full_name, phone, password_hash, account_status, session_version, created_at, last_login_at FROM users WHERE email = %s", (normalise_email(email),))
            row = cursor.fetchone()
            if not row or row["account_status"] != "active":
                raise AuthenticationError("Invalid email or password.")
            try:
                verified = PASSWORD_HASHER.verify(row["password_hash"], password)
            except (VerifyMismatchError, InvalidHashError):
                verified = False
            if not verified:
                raise AuthenticationError("Invalid email or password.")
            cursor.execute("UPDATE users SET last_login_at = CURRENT_TIMESTAMP WHERE id = %s", (row["id"],))
            self._audit(cursor, row["id"], "login_succeeded")
            connection.commit()
            row.pop("password_hash", None)
            return self._profile(row)
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Login failed")
            raise AuthenticationError("Sign-in is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def get_profile(self, user_id: int) -> UserProfile:
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id, email, full_name, phone, account_status, session_version, created_at, last_login_at FROM users WHERE id = %s", (user_id,))
            row = cursor.fetchone()
            if not row: raise AuthenticationError("Account is unavailable.")
            return self._profile(row)
        finally:
            cursor.close(); connection.close()

    def update_profile(self, user_id: int, full_name: str, email: str, phone: str | None) -> UserProfile:
        _validate_registration(full_name, email, "x" * 12)
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id FROM users WHERE email = %s AND id <> %s", (normalise_email(email), user_id))
            if cursor.fetchone(): raise AuthenticationError("An account with that email already exists.")
            cursor.execute("UPDATE users SET full_name = %s, email = %s, phone = %s WHERE id = %s AND account_status = 'active'", (full_name.strip(), normalise_email(email), phone.strip() if phone and phone.strip() else None, user_id))
            # MySQL reports zero affected rows when an UPDATE writes identical
            # values, so rowcount alone cannot tell "no such active account"
            # apart from "nothing needed changing".  Confirm the account first.
            if not getattr(cursor, "rowcount", 1):
                cursor.execute("SELECT id FROM users WHERE id = %s AND account_status = 'active'", (user_id,))
                if not cursor.fetchone(): raise AuthenticationError("Account is unavailable.")
            self._audit(cursor, user_id, "profile_updated"); connection.commit()
            return self.get_profile(user_id)
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Profile update failed")
            raise AuthenticationError("We could not update the profile. Please try again.") from error
        finally:
            cursor.close(); connection.close()

    def change_password(self, user_id: int, current_password: str, new_password: str) -> None:
        _validate_registration("valid", "placeholder@example.com", new_password)
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT password_hash FROM users WHERE id = %s AND account_status = 'active'", (user_id,))
            row = cursor.fetchone()
            try: verified = bool(row) and PASSWORD_HASHER.verify(row["password_hash"], current_password)
            except (VerifyMismatchError, InvalidHashError): verified = False
            if not verified: raise AuthenticationError("Current password is incorrect.")
            # Bumping session_version invalidates all previously issued sessions.
            cursor.execute("UPDATE users SET password_hash = %s, session_version = session_version + 1 WHERE id = %s", (PASSWORD_HASHER.hash(new_password), user_id))
            self._audit(cursor, user_id, "password_changed"); connection.commit()
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Password change failed")
            raise AuthenticationError("We could not change the password. Please try again.") from error
        finally:
            cursor.close(); connection.close()

    def delete_own_account(self, user_id: int, current_password: str) -> DeletedAccount:
        """Permanently remove a non-owner account after a password re-check.

        All relational changes happen in one transaction.  The returned storage
        keys deliberately contain no user-facing metadata and are used by the
        API layer only after commit to remove private upload objects.
        """
        if not current_password:
            raise AuthenticationError("Enter your current password to delete your account.")
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT password_hash FROM users WHERE id = %s AND account_status = 'active' FOR UPDATE", (user_id,))
            account = cursor.fetchone()
            if not account:
                raise AuthenticationError("Account is unavailable.")
            try:
                verified = PASSWORD_HASHER.verify(account["password_hash"], current_password)
            except (VerifyMismatchError, InvalidHashError):
                verified = False
            if not verified:
                raise AuthenticationError("Current password is incorrect.")
            cursor.execute("SELECT 1 FROM owner_admin_assignment WHERE user_id = %s", (user_id,))
            if cursor.fetchone():
                raise AuthenticationError("Owner administrator accounts cannot be deleted here. Transfer ownership first.")
            cursor.execute("SELECT storage_key FROM uploaded_files WHERE user_id = %s FOR UPDATE", (user_id,))
            storage_keys = tuple(str(row["storage_key"]) for row in cursor.fetchall())
            # Child rows are explicitly removed before users because the existing
            # schema intentionally uses RESTRICT for most account relationships.
            for table in ("account_action_tokens", "user_sessions", "uploaded_files", "upload_history", "sales_goals", "saved_reports", "user_preferences"):
                cursor.execute(f"DELETE FROM {table} WHERE user_id = %s", (user_id,))
            # Retain security-event timestamps while severing personal linkage.
            cursor.execute("UPDATE audit_logs SET user_id = NULL WHERE user_id = %s", (user_id,))
            cursor.execute("DELETE FROM users WHERE id = %s", (user_id,))
            if not getattr(cursor, "rowcount", 1):
                raise AuthenticationError("Account is unavailable.")
            connection.commit()
            return DeletedAccount(storage_keys=storage_keys)
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Account deletion failed")
            raise AuthenticationError("Your account could not be deleted. No changes were saved.") from error
        finally:
            cursor.close(); connection.close()

    def issue_account_action_token(self, email: str, purpose: str, *, min_interval_seconds: int = 60) -> AccountActionToken | None:
        """Create a hashed, expiring, single-use action token without exposing account existence."""
        if purpose not in {"password_reset", "email_verification"}:
            raise ValueError("Unsupported account action.")
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id, email, full_name, phone, account_status, session_version, created_at, last_login_at FROM users WHERE email = %s AND account_status = 'active'", (normalise_email(email),))
            row = cursor.fetchone()
            if not row:
                connection.commit(); return None
            cursor.execute("SELECT created_at FROM account_action_tokens WHERE user_id = %s AND purpose = %s ORDER BY id DESC LIMIT 1", (row["id"], purpose))
            recent = cursor.fetchone()
            if recent and isinstance(recent.get("created_at"), datetime):
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                if (now - recent["created_at"].replace(tzinfo=None)).total_seconds() < min_interval_seconds:
                    connection.commit(); return None
            cursor.execute("UPDATE account_action_tokens SET used_at = CURRENT_TIMESTAMP WHERE user_id = %s AND purpose = %s AND used_at IS NULL", (row["id"], purpose))
            raw = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            cursor.execute("INSERT INTO account_action_tokens (user_id, token_hash, purpose, expires_at) VALUES (%s, %s, %s, DATE_ADD(CURRENT_TIMESTAMP, INTERVAL 24 HOUR))", (row["id"], token_hash, purpose))
            self._audit(cursor, row["id"], "password_reset_requested" if purpose == "password_reset" else "email_verification_requested")
            connection.commit()
            return AccountActionToken(raw=raw, user=self._profile(row))
        except Exception as error:
            connection.rollback(); logger.exception("Account action token issue failed")
            raise AuthenticationError("Account recovery is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def reset_password_with_token(self, token: str, new_password: str) -> str:
        """Complete a reset; returns the account email so a notice can be sent."""
        _validate_registration("valid", "placeholder@example.com", new_password)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT t.id, t.user_id, u.email FROM account_action_tokens t INNER JOIN users u ON u.id = t.user_id WHERE t.token_hash = %s AND t.purpose = 'password_reset' AND t.used_at IS NULL AND t.expires_at > CURRENT_TIMESTAMP AND u.account_status = 'active' FOR UPDATE", (token_hash,))
            row = cursor.fetchone()
            if not row: raise AuthenticationError("This password reset link is invalid or has expired.")
            cursor.execute("UPDATE users SET password_hash = %s, session_version = session_version + 1 WHERE id = %s", (PASSWORD_HASHER.hash(new_password), row["user_id"]))
            cursor.execute("UPDATE account_action_tokens SET used_at = CURRENT_TIMESTAMP WHERE id = %s AND used_at IS NULL", (row["id"],))
            self._audit(cursor, row["user_id"], "password_reset_completed")
            connection.commit()
            return str(row["email"])
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Password reset failed")
            raise AuthenticationError("We could not reset the password. Please try again.") from error
        finally:
            cursor.close(); connection.close()

    def verify_email_token(self, token: str) -> None:
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id, user_id FROM account_action_tokens WHERE token_hash = %s AND purpose = 'email_verification' AND used_at IS NULL AND expires_at > CURRENT_TIMESTAMP FOR UPDATE", (token_hash,))
            row = cursor.fetchone()
            if not row: raise AuthenticationError("This verification link is invalid or has expired.")
            cursor.execute("UPDATE account_action_tokens SET used_at = CURRENT_TIMESTAMP WHERE id = %s AND used_at IS NULL", (row["id"],))
            cursor.execute("UPDATE users SET email_verified_at = COALESCE(email_verified_at, CURRENT_TIMESTAMP) WHERE id = %s", (row["user_id"],))
            self._audit(cursor, row["user_id"], "email_verified")
            connection.commit()
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Email verification failed")
            raise AuthenticationError("We could not verify this email. Please try again.") from error
        finally:
            cursor.close(); connection.close()

    def logout(self, user_id: int) -> None:
        """Record a logout using the server-side identity; session clearing is UI-owned."""
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            self._audit(cursor, user_id, "logout")
            connection.commit()
        except Exception:
            connection.rollback()
            logger.exception("Logout audit failed")
        finally:
            cursor.close(); connection.close()

    def record_upload(self, user_id: int, filename: str, file_type: str, sha256: str, row_count: int, validation_status: str, upload_status: str = "processed") -> None:
        """Persist metadata only; uploaded bytes are never written to MySQL."""
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "INSERT INTO upload_history (user_id, original_filename, file_type, file_sha256, row_count, upload_status, validation_status) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (user_id, filename, file_type, sha256, row_count, upload_status, validation_status),
            )
            self._audit(cursor, user_id, "upload_recorded")
            connection.commit()
        except Exception as error:
            connection.rollback(); logger.exception("Upload metadata write failed")
            raise AuthenticationError("Upload history is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def list_upload_history(self, user_id: int) -> list[dict]:
        """The authenticated identity is mandatory, preventing cross-user reads."""
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT original_filename, file_type, uploaded_at, row_count, upload_status, validation_status FROM upload_history WHERE user_id = %s ORDER BY uploaded_at DESC, id DESC",
                (user_id,),
            )
            return list(cursor.fetchall())
        except Exception as error:
            logger.exception("Upload history read failed")
            raise AuthenticationError("Upload history is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def create_uploaded_file(self, user_id: int, upload_id: str, filename: str, file_type: str,
                             sha256: str, row_count: int, size_bytes: int, storage_key: str) -> None:
        """Persist only metadata for a file already validated and stored server-side."""
        try:
            UUID(upload_id)
        except (ValueError, TypeError) as error:
            raise AuthenticationError("Uploaded file is unavailable.") from error
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "INSERT INTO uploaded_files (id, user_id, original_filename, file_type, file_sha256, row_count, size_bytes, storage_key) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (upload_id, user_id, filename, file_type, sha256, row_count, size_bytes, storage_key),
            )
            self._audit(cursor, user_id, "persistent_upload_created")
            connection.commit()
        except Exception as error:
            connection.rollback(); logger.exception("Persistent upload metadata write failed")
            raise AuthenticationError("Uploaded file metadata is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def list_uploaded_files(self, user_id: int) -> list[dict]:
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT id, original_filename, file_type, file_sha256, row_count, size_bytes, validation_status, storage_key, created_at FROM uploaded_files WHERE user_id = %s ORDER BY created_at DESC, id DESC",
                (user_id,),
            )
            return list(cursor.fetchall())
        except Exception as error:
            logger.exception("Persistent upload list failed")
            raise AuthenticationError("Uploaded files are temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def get_uploaded_file(self, user_id: int, upload_id: str) -> dict:
        """Fetch one record only when its owner is the authenticated user."""
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT id, original_filename, file_type, file_sha256, row_count, size_bytes, validation_status, storage_key, created_at FROM uploaded_files WHERE id = %s AND user_id = %s",
                (upload_id, user_id),
            )
            record = cursor.fetchone()
            if not record:
                raise AuthenticationError("Uploaded file is unavailable.")
            return dict(record)
        except AuthenticationError:
            raise
        except Exception as error:
            logger.exception("Persistent upload read failed")
            raise AuthenticationError("Uploaded file is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def delete_uploaded_file(self, user_id: int, upload_id: str) -> None:
        """Delete metadata with an owner predicate; caller removes only the returned owned path."""
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("DELETE FROM uploaded_files WHERE id = %s AND user_id = %s", (upload_id, user_id))
            if not getattr(cursor, "rowcount", 1):
                raise AuthenticationError("Uploaded file is unavailable.")
            self._audit(cursor, user_id, "persistent_upload_deleted")
            connection.commit()
        except AuthenticationError:
            connection.rollback(); raise
        except Exception as error:
            connection.rollback(); logger.exception("Persistent upload delete failed")
            raise AuthenticationError("Uploaded file could not be deleted.") from error
        finally:
            cursor.close(); connection.close()

    def list_goals(self, user_id: int) -> list[dict]:
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id, goal_name, period_start, period_end, target_sales, target_profit, target_category FROM sales_goals WHERE user_id = %s ORDER BY period_start DESC, id DESC", (user_id,))
            return list(cursor.fetchall())
        finally:
            cursor.close(); connection.close()

    def save_goal(self, user_id: int, goal: dict) -> None:
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            if goal.get("id"):
                cursor.execute("UPDATE sales_goals SET goal_name=%s, period_start=%s, period_end=%s, target_sales=%s, target_profit=%s, target_category=%s WHERE id=%s AND user_id=%s", (goal["goal_name"], goal["period_start"], goal["period_end"], goal["target_sales"], goal.get("target_profit"), goal.get("target_category"), goal["id"], user_id))
            else:
                cursor.execute("INSERT INTO sales_goals (user_id, goal_name, period_start, period_end, target_sales, target_profit, target_category) VALUES (%s,%s,%s,%s,%s,%s,%s)", (user_id, goal["goal_name"], goal["period_start"], goal["period_end"], goal["target_sales"], goal.get("target_profit"), goal.get("target_category")))
            self._audit(cursor, user_id, "goal_saved"); connection.commit()
        except Exception as error:
            connection.rollback(); raise AuthenticationError("Goal storage is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def delete_goal(self, user_id: int, goal_id: int) -> None:
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("DELETE FROM sales_goals WHERE id = %s AND user_id = %s", (goal_id, user_id))
            self._audit(cursor, user_id, "goal_deleted"); connection.commit()
        except Exception as error:
            connection.rollback(); raise AuthenticationError("Goal storage is temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def save_report(self, user_id: int, report_name: str, report_type: str, filter_config: str) -> None:
        if not report_name.strip() or len(report_name.strip()) > 150:
            raise AuthenticationError("Enter a report name of up to 150 characters.")
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("INSERT INTO saved_reports (user_id, report_name, report_type, filter_config) VALUES (%s, %s, %s, %s)", (user_id, report_name.strip(), report_type, filter_config))
            self._audit(cursor, user_id, "report_saved"); connection.commit()
        except Exception as error:
            connection.rollback()
            # MySQL error 1062 is the uq_saved_reports_user_name unique key: the
            # user already has a report with this name. Surface that instead of
            # a misleading storage failure.
            if getattr(error, "errno", None) == 1062 or (error.args and error.args[0] == 1062):
                raise AuthenticationError("A saved report with this name already exists. Choose a different name.") from error
            raise AuthenticationError("Report metadata could not be saved.") from error
        finally:
            cursor.close(); connection.close()

    def list_reports(self, user_id: int) -> list[dict]:
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id, report_name, report_type, filter_config, created_at FROM saved_reports WHERE user_id = %s ORDER BY created_at DESC, id DESC", (user_id,))
            return list(cursor.fetchall())
        finally:
            cursor.close(); connection.close()

    def delete_report(self, user_id: int, report_id: int) -> None:
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("DELETE FROM saved_reports WHERE id = %s AND user_id = %s", (report_id, user_id))
            self._audit(cursor, user_id, "report_deleted"); connection.commit()
        except Exception as error:
            connection.rollback(); raise AuthenticationError("Report metadata could not be deleted.") from error
        finally:
            cursor.close(); connection.close()

    def get_preferences(self, user_id: int) -> dict:
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT preferences FROM user_preferences WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()
            if not row:
                return {"currency": "INR", "date_format": "DD MMM YYYY", "default_period": "30d", "compact_mode": False}
            preferences = row.get("preferences") if isinstance(row, dict) else None
            if isinstance(preferences, str):
                preferences = json.loads(preferences)
            return dict(preferences) if isinstance(preferences, dict) else {"currency": "INR", "date_format": "DD MMM YYYY", "default_period": "30d", "compact_mode": False}
        except Exception as error:
            logger.exception("Preference read failed")
            raise AuthenticationError("Preferences are temporarily unavailable.") from error
        finally:
            cursor.close(); connection.close()

    def save_preferences(self, user_id: int, preferences: dict) -> None:
        connection = self._connection_factory(); cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "INSERT INTO user_preferences (user_id, preferences) VALUES (%s, %s) "
                "ON DUPLICATE KEY UPDATE preferences = VALUES(preferences)",
                (user_id, json.dumps(preferences, separators=(",", ":"), ensure_ascii=False)),
            )
            connection.commit()
        except Exception as error:
            connection.rollback(); logger.exception("Preference write failed")
            raise AuthenticationError("Preferences could not be saved.") from error
        finally:
            cursor.close(); connection.close()
