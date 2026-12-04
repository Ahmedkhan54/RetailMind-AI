"""Registration one-time passcodes: generation, hashing and send policy.

Everything here is pure (no database, no clock, no network) so the security
rules can be unit tested directly:

* a six-digit code from ``secrets`` (never ``random``);
* only a salted PBKDF2 hash is stored, never the code;
* five-minute expiry, five attempts, one use;
* a 60 s resend cooldown and at most five sends per address per hour.

The API and service layers own the transactions; they call these helpers for
every decision so the rules cannot drift between endpoints.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import hmac
import secrets

OTP_LENGTH = 6
OTP_TTL_SECONDS = 5 * 60
OTP_MAX_ATTEMPTS = 5
OTP_RESEND_COOLDOWN_SECONDS = 60
OTP_MAX_SENDS_PER_HOUR = 5
OTP_SEND_WINDOW_SECONDS = 60 * 60

_PBKDF2_ITERATIONS = 120_000
_SALT_BYTES = 16


def generate_otp() -> str:
    """Return a cryptographically secure six-digit code (leading zeros kept)."""
    return f"{secrets.randbelow(10 ** OTP_LENGTH):0{OTP_LENGTH}d}"


def new_salt() -> str:
    """A fresh random salt, hex encoded, stored next to the hash."""
    return secrets.token_hex(_SALT_BYTES)


def hash_otp(code: str, salt: str) -> str:
    """Salted PBKDF2 hash of one code.

    A plain SHA-256 of a six-digit value is trivially brute-forced from a
    database dump; the deliberate work factor makes that impractical.
    """
    digest = hashlib.pbkdf2_hmac("sha256", code.encode("utf-8"), salt.encode("utf-8"), _PBKDF2_ITERATIONS)
    return digest.hex()


def verify_otp(code: str, salt: str, expected_hash: str) -> bool:
    """Constant-time comparison against the stored hash."""
    if not code or not salt or not expected_hash:
        return False
    return hmac.compare_digest(hash_otp(code, salt), expected_hash)


def normalise_otp(raw: str | None) -> str | None:
    """Accept ``123456`` and ``123 456``; reject anything that is not six digits."""
    if raw is None:
        return None
    cleaned = "".join(character for character in str(raw) if not character.isspace() and character != "-")
    if len(cleaned) != OTP_LENGTH or not cleaned.isdigit():
        return None
    return cleaned


@dataclass(frozen=True)
class SendState:
    """The send counters persisted with one challenge row."""

    sends: int
    window_started_at: datetime
    last_sent_at: datetime | None


def cooldown_remaining_seconds(last_sent_at: datetime | None, now: datetime) -> int:
    """Seconds left before another send is allowed (0 means it is allowed)."""
    if last_sent_at is None:
        return 0
    elapsed = (now - last_sent_at).total_seconds()
    if elapsed < 0:
        return OTP_RESEND_COOLDOWN_SECONDS
    return max(0, int(OTP_RESEND_COOLDOWN_SECONDS - elapsed))


def send_allowed(state: SendState | None, now: datetime) -> bool:
    """True when a new code may be generated and delivered."""
    if state is None:
        return True
    if cooldown_remaining_seconds(state.last_sent_at, now) > 0:
        return False
    if (now - state.window_started_at).total_seconds() >= OTP_SEND_WINDOW_SECONDS:
        return True
    return state.sends < OTP_MAX_SENDS_PER_HOUR


def next_send_state(state: SendState | None, now: datetime) -> SendState:
    """Counters after a send: hourly window resets when it has elapsed."""
    if state is None or (now - state.window_started_at).total_seconds() >= OTP_SEND_WINDOW_SECONDS:
        return SendState(sends=1, window_started_at=now, last_sent_at=now)
    return SendState(sends=state.sends + 1, window_started_at=state.window_started_at, last_sent_at=now)


def challenge_expiry(now: datetime) -> datetime:
    return now + timedelta(seconds=OTP_TTL_SECONDS)


def is_expired(expires_at: datetime, now: datetime) -> bool:
    return expires_at <= now


def register_attempt(attempts: int) -> tuple[int, bool]:
    """Return (attempts_after, locked). The fifth wrong code locks the challenge."""
    remaining = attempts + 1
    return remaining, remaining >= OTP_MAX_ATTEMPTS


# --- abuse limits ----------------------------------------------------------
# Every limit below is charged against a durable MySQL counter, never against
# process memory, so it holds across workers and restarts. The per-address cap
# in the challenge row stops one mailbox being flooded; these stop one caller
# (or one deployment) spending the whole mail quota.

OTP_IP_WINDOW_SECONDS = 60 * 60
OTP_IP_HOURLY_LIMIT = 10
OTP_GLOBAL_WINDOW_SECONDS = 60 * 60
OTP_GLOBAL_HOURLY_LIMIT = 120
# An existing address must not be able to receive a "you already have an
# account" notice on every retry: one per window is enough to be useful.
EXISTING_ACCOUNT_NOTICE_COOLDOWN_SECONDS = 15 * 60
EXISTING_ACCOUNT_NOTICE_LIMIT = 1
# Abandoned challenges keep personal data, so they are deleted in bounded
# batches once they have been expired for this long (well past the 5 min TTL).
OTP_CHALLENGE_RETENTION_HOURS = 24
OTP_PURGE_BATCH_SIZE = 200
OTP_PURGE_MAX_BATCHES = 10


@dataclass(frozen=True)
class WindowCounter:
    """One row of a durable fixed-window counter (``registration_send_limits``)."""

    count: int
    window_started_at: datetime


def consume_window(
    counter: WindowCounter | None,
    now: datetime,
    *,
    limit: int,
    window_seconds: int,
) -> tuple[WindowCounter, bool]:
    """Charge one unit to a fixed window and say whether it is allowed.

    A window that has elapsed starts again at one. Once the limit is reached the
    stored counter is returned unchanged, so a refused request cannot make the
    block longer than the current window.
    """
    if counter is None or (now - counter.window_started_at).total_seconds() >= window_seconds:
        return WindowCounter(count=1, window_started_at=now), True
    if counter.count >= limit:
        return counter, False
    return WindowCounter(count=counter.count + 1, window_started_at=counter.window_started_at), True


def window_reset_seconds(counter: WindowCounter | None, now: datetime, window_seconds: int) -> int:
    """Seconds until the window reopens (never negative, never zero-length)."""
    if counter is None:
        return 0
    elapsed = (now - counter.window_started_at).total_seconds()
    return max(1, int(window_seconds - elapsed))
