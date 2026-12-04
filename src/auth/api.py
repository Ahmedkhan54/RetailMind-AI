"""FastAPI routes for the existing MySQL-backed RetailMind account services."""
from __future__ import annotations
from pathlib import Path
from dataclasses import asdict
from datetime import date, datetime, timezone
import hashlib
import ipaddress
import json
import logging
import os
import time
from urllib.parse import quote
from threading import Lock
from typing import Any, Literal

import mysql.connector
from mysql.connector.pooling import MySQLConnectionPool
from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .service import AuthService, AuthenticationError, UserProfile, normalise_email
from .email import (
    DEFAULT_SECURITY_NOTE,
    EmailDeliveryError,
    email_delivery_configured,
    send_account_email,
    send_registration_otp,
    smtp_suppressed_by_host,
)
from .otp import (
    EXISTING_ACCOUNT_NOTICE_COOLDOWN_SECONDS,
    EXISTING_ACCOUNT_NOTICE_LIMIT,
    OTP_GLOBAL_HOURLY_LIMIT,
    OTP_GLOBAL_WINDOW_SECONDS,
    OTP_IP_HOURLY_LIMIT,
    OTP_IP_WINDOW_SECONDS,
    OTP_RESEND_COOLDOWN_SECONDS,
    OTP_TTL_SECONDS,
)
from src.storage import UploadStorageError, UploadStorageUnavailable, storage_from_environment

logger = logging.getLogger(__name__)

COOKIE_NAME = "retailmind_session"
SESSION_LIFETIME_SECONDS = 8 * 60 * 60
_POOL: MySQLConnectionPool | None = None
_POOL_LOCK = Lock()

# --- MySQL TLS trust --------------------------------------------------------
# The CA certificate is deployment configuration, never source material: it is
# git-ignored and supplied either through MYSQL_SSL_CA (a path inside the
# container) or as a secret file mounted into the container. Render mounts
# service secret files under /etc/secrets, which is why that directory is
# searched by default. Paths are reported; certificate contents are never
# printed, logged, returned in an error or committed.
MYSQL_SSL_CA_MOUNT_DIR = Path("/etc/secrets")
MYSQL_SSL_CA_ENV = "MYSQL_SSL_CA"
MYSQL_SSL_CA_MOUNT_NAMES = ("tidb-ca.pem", "mysql-ca.pem")
LOCAL_MYSQL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_CA_INSPECTION_BYTES = 64 * 1024
_PEM_CERTIFICATE_MARKER = b"-----BEGIN CERTIFICATE-----"
_PEM_PRIVATE_KEY_MARKER = b"PRIVATE KEY"


def _describe_ca_problem(path: Path) -> str | None:
    """Explain why ``path`` is unusable as a CA bundle, reading only a prefix.

    The returned text names the problem, never file contents.
    """
    try:
        if not path.exists():
            return "path does not exist inside this container"
        if not path.is_file():
            return "path is not a regular file"
        with path.open("rb") as handle:
            sample = handle.read(_CA_INSPECTION_BYTES)
    except OSError:
        return "file is not readable by the service user"
    if _PEM_CERTIFICATE_MARKER not in sample:
        if _PEM_PRIVATE_KEY_MARKER in sample:
            return "file holds a private key, not a CA certificate"
        return "file is not a PEM CA certificate"
    return None


def resolve_mysql_ssl_ca(project_root: Path | None = None) -> str:
    """Return the CA bundle used to verify the MySQL server certificate.

    Resolution order: ``MYSQL_SSL_CA`` (an absolute path such as a mounted
    secret file), then a secret file mounted at ``/etc/secrets/<name>``, then
    the local development certificate at ``certs/tidb-ca.pem``.  TLS server
    verification is always required for remote hosts; nothing here can disable
    it, and no certificate material is read from an environment value.
    """
    configured = (os.getenv(MYSQL_SSL_CA_ENV) or "").strip()
    if configured:
        path = Path(configured).expanduser()
        problem = _describe_ca_problem(path)
        if problem:
            raise AuthenticationError(
                f"{MYSQL_SSL_CA_ENV} points to {path}, but that {problem}. Mount the "
                "CA certificate into the API container and set "
                f"{MYSQL_SSL_CA_ENV} to its path inside the container (for example "
                "/etc/secrets/tidb-ca.pem). Never paste certificate or key contents "
                "into environment variables."
            )
        return str(path)

    root = Path(project_root) if project_root is not None else _PROJECT_ROOT
    candidates: list[Path] = [
        MYSQL_SSL_CA_MOUNT_DIR / name for name in MYSQL_SSL_CA_MOUNT_NAMES
    ]
    # Local development keeps the certificate outside version control.
    candidates.append(root / "certs" / "tidb-ca.pem")
    for candidate in candidates:
        if _describe_ca_problem(candidate) is None:
            return str(candidate)
    mount_hint = "/etc/secrets/tidb-ca.pem"
    raise AuthenticationError(
        "MySQL SSL certificate is unavailable: this database host is remote, so a "
        "verified TLS connection needs a CA certificate. Add the CA as a Render "
        f"secret file and point {MYSQL_SSL_CA_ENV} at it inside the container "
        f"(for example {mount_hint}), or place certs/tidb-ca.pem for local "
        "development. Certificate contents are never accepted from the environment."
    )


def database_connection():
    """Check out a pooled MySQL connection for one short request.

    A fresh TLS-authenticated connection for every query dominated request
    latency (especially against TiDB Cloud). The pool keeps a small bounded
    set of reusable connections; callers still close them in `finally`, which
    returns them to the pool instead of dropping the socket.
    """
    global _POOL
    required = ("MYSQL_HOST", "MYSQL_PORT", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DATABASE")
    if any(not os.getenv(name) for name in required):
        raise AuthenticationError("MySQL connection settings are unavailable.")
    password = os.environ["MYSQL_PASSWORD"]
    try:
        port = int(os.environ["MYSQL_PORT"])
    except ValueError as error:
        raise AuthenticationError("MySQL connection settings are unavailable.") from error
    host = os.environ["MYSQL_HOST"]
    connection_options = {
        "host": host,
        "port": port,
        "user": os.environ["MYSQL_USER"],
        "password": password,
        "database": os.environ["MYSQL_DATABASE"],
        "connection_timeout": 15,
    }

    # TiDB Cloud requires TLS. Local MySQL development can remain non-TLS.
    # Server certificate verification is never downgraded for a remote host.
    if host not in LOCAL_MYSQL_HOSTS:
        connection_options.update(
            ssl_ca=resolve_mysql_ssl_ca(),
            ssl_verify_cert=True,
            ssl_verify_identity=True,
        )

    if _POOL is None:
        with _POOL_LOCK:
            if _POOL is None:
                try:
                    pool_size = max(1, min(int(os.getenv("RETAILMIND_DB_POOL_SIZE", "5")), 20))
                except ValueError:
                    pool_size = 5
                _POOL = MySQLConnectionPool(
                    pool_name=f"rm{os.getpid()}",
                    pool_size=pool_size,
                    pool_reset_session=True,
                    **connection_options,
                )
    try:
        connection = _POOL.get_connection()
        # A pooled socket may have been dropped while idle. Validate it before
        # handing it to a request; reconnect in place instead of failing auth.
        connection.ping(reconnect=True, attempts=2, delay=0)
        return connection
    except mysql.connector.Error as error:
        raise AuthenticationError("The account database is temporarily unavailable.") from error


def auth_service() -> AuthService:
    return AuthService(database_connection)


API_TOKEN = os.environ.get("RETAILMIND_API_TOKEN")


def require_api_token(authorization: str | None = Header(default=None)) -> None:
    import secrets

    if API_TOKEN and not secrets.compare_digest(authorization or "", f"Bearer {API_TOKEN}"):
        raise HTTPException(status_code=401, detail="A valid backend token is required.")


def _safe_profile(user: UserProfile) -> dict:
    return asdict(user)


def _cookie_secure() -> bool:
    """Honour an explicit override, then known HTTPS deployments.

    Never force Secure on plain HTTP (for example localhost) or the browser will
    silently drop the session cookie. Production HTTPS environments should set
    RETAILMIND_COOKIE_SECURE=true.
    """
    explicit = os.getenv("RETAILMIND_COOKIE_SECURE", "").strip().lower()
    if explicit in {"1", "true", "yes", "on"}:
        return True
    if explicit in {"0", "false", "no", "off"}:
        return False
    if os.getenv("VERCEL_ENV") in {"production", "preview"}:
        return True
    return os.getenv("RETAILMIND_PUBLIC_ORIGIN", "").strip().lower().startswith("https://")


def _set_session_cookie(response: Response, session_id: str, secret: str) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=f"{session_id}.{secret}",
        max_age=SESSION_LIFETIME_SECONDS,
        httponly=True,
        secure=_cookie_secure(),
        samesite="lax",
        path="/",
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=COOKIE_NAME, path="/", httponly=True, samesite="lax")


def _session_pair(cookie_value: str | None) -> tuple[str, str]:
    if not cookie_value or "." not in cookie_value:
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    session_id, secret = cookie_value.split(".", 1)
    if not session_id or not secret or len(cookie_value) > 512:
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    return session_id, secret


def _raise_auth_error(error: AuthenticationError, *, fallback_status: int = 422) -> None:
    message = str(error)
    if message.startswith("Owner administrator"):
        status = 403
    elif message.startswith("Session") or message == "Account is unavailable.":
        status = 401
    elif "temporarily unavailable" in message or "connection settings" in message:
        status = 503
    elif message == "Invalid email or password.":
        status = 401
    else:
        status = fallback_status
    raise HTTPException(status_code=status, detail=message) from error


def require_authenticated_user(
    session_cookie: str | None = Cookie(default=None, alias=COOKIE_NAME),
) -> UserProfile:
    session_id, secret = _session_pair(session_cookie)
    try:
        return auth_service().validate_user_session(session_id, secret)
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=401)


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=1024)


class RegistrationRequest(BaseModel):
    full_name: str = Field(min_length=1, max_length=150)
    email: str = Field(min_length=3, max_length=254)
    phone: str | None = Field(default=None, max_length=32)
    password: str = Field(min_length=12, max_length=1024)


class RegistrationVerifyRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    otp: str = Field(min_length=6, max_length=6)


class RegistrationEmailRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class ProfileUpdate(BaseModel):
    full_name: str = Field(min_length=1, max_length=150)
    email: str = Field(min_length=3, max_length=254)
    phone: str | None = Field(default=None, max_length=32)


class PasswordUpdate(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)
    new_password: str = Field(min_length=12, max_length=1024)


class AccountDeletionRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)
    confirmation: Literal["DELETE MY ACCOUNT"]


class PasswordResetRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class PasswordResetConfirm(BaseModel):
    token: str = Field(min_length=32, max_length=512)
    new_password: str = Field(min_length=12, max_length=1024)


class VerificationRequest(BaseModel):
    token: str = Field(min_length=32, max_length=512)


class GoalInput(BaseModel):
    id: int | None = Field(default=None, gt=0)
    goal_name: str = Field(min_length=1, max_length=150)
    period_start: date
    period_end: date
    target_sales: float = Field(gt=0)
    target_profit: float | None = Field(default=None, ge=0)
    target_category: str | None = Field(default=None, max_length=100)


class ReportInput(BaseModel):
    report_name: str = Field(min_length=1, max_length=150)
    report_type: Literal["overview", "sales", "profitability", "products", "customers", "inventory", "forecast", "custom"]
    filters: dict = Field(default_factory=dict)


class PreferencesInput(BaseModel):
    currency: Literal["INR", "USD", "EUR", "GBP"] = "INR"
    date_format: Literal["DD MMM YYYY", "MM/DD/YYYY", "YYYY-MM-DD"] = "DD MMM YYYY"
    default_period: Literal["7d", "30d", "90d", "12m"] = "30d"
    compact_mode: bool = False


router = APIRouter(prefix="/api", dependencies=[Depends(require_api_token)])


def _public_frontend_url(path: str, token: str) -> str:
    origin = os.getenv("FRONTEND_URL", "").strip().rstrip("/")
    if not origin.startswith(("https://", "http://localhost", "http://127.0.0.1")):
        raise AuthenticationError("The account email link is not configured.")
    separator = "&" if "?" in path else "?"
    return f"{origin}{path}{separator}token={quote(token, safe='')}"


# --- Account email delivery health -----------------------------------------
# One deployment-wide flag, never a per-address result: while the mail transport
# is failing, every address gets the same answer, so these endpoints still cannot
# be used to tell registered addresses from unknown ones.
_EMAIL_RETRY_SECONDS = 60
_EMAIL_FAILED_AT: float | None = None


def _note_email_delivery(delivered: bool) -> None:
    global _EMAIL_FAILED_AT
    _EMAIL_FAILED_AT = None if delivered else time.monotonic()


def _require_mail_transport() -> None:
    """Refuse to promise an email this deployment cannot currently send.

    Only the transport is checked: the registration code message carries no
    link, so it must not depend on ``FRONTEND_URL`` (`_require_account_email`
    adds that requirement for the link-bearing reset and verification mails).
    """
    if not email_delivery_configured():
        blocked_smtp = (
            " The SMTP settings on this service are ignored because Render blocks outbound "
            "SMTP ports 25/465/587."
            if smtp_suppressed_by_host()
            else ""
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "Account email is not configured on this deployment. Set BREVO_API_KEY and "
                "BREVO_SENDER_EMAIL (recommended), RESEND_API_KEY and SMTP_FROM_EMAIL, or the "
                "SMTP_HOST, SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD and SMTP_FROM_EMAIL "
                "fallback, on the API service." + blocked_smtp
            ),
        )
    if _EMAIL_FAILED_AT is not None and (time.monotonic() - _EMAIL_FAILED_AT) < _EMAIL_RETRY_SECONDS:
        raise HTTPException(
            status_code=503,
            detail="Account email delivery is temporarily unavailable. Please try again in a minute.",
        )


def _require_account_email() -> None:
    """Transport plus a public frontend origin, for link-bearing emails."""
    _require_mail_transport()
    try:
        _public_frontend_url("/login", "configuration-check")
    except AuthenticationError:
        raise HTTPException(
            status_code=503,
            detail=(
                "Account email links are not configured. Set FRONTEND_URL to the public "
                "frontend origin, for example the deployed Netlify site."
            ),
        ) from None


# --- registration abuse limits ---------------------------------------------
# The per-address cap inside the challenge table protects one mailbox; these
# counters protect the deployment's mail quota from one caller. All of them are
# charged in MySQL, so they survive a restart and are shared by every worker.

def _positive_int_env(name: str, default: int, *, maximum: int) -> int:
    try:
        value = int((os.getenv(name) or "").strip() or default)
    except ValueError:
        return default
    return max(1, min(value, maximum))


def _otp_send_limits() -> tuple[int, int]:
    """(per-IP hourly limit, deployment-wide hourly limit)."""
    return (
        _positive_int_env("RETAILMIND_OTP_IP_HOURLY_LIMIT", OTP_IP_HOURLY_LIMIT, maximum=1_000),
        _positive_int_env("RETAILMIND_OTP_GLOBAL_HOURLY_LIMIT", OTP_GLOBAL_HOURLY_LIMIT, maximum=50_000),
    )


def _client_ip(request: Request | None) -> str:
    """The bucket key for one caller, or ``unknown``.

    The same-origin proxy sets ``x-retailmind-client-ip`` from the platform's
    edge header; anything that is not a single valid IP (a chain, a hostname, an
    injection attempt) collapses to the shared ``unknown`` bucket, so it can
    never be used to mint unlimited buckets.
    """
    if request is None:
        return "unknown"
    candidate = (request.headers.get("x-retailmind-client-ip") or "").strip()
    if not candidate:
        candidate = getattr(getattr(request, "client", None), "host", "") or ""
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return "unknown"


def _notice_bucket(email: str) -> str:
    """A bounded key for one address's notice cooldown (no address is stored)."""
    digest = hashlib.sha256(normalise_email(email).encode("utf-8")).hexdigest()[:32]
    return f"notice:{digest}"


def _consume_registration_budget(service: AuthService, request: Request | None) -> None:
    """Charge per-IP and deployment-wide budget, or answer 429.

    The answer is keyed on the caller, never on the address, so it cannot be
    used to tell a registered address from an unknown one.
    """
    ip_limit, global_limit = _otp_send_limits()
    buckets = [
        (f"ip:{_client_ip(request)}", ip_limit, OTP_IP_WINDOW_SECONDS),
        ("global:registration-otp", global_limit, OTP_GLOBAL_WINDOW_SECONDS),
    ]
    allowed, retry_after = service.consume_registration_send_budget(buckets)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many registration attempts from this address. Please try again later.",
            headers={"Retry-After": str(max(1, int(retry_after)))},
        )


_PURGE_INTERVAL_SECONDS = 60 * 60
_LAST_PURGE_AT: float | None = None
_PURGE_LOCK = Lock()


def _maybe_purge_expired_challenges(service: AuthService) -> None:
    """Best-effort retention sweep, at most once per process per hour.

    Render's free plan has no cron, so a bounded sweep rides along with a real
    registration instead of requiring a scheduler. It never raises: cleanup can
    never fail a user's request.
    """
    global _LAST_PURGE_AT
    now = time.monotonic()
    with _PURGE_LOCK:
        if _LAST_PURGE_AT is not None and (now - _LAST_PURGE_AT) < _PURGE_INTERVAL_SECONDS:
            return
        _LAST_PURGE_AT = now
    try:
        removed = service.purge_expired_registration_otp_challenges()
    except Exception:
        logger.warning("Expired registration challenge cleanup did not run")
        return
    if removed:
        logger.info("Removed %s expired registration challenges", removed)


def _deliver_account_action(action, *, purpose: str) -> bool:
    """Email only after a token is persisted; token and credentials are never logged."""
    if action is None:
        return False
    delivered = False
    try:
        if purpose == "password_reset":
            send_account_email(
                recipient=action.user.email, subject="Reset your RetailMind AI password",
                heading="Reset your password", body="We received a request to reset your RetailMind AI password. This link expires in 24 hours and can be used once.",
                action_label="Reset password", action_url=_public_frontend_url("/login?action=password-reset", action.raw),
            )
        else:
            send_account_email(
                recipient=action.user.email, subject="Confirm your RetailMind AI account",
                heading=f"Welcome to RetailMind AI, {action.user.full_name}", body="Your account was created successfully. Confirm your email address to complete account setup. This link expires in 24 hours and can be used once.",
                action_label="Confirm email", action_url=_public_frontend_url("/login?action=email-verification", action.raw),
            )
        auth_service().record_activity(action.user.id, "account_email_sent")
        delivered = True
    except (EmailDeliveryError, AuthenticationError):
        logger.warning("Account email delivery unavailable for %s", purpose)
        try:
            auth_service().record_activity(action.user.id, "account_email_failed", "failure")
        except AuthenticationError:
            pass
    _note_email_delivery(delivered)
    return delivered


# --- account activity notices ----------------------------------------------
# These are best effort by design: a registered user must still be able to sign
# in, reset a password or delete an account when the mail provider is down. A
# failed notice is recorded as an audit event and never changes the response.
_LOGIN_NOTICE_SECONDS = 15 * 60
_SECURITY_ALERT_SECONDS = 60 * 60
_FAILED_LOGIN_ALERT_THRESHOLD = 5
_LOGIN_NOTICE_SENT: dict[int, float] = {}
_SECURITY_ALERT_SENT: dict[int, float] = {}
_NOTICE_LOCK = Lock()


def _format_utc(moment: datetime | None = None) -> str:
    value = moment or datetime.now(timezone.utc)
    return value.astimezone(timezone.utc).strftime("%d %b %Y, %H:%M UTC")


def _send_notice(
    *, recipient: str, subject: str, heading: str, body: str, user_id: int | None = None,
    details: tuple[tuple[str, str], ...] = (), security_note: str | None = None,
    action_label: str = "", action_url: str = "",
) -> bool:
    """Send one branded notice; returns whether the provider accepted it."""
    if not email_delivery_configured():
        return False
    try:
        send_account_email(
            recipient=recipient, subject=subject, heading=heading, body=body,
            details=tuple(details), action_label=action_label, action_url=action_url,
            security_note=DEFAULT_SECURITY_NOTE if security_note is None else security_note,
        )
    except (EmailDeliveryError, AuthenticationError):
        logger.warning("Account notice email was not delivered")
        # A failed notice is real evidence the transport is down: make the
        # account-email gate report it instead of promising the next send.
        _note_email_delivery(False)
        if user_id is not None:
            try:
                auth_service().record_activity(user_id, "account_email_failed", "failure")
            except AuthenticationError:
                pass
        return False
    _note_email_delivery(True)
    if user_id is not None:
        try:
            auth_service().record_activity(user_id, "account_email_sent")
        except AuthenticationError:
            pass
    return True


def _notify_successful_login(user: UserProfile) -> bool:
    """Sign-in alert, at most one per user per window, never for failed attempts."""
    now = time.monotonic()
    with _NOTICE_LOCK:
        previous = _LOGIN_NOTICE_SENT.get(user.id)
        if previous is not None and (now - previous) < _LOGIN_NOTICE_SECONDS:
            return False
        _LOGIN_NOTICE_SENT[user.id] = now
    return _send_notice(
        recipient=user.email,
        user_id=user.id,
        subject="New sign-in to your RetailMind AI account",
        heading="New sign-in to your account",
        body=(
            "Your RetailMind AI account was signed in to successfully. If this was you, "
            "no action is needed."
        ),
        details=(("Date and time", _format_utc()), ("Account", user.email)),
        security_note=(
            "If you do not recognise this sign-in, change your password immediately and "
            "contact your workspace administrator."
        ),
    )


def _maybe_alert_failed_logins(service: AuthService, email: str, account_id: int | None) -> None:
    """Alert the owner after repeated failures, without changing the 401 response."""
    if account_id is None or not email_delivery_configured():
        return
    try:
        attempts = service.recent_failed_login_count(account_id)
    except AuthenticationError:
        return
    if attempts < _FAILED_LOGIN_ALERT_THRESHOLD:
        return
    now = time.monotonic()
    with _NOTICE_LOCK:
        previous = _SECURITY_ALERT_SENT.get(account_id)
        if previous is not None and (now - previous) < _SECURITY_ALERT_SECONDS:
            return
        _SECURITY_ALERT_SENT[account_id] = now
    _send_notice(
        recipient=email,
        user_id=account_id,
        subject="Repeated sign-in attempts on your RetailMind AI account",
        heading="Repeated sign-in attempts blocked",
        body=(
            f"We recorded {attempts} failed sign-in attempts for your account in the last "
            "15 minutes. No session was created and your password was not changed."
        ),
        details=(("Date and time", _format_utc()),),
        security_note=(
            "If these attempts were not yours, reset your password. Your account remains "
            "protected by the existing sign-in checks."
        ),
    )


@router.post("/auth/login")
def login(payload: LoginRequest, response: Response) -> dict:
    service = auth_service()
    try:
        user = service.login(payload.email, payload.password)
        session = service.create_user_session(user.id, SESSION_LIFETIME_SECONDS)
    except AuthenticationError as error:
        if str(error) == "Invalid email or password.":
            account_id = service.record_login_failure(payload.email)
            # A failed attempt never sends the sign-in notice; it may only raise
            # a security alert once several failures are recorded.
            _maybe_alert_failed_logins(service, payload.email, account_id)
        _raise_auth_error(error, fallback_status=401)
    _set_session_cookie(response, session.id, session.secret)
    # Authentication has already succeeded at this point.
    _notify_successful_login(user)
    return {"user": _safe_profile(user), "role": service.get_current_role(user.id)}


def _notify_existing_account(service: AuthService, challenge) -> None:
    """Tell a mailbox owner that an account already exists, at most once a window.

    Without the cooldown an unauthenticated caller could make this endpoint send
    unlimited mail to a known address. The response is identical either way, so
    the cooldown cannot be used to detect whether an account exists.
    """
    try:
        allowed, _ = service.consume_registration_send_budget(
            [(_notice_bucket(challenge.email), EXISTING_ACCOUNT_NOTICE_LIMIT, EXISTING_ACCOUNT_NOTICE_COOLDOWN_SECONDS)]
        )
    except Exception:
        logger.warning("Existing-account notice was not sent: the notice limit could not be checked")
        return
    if not allowed:
        return
    _send_notice(
        recipient=challenge.email,
        subject="You already have a RetailMind AI account",
        heading="This email already has an account",
        body=(
            "Someone tried to create a new RetailMind AI account with this email "
            "address. Sign in with your existing password, or use the forgot-password "
            "link if you need to reset it. No new account was created."
        ),
        security_note=(
            "If this was not you, no action is needed and your account is unchanged."
        ),
    )


@router.post("/auth/register", status_code=202)
def register(payload: RegistrationRequest, request: Request) -> dict:
    """Start an email-verified registration; no account exists yet.

    Nothing is written to ``users`` and no session cookie is issued here. The
    account is created only by ``/auth/register/verify`` when the emailed code
    is confirmed, so an unverified address can never hold a session.
    """
    _require_mail_transport()
    service = auth_service()
    _consume_registration_budget(service, request)
    try:
        challenge = service.start_registration_otp(
            payload.full_name, payload.email, payload.phone, payload.password,
        )
    except AuthenticationError as error:
        _raise_auth_error(error)
    if challenge.existing_account:
        # Enumeration-safe: the response is identical, and only the mailbox owner
        # is told an account already exists (rate-limited separately).
        _notify_existing_account(service, challenge)
    elif challenge.code:
        try:
            send_registration_otp(
                recipient=challenge.email,
                code=challenge.code,
                expires_minutes=OTP_TTL_SECONDS // 60,
            )
        except EmailDeliveryError as error:
            # No account exists yet, so discard the challenge: the user can retry
            # immediately instead of waiting out a cooldown for a code never sent.
            service.discard_registration_otp(challenge.email)
            _note_email_delivery(False)
            raise HTTPException(
                status_code=503,
                detail="We could not send the verification email. Try again in a moment.",
            ) from error
        _note_email_delivery(True)
    _maybe_purge_expired_challenges(service)
    return {
        "verification_required": True,
        "message": "Check your email for a six-digit verification code. It expires in 5 minutes.",
        "expires_in_seconds": OTP_TTL_SECONDS,
        "resend_after_seconds": OTP_RESEND_COOLDOWN_SECONDS,
    }


@router.post("/auth/register/verify", status_code=201)
def verify_registration(payload: RegistrationVerifyRequest, response: Response) -> dict:
    """Verify the emailed code, then create the account and its first session."""
    service = auth_service()
    try:
        user = service.verify_registration_otp(payload.email, payload.otp)
        session = service.create_user_session(user.id, SESSION_LIFETIME_SECONDS)
    except AuthenticationError as error:
        _raise_auth_error(error)
    _set_session_cookie(response, session.id, session.secret)
    _send_notice(
        recipient=user.email,
        user_id=user.id,
        subject="Welcome to RetailMind AI",
        heading=f"Welcome to RetailMind AI, {user.full_name}",
        body=(
            "Your email address is confirmed and your RetailMind AI account is ready. "
            "You can now upload data and open your dashboards."
        ),
        details=(("Account", user.email), ("Confirmed", _format_utc())),
        security_note=(
            "Keep your password private. RetailMind AI never asks for it by email."
        ),
    )
    return {"user": _safe_profile(user), "role": service.get_current_role(user.id)}


@router.post("/auth/register/resend", status_code=202)
def resend_registration_code(payload: RegistrationEmailRequest, request: Request) -> dict:
    """Replace a pending code, subject to the cooldown and hourly cap.

    The replacement is stored only after the provider accepts it, so a failed
    resend leaves the code already in the user's inbox valid.
    """
    _require_mail_transport()
    service = auth_service()
    _consume_registration_budget(service, request)
    try:
        attempt = service.begin_registration_otp_resend(payload.email)
    except AuthenticationError as error:
        _raise_auth_error(error)
    if attempt.code:
        try:
            send_registration_otp(
                recipient=attempt.email,
                code=attempt.code,
                expires_minutes=OTP_TTL_SECONDS // 60,
            )
        except EmailDeliveryError as error:
            # Give the cooldown and hourly unit back; the previous code was never
            # replaced, so the user can keep using it (or retry immediately).
            service.abort_registration_otp_resend(attempt)
            _note_email_delivery(False)
            raise HTTPException(
                status_code=503,
                detail=(
                    "We could not send a new code. Your existing code is still valid "
                    "until it expires. Try again in a moment."
                ),
            ) from error
        service.confirm_registration_otp_resend(attempt)
        _note_email_delivery(True)
        _maybe_purge_expired_challenges(service)
    # Identical wording whether or not a pending registration exists.
    return {
        "message": "If that registration is still pending, a new code is on its way.",
        "expires_in_seconds": OTP_TTL_SECONDS,
        "resend_after_seconds": (
            OTP_RESEND_COOLDOWN_SECONDS if attempt.code
            else max(attempt.retry_after_seconds, OTP_RESEND_COOLDOWN_SECONDS)
        ),
    }


@router.post("/auth/password-reset/request")
def request_password_reset(payload: PasswordResetRequest) -> dict:
    _require_account_email()
    service = auth_service()
    try:
        action = service.issue_account_action_token(payload.email, "password_reset")
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=503)
    _deliver_account_action(action, purpose="password_reset")
    # Identical wording for unknown, throttled, and existing accounts prevents
    # enumeration. It never claims delivery happened: the shared health gate in
    # _require_account_email is what reports a broken mail transport, for every
    # address equally, so a failure cannot be attributed to one account.
    return {
        "ok": True,
        "message": (
            "Request received. If an account exists for that email, a password reset link will be sent. "
            "If it does not arrive within a few minutes, try again or contact your workspace administrator."
        ),
    }


@router.post("/auth/password-reset/confirm")
def confirm_password_reset(payload: PasswordResetConfirm) -> dict:
    try:
        recipient = auth_service().reset_password_with_token(payload.token, payload.new_password)
    except AuthenticationError as error:
        _raise_auth_error(error)
    if isinstance(recipient, str) and recipient:
        _send_notice(
            recipient=recipient,
            subject="Your RetailMind AI password was reset",
            heading="Your password was reset",
            body=(
                "The password for your RetailMind AI account was changed with a password "
                "reset link. All other sessions have been signed out."
            ),
            details=(("Date and time", _format_utc()), ("Account", recipient)),
            security_note=(
                "If you did not make this change, reset your password again immediately "
                "and contact your workspace administrator."
            ),
        )
    return {"ok": True, "message": "Password updated. Sign in with your new password."}


@router.post("/auth/email-verification/confirm")
def confirm_email_verification(payload: VerificationRequest) -> dict:
    try:
        auth_service().verify_email_token(payload.token)
    except AuthenticationError as error:
        _raise_auth_error(error)
    return {"ok": True, "message": "Your email address has been confirmed."}


@router.post("/auth/email-verification/resend")
def resend_email_verification(payload: PasswordResetRequest) -> dict:
    # Kept for API compatibility; the separate Resend Confirmation screen was
    # removed from the sign-in page, so nothing in the UI calls this route.
    _require_account_email()
    try:
        action = auth_service().issue_account_action_token(payload.email, "email_verification")
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=503)
    _deliver_account_action(action, purpose="email_verification")
    return {
        "ok": True,
        "message": "Request received. If an account exists for that email, a confirmation link will be sent.",
    }


@router.get("/auth/session")
def current_session(user: UserProfile = Depends(require_authenticated_user)) -> dict:
    try:
        role = auth_service().get_current_role(user.id)
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=503)
    return {"user": _safe_profile(user), "role": role}


@router.post("/auth/logout")
def logout(
    response: Response,
    user: UserProfile = Depends(require_authenticated_user),
    session_cookie: str | None = Cookie(default=None, alias=COOKIE_NAME),
) -> dict:
    session_id, _ = _session_pair(session_cookie)
    service = auth_service()
    try:
        service.revoke_user_session(user.id, session_id)
        service.logout(user.id)
    except AuthenticationError as error:
        _raise_auth_error(error)
    _clear_session_cookie(response)
    return {"ok": True}


@router.put("/auth/profile")
def update_profile(payload: ProfileUpdate, user: UserProfile = Depends(require_authenticated_user)) -> dict:
    try:
        updated = auth_service().update_profile(user.id, payload.full_name, payload.email, payload.phone)
    except AuthenticationError as error:
        _raise_auth_error(error)
    return {"user": _safe_profile(updated)}


@router.post("/auth/password")
def update_password(
    payload: PasswordUpdate,
    response: Response,
    user: UserProfile = Depends(require_authenticated_user),
) -> dict:
    try:
        auth_service().change_password(user.id, payload.current_password, payload.new_password)
    except AuthenticationError as error:
        _raise_auth_error(error)
    _send_notice(
        recipient=user.email,
        user_id=user.id,
        subject="Your RetailMind AI password was changed",
        heading="Your password was changed",
        body=(
            "The password for your RetailMind AI account was changed successfully. Every "
            "other session has been signed out."
        ),
        details=(("Date and time", _format_utc()), ("Account", user.email)),
        security_note=(
            "If you did not change your password, use the forgot-password link "
            "immediately and contact your workspace administrator."
        ),
    )
    _clear_session_cookie(response)
    return {"ok": True, "message": "Password updated. Sign in again with your new password."}


@router.delete("/auth/account")
def delete_account(
    payload: AccountDeletionRequest,
    response: Response,
    user: UserProfile = Depends(require_authenticated_user),
) -> dict:
    """Delete only the authenticated non-owner account; this route is never a GET."""
    try:
        deleted = auth_service().delete_own_account(user.id, payload.current_password)
    except AuthenticationError as error:
        _raise_auth_error(error)

    cleanup_complete = True
    try:
        storage = storage_from_environment(Path(__file__).resolve().parents[2])
        for storage_key in deleted.storage_keys:
            storage.delete(user.id, storage_key)
    except (UploadStorageError, UploadStorageUnavailable, OSError):
        # The database transaction has already completed. Do not recreate an
        # account or leak storage details; production operators must purge the
        # now-unreferenced private object using storage lifecycle controls.
        cleanup_complete = False
        logger.error("Account deleted but one or more private upload objects need cleanup")
    # Sent after the deletion commits; the address is known from the authenticated
    # profile, and no audit row references the removed account.
    _send_notice(
        recipient=user.email,
        subject="Your RetailMind AI account was deleted",
        heading="Your account was deleted",
        body=(
            "Your RetailMind AI account and its sessions, saved reports, goals, preferences "
            "and uploaded-file records were permanently deleted."
        ),
        details=(("Date and time", _format_utc()), ("Account", user.email)),
        security_note=(
            "If you did not request this deletion, contact your workspace administrator "
            "immediately."
        ),
    )
    _clear_session_cookie(response)
    return {
        "ok": True,
        "message": "Your account has been permanently deleted.",
        "file_cleanup_complete": cleanup_complete,
    }


@router.get("/owner-admin/overview")
def owner_overview(user: UserProfile = Depends(require_authenticated_user)) -> dict:
    service = auth_service()
    try:
        service.require_owner_admin(user.id)
        return {
            "owner": service.get_assigned_owner_admin(),
            "accounts": service.list_owner_accounts(user.id),
            "sessions": service.list_owner_sessions(user.id),
            "events": service.list_owner_audit_events(user.id, limit=100),
            "event_counts": service.list_owner_event_counts(user.id),
        }
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=503)


@router.post("/owner-admin/sessions/{session_id}/revoke")
def owner_revoke_session(session_id: str, user: UserProfile = Depends(require_authenticated_user)) -> dict:
    try:
        auth_service().revoke_session_as_owner(user.id, session_id)
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=503)
    return {"ok": True}


@router.get("/goals")
def list_goals(user: UserProfile = Depends(require_authenticated_user)) -> dict:
    try:
        return {"goals": auth_service().list_goals(user.id)}
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=503)


@router.post("/goals", status_code=201)
def save_goal(payload: GoalInput, user: UserProfile = Depends(require_authenticated_user)) -> dict:
    if payload.period_end < payload.period_start:
        raise HTTPException(status_code=422, detail="The goal end date must be on or after its start date.")
    try:
        auth_service().save_goal(user.id, payload.model_dump(mode="json"))
        return {"ok": True}
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=503)


@router.delete("/goals/{goal_id}")
def remove_goal(goal_id: int, user: UserProfile = Depends(require_authenticated_user)) -> dict:
    try:
        auth_service().delete_goal(user.id, goal_id)
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=503)
    return {"ok": True}


@router.get("/preferences")
def get_preferences(user: UserProfile = Depends(require_authenticated_user)) -> dict:
    try:
        return {"preferences": auth_service().get_preferences(user.id)}
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=503)


@router.put("/preferences")
def save_preferences(payload: PreferencesInput, user: UserProfile = Depends(require_authenticated_user)) -> dict:
    try:
        auth_service().save_preferences(user.id, payload.model_dump())
        return {"ok": True, "preferences": payload.model_dump()}
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=503)


@router.get("/reports")
def list_reports(user: UserProfile = Depends(require_authenticated_user)) -> dict:
    try:
        reports = auth_service().list_reports(user.id)
        safe_reports = []
        for report in reports:
            item = dict(report)
            raw_filters = item.pop("filter_config", {})
            try:
                parsed_filters = json.loads(raw_filters) if isinstance(raw_filters, str) else raw_filters
                item["filters"] = parsed_filters if isinstance(parsed_filters, dict) else {}
            except (TypeError, ValueError):
                item["filters"] = {}
            safe_reports.append(item)
        return {"reports": safe_reports}
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=503)


@router.post("/reports", status_code=201)
def save_report(payload: ReportInput, user: UserProfile = Depends(require_authenticated_user)) -> dict:
    filter_config = json.dumps(payload.filters, separators=(",", ":"), ensure_ascii=False)
    if len(filter_config) > 10_000:
        raise HTTPException(status_code=413, detail="Report filters must be smaller than 10 KB.")
    try:
        auth_service().save_report(user.id, payload.report_name, payload.report_type, filter_config)
        return {"ok": True}
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=503)


@router.delete("/reports/{report_id}")
def remove_report(report_id: int, user: UserProfile = Depends(require_authenticated_user)) -> dict:
    try:
        auth_service().delete_report(user.id, report_id)
    except AuthenticationError as error:
        _raise_auth_error(error, fallback_status=503)
    return {"ok": True}
