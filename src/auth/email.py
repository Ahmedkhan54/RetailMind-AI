"""Transactional account email delivery. Credentials never leave the server.

Providers are tried in this order:

* **Brevo HTTPS API** (``BREVO_API_KEY``) — the preferred transport.
* **Resend HTTPS API** (``RESEND_API_KEY``) — kept as an HTTPS fallback.
* **SMTP with TLS** — optional last resort for hosts that allow outbound SMTP.

Every provider uses the same rendered message, so links, branding and wording
cannot drift. No transport reports success unless the remote service accepted
the message, and no key, token or full message body is ever logged.
"""
from __future__ import annotations

from email.message import EmailMessage
from html import escape
import json
import logging
import os
import re
import smtplib
import ssl
import urllib.error
import urllib.request

logger = logging.getLogger(__name__)

BREVO_ENDPOINT = "https://api.brevo.com/v3/smtp/email"
BREVO_TIMEOUT_SECONDS = 10
RESEND_ENDPOINT = "https://api.resend.com/emails"
RESEND_TIMEOUT_SECONDS = 10
DELIVERY_FAILED = "Email delivery is temporarily unavailable."
DEFAULT_SECURITY_NOTE = "If you did not request this, you can safely ignore this email."
_SUPPORT_PATTERN = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_PROVIDER_KEY_VARS = {"Brevo": "BREVO_API_KEY", "Resend": "RESEND_API_KEY"}
_WARNED: set[str] = set()


def _warn_once(key: str, message: str) -> None:
    """Log a configuration problem once per process, so logs stay readable."""
    if key in _WARNED:
        return
    _WARNED.add(key)
    logger.warning(message)


class EmailDeliveryError(Exception):
    """Raised when account email cannot be handed to the configured provider."""


class EmailNotConfigured(EmailDeliveryError):
    """Raised when the deployment has no usable email transport configured."""


# --- configuration ---------------------------------------------------------


def _brevo_key() -> str:
    return os.getenv("BREVO_API_KEY", "").strip()


def _resend_key() -> str:
    return os.getenv("RESEND_API_KEY", "").strip()


def _sender() -> tuple[str, str]:
    """Return (sender address, display name) from the shared sender settings."""
    sender = os.getenv("SMTP_FROM_EMAIL", "").strip()
    name = os.getenv("SMTP_FROM_NAME", "RetailMind AI").strip() or "RetailMind AI"
    return sender, name


def brevo_sender_source() -> str:
    """Where Brevo's sender address comes from: ``brevo``, ``shared`` or ``none``.

    ``none`` also covers a deployment with no Brevo key at all, so a status
    reader cannot mistake an unused shared sender for a working Brevo sender.
    No address is returned, so this is safe to expose on a readiness endpoint.
    """
    if not _brevo_key():
        return "none"
    if os.getenv("BREVO_SENDER_EMAIL", "").strip():
        return "brevo"
    return "shared" if _sender()[0] else "none"


def _brevo_sender() -> tuple[str, str]:
    """Brevo's own sender settings win, then the shared sender settings.

    The fallback is still allowed so an existing deployment that already sends
    from a Brevo-verified ``SMTP_FROM_EMAIL`` keeps working, but it is no longer
    silent: Brevo rejects unverified senders with HTTP 400, which is
    indistinguishable from other failures without this warning.
    """
    shared_email, shared_name = _sender()
    email = os.getenv("BREVO_SENDER_EMAIL", "").strip()
    name = os.getenv("BREVO_SENDER_NAME", "").strip() or shared_name
    if not email:
        email = shared_email
        if email:
            _warn_once(
                "brevo_sender_fallback",
                "BREVO_SENDER_EMAIL is not set; Brevo will send from SMTP_FROM_EMAIL. "
                "Brevo rejects senders that are not verified (HTTP 400), so set "
                "BREVO_SENDER_EMAIL to an address or domain verified in Brevo.",
            )
    return email, name


def _flag_enabled(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def on_render() -> bool:
    """True when this process runs on Render, which blocks outbound SMTP."""
    return _flag_enabled("RENDER")


def smtp_allowed_on_render() -> bool:
    """SMTP is opt-in on Render because that host blocks ports 25, 465 and 587."""
    return _flag_enabled("SMTP_ALLOW_ON_RENDER")


def _smtp_settings() -> tuple[str, int, str, str]:
    host = os.getenv("SMTP_HOST", "").strip()
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    try:
        port = int(os.getenv("SMTP_PORT", "587"))
    except ValueError as error:
        raise EmailNotConfigured("SMTP is not configured.") from error
    if not host or not username or not password or not (1 <= port <= 65535):
        raise EmailNotConfigured("SMTP is not configured.")
    return host, port, username, password


def support_email() -> str:
    """Return the configured support address, or "" when none is set.

    Only a real, configured address is ever rendered: the footer never invents
    a contact address that nobody monitors.
    """
    value = os.getenv("SUPPORT_EMAIL", "").strip()
    return value if value and len(value) <= 254 and _SUPPORT_PATTERN.fullmatch(value) else ""


def brevo_configured() -> bool:
    """True when a Brevo key and a sender address are present. No network access."""
    return bool(_brevo_key() and _brevo_sender()[0])


def resend_configured() -> bool:
    """True when an API key and a sender address are present. No network access."""
    return bool(_resend_key() and _sender()[0])


def smtp_settings_present() -> bool:
    """True when the SMTP variables are complete, regardless of the host."""
    try:
        _smtp_settings()
    except EmailNotConfigured:
        return False
    return bool(_sender()[0])


def smtp_configured() -> bool:
    """True when the SMTP fallback can actually work on this host.

    Render blocks outbound SMTP on ports 25, 465 and 587, so a complete-looking
    SMTP configuration there is a guaranteed failure. It is ignored unless the
    operator sets ``SMTP_ALLOW_ON_RENDER=1`` (for example on a paid host that
    permits SMTP), instead of masking a missing HTTPS provider.
    """
    if on_render() and not smtp_allowed_on_render():
        return False
    return smtp_settings_present()


def smtp_suppressed_by_host() -> bool:
    """SMTP variables are complete but Render blocks the ports they need."""
    return on_render() and not smtp_allowed_on_render() and smtp_settings_present()


def email_provider() -> str:
    """Which transport will be used: ``brevo``, ``resend``, ``smtp`` or ``none``."""
    if brevo_configured():
        return "brevo"
    if resend_configured():
        return "resend"
    if smtp_configured():
        return "smtp"
    return "none"


def email_delivery_configured() -> bool:
    return email_provider() != "none"


def email_status() -> dict[str, object]:
    """Deployment-wide mail configuration for health checks.

    Only booleans, the provider name and the sender *source* are reported: no
    address, key, host or message content ever leaves the process.
    """
    return {
        "provider": email_provider(),
        "configured": email_delivery_configured(),
        "brevo": brevo_configured(),
        "resend": resend_configured(),
        "smtp": smtp_configured(),
        "brevo_sender_source": brevo_sender_source(),
        "smtp_suppressed_on_render": smtp_suppressed_by_host(),
    }


def log_email_configuration() -> str:
    """Log the mail transport once at startup and return the provider name."""
    provider = email_provider()
    if provider == "none":
        logger.warning(
            "Account email is NOT configured: registration, verification and password "
            "reset links will not be sent. Set BREVO_API_KEY and BREVO_SENDER_EMAIL "
            "(or RESEND_API_KEY) on the API service."
        )
    elif provider == "smtp" and on_render():
        logger.warning(
            "Account email provider: SMTP because SMTP_ALLOW_ON_RENDER is set. Render blocks "
            "outbound SMTP on ports 25/465/587, so delivery can still fail; BREVO_API_KEY "
            "with BREVO_SENDER_EMAIL avoids the restriction entirely."
        )
    elif provider == "smtp":
        logger.warning(
            "Account email provider: SMTP (this process is not on Render: RENDER is not set). "
            "Render blocks outbound SMTP on ports 25/465/587, so a Render deployment needs "
            "BREVO_API_KEY with BREVO_SENDER_EMAIL."
        )
    else:
        logger.info("Account email provider: %s (HTTPS API)", provider)
    if smtp_suppressed_by_host():
        logger.warning(
            "SMTP settings are present but ignored because Render blocks outbound SMTP. "
            "Remove the SMTP_* variables or set SMTP_ALLOW_ON_RENDER=1 on a host that "
            "permits SMTP."
        )
    if provider == "brevo" and brevo_sender_source() == "shared":
        # Emits the BREVO_SENDER_EMAIL warning at startup, not after a failure.
        _brevo_sender()
    return provider


def uses_implicit_tls(port: int) -> bool:
    """Port 465 wraps the connection in TLS; 587 negotiates it with STARTTLS.

    Port 587 with STARTTLS is the default. ``SMTP_SECURITY=ssl`` (or port 465)
    selects implicit TLS for providers that only expose SMTPS. There is no
    option that sends credentials over an unencrypted connection.
    """
    explicit = os.getenv("SMTP_SECURITY", "").strip().lower()
    if explicit in {"ssl", "smtps", "implicit"}:
        return True
    if explicit in {"starttls", "explicit"}:
        return False
    return port == 465


# --- message rendering -----------------------------------------------------


def _render(
    *,
    heading: str,
    body: str,
    details: tuple[tuple[str, str], ...] = (),
    action_label: str = "",
    action_url: str = "",
    security_note: str = DEFAULT_SECURITY_NOTE,
) -> tuple[str, str]:
    """Return the plain-text and HTML bodies for one account email.

    The HTML is a single self-contained document with RetailMind AI's green and
    white palette and no remote assets, so it renders in every mail client.
    """
    paragraphs = [part.strip() for part in body.split("\n\n") if part.strip()]
    contact = support_email()
    has_action = bool(action_label and action_url)

    text_parts = [heading, "", *[f"{paragraph}\n" for paragraph in paragraphs]]
    if details:
        text_parts.extend(f"{label}: {value}" for label, value in details)
        text_parts.append("")
    if has_action:
        text_parts.extend([f"{action_label}: {action_url}", ""])
    if security_note:
        text_parts.extend([security_note, ""])
    if contact:
        text_parts.append(f"Need help? Contact {contact}")
    text = "\n".join(text_parts).strip() + "\n"

    detail_rows = "".join(
        f'<tr><td style="padding:6px 12px 6px 0;color:#6b7d72;font-size:13px;white-space:nowrap">{escape(label)}</td>'
        f'<td style="padding:6px 0;font-size:13px;font-weight:600;color:#24352c">{escape(value)}</td></tr>'
        for label, value in details
    )
    details_html = f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:18px 0">{detail_rows}</table>' if detail_rows else ""
    paragraphs_html = "".join(f'<p style="margin:0 0 14px;line-height:1.6">{escape(paragraph)}</p>' for paragraph in paragraphs)
    action_html = (
        f'<p style="margin:26px 0"><a href="{escape(action_url)}" style="display:inline-block;padding:12px 18px;border-radius:8px;'
        f'background:#1e5233;color:#fff;text-decoration:none;font-weight:700">{escape(action_label)}</a></p>'
        if has_action else ""
    )
    security_html = (
        f'<p style="margin:22px 0 0;padding:12px 14px;border-left:3px solid #c8e6c9;background:#f5f9f4;color:#4a5d52;'
        f'font-size:13px;line-height:1.5">{escape(security_note)}</p>'
        if security_note else ""
    )
    support_html = (
        f'<p style="margin:18px 0 0;color:#6b7d72;font-size:13px">Need help? Contact '
        f'<a href="mailto:{escape(contact)}" style="color:#1e5233">{escape(contact)}</a></p>'
        if contact else ""
    )
    html = (
        '<!doctype html><html><body style="margin:0;background:#f5f9f4;font-family:Arial,Helvetica,sans-serif;color:#24352c">'
        '<main style="max-width:600px;margin:24px auto;background:#ffffff;border:1px solid #d4e2d8;border-radius:14px;overflow:hidden">'
        '<header style="padding:24px;background:#1a3a2a;color:#ffffff;font-size:22px;font-weight:700">'
        'RetailMind <span style="color:#81c784">AI</span></header>'
        f'<section style="padding:28px"><h1 style="margin:0 0 16px;color:#1e5233;font-size:22px">{escape(heading)}</h1>'
        f"{paragraphs_html}{details_html}{action_html}{security_html}{support_html}</section>"
        '<footer style="padding:16px 28px;background:#f5f9f4;border-top:1px solid #d4e2d8;color:#6b7d72;font-size:12px">'
        "RetailMind AI &middot; Retail analytics workspace</footer>"
        "</main></body></html>"
    )
    return text, html


# --- transports ------------------------------------------------------------


def _operator_hint(provider: str, status: int) -> str:
    """Explain a provider rejection in operational terms; names no secret."""
    key_var = _PROVIDER_KEY_VARS.get(provider, "the provider API key")
    sender_var = "BREVO_SENDER_EMAIL" if provider == "Brevo" else "SMTP_FROM_EMAIL"
    if status == 400:
        return f"verify that {sender_var} is a sender or domain verified by {provider}"
    if status == 401:
        return f"{key_var} is missing, revoked or wrong"
    if status == 402:
        return f"the {provider} account has no sending credits left"
    if status == 403:
        return f"{key_var} may not send from this sender; check its scopes and verified senders"
    if status == 429:
        return f"the {provider} rate limit or daily quota was reached"
    if 500 <= status < 600:
        return f"{provider} reported a temporary server problem; it is retried on the next request"
    return "the message was not accepted"


def _post_json(*, url: str, payload: dict, headers: dict[str, str], provider: str, timeout: int) -> None:
    """POST a JSON payload and raise unless the provider accepted it.

    Only the provider name, the HTTP status code, an operator hint or the
    exception type is logged; the key, recipient and message body never reach
    the log.
    """
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={**headers, "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "RetailMindAI/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 0) or 0)
            response.read(2048)
    except urllib.error.HTTPError as error:
        # HTTPError carries the provider's response body, which may echo the
        # recipient; only the status code is recorded.
        logger.warning(
            "%s rejected account email: HTTP %s (%s)",
            provider,
            error.code,
            _operator_hint(provider, error.code),
        )
        raise EmailDeliveryError(DELIVERY_FAILED) from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        logger.warning("%s account email transport failed: %s", provider, type(error).__name__)
        raise EmailDeliveryError(DELIVERY_FAILED) from error
    if not 200 <= status < 300:
        logger.warning("%s returned an unexpected status: %s", provider, status)
        raise EmailDeliveryError(DELIVERY_FAILED)


def _send_with_brevo(*, recipient: str, subject: str, text: str, html: str, sender: str, name: str) -> None:
    """POST the message to Brevo's transactional API over HTTPS."""
    _post_json(
        url=BREVO_ENDPOINT,
        payload={
            "sender": {"email": sender, "name": name},
            "to": [{"email": recipient}],
            "subject": subject,
            "textContent": text,
            "htmlContent": html,
        },
        # The key travels only in this request header.
        headers={"api-key": _brevo_key()},
        provider="Brevo",
        timeout=BREVO_TIMEOUT_SECONDS,
    )


def _send_with_resend(*, recipient: str, subject: str, text: str, html: str, sender: str, name: str) -> None:
    """POST the message to Resend over HTTPS."""
    _post_json(
        url=RESEND_ENDPOINT,
        payload={"from": f"{name} <{sender}>", "to": [recipient], "subject": subject, "text": text, "html": html},
        headers={"Authorization": f"Bearer {_resend_key()}"},
        provider="Resend",
        timeout=RESEND_TIMEOUT_SECONDS,
    )


def _send_with_smtp(*, recipient: str, subject: str, text: str, html: str, sender: str, name: str) -> None:
    """Send through the optional SMTP fallback, always over TLS."""
    host, port, username, password = _smtp_settings()
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = f"{name} <{sender}>"
    message["To"] = recipient
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    try:
        context = ssl.create_default_context()
        if uses_implicit_tls(port):
            with smtplib.SMTP_SSL(host, port, timeout=15, context=context) as client:
                client.ehlo()
                client.login(username, password)
                client.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=15) as client:
                client.ehlo()
                client.starttls(context=context)
                client.login(username, password)
                client.send_message(message)
    except (OSError, smtplib.SMTPException) as error:
        logger.warning("Account email was not accepted by SMTP: %s", type(error).__name__)
        raise EmailDeliveryError(DELIVERY_FAILED) from error


def send_account_email(
    *,
    recipient: str,
    subject: str,
    heading: str,
    body: str,
    action_label: str = "",
    action_url: str = "",
    details: tuple[tuple[str, str], ...] = (),
    security_note: str = DEFAULT_SECURITY_NOTE,
) -> None:
    """Deliver one branded account email; log no tokens or credentials.

    ``action_label``/``action_url`` are optional so the same template also
    renders notices that carry no link (welcome, sign-in alert, password
    confirmation). ``details`` is rendered as a small label/value table.
    """
    provider = email_provider()
    if provider == "none":
        raise EmailNotConfigured("No email provider is configured.")
    if provider == "brevo":
        sender, name = _brevo_sender()
    else:
        sender, name = _sender()
    if not sender:
        raise EmailNotConfigured("No sender address is configured.")
    text, html = _render(
        heading=heading,
        body=body,
        details=tuple(details),
        action_label=action_label,
        action_url=action_url,
        security_note=security_note,
    )
    arguments = {"recipient": recipient, "subject": subject, "text": text, "html": html, "sender": sender, "name": name}
    if provider == "brevo":
        _send_with_brevo(**arguments)
    elif provider == "resend":
        _send_with_resend(**arguments)
    else:
        _send_with_smtp(**arguments)


def send_registration_otp(*, recipient: str, code: str, expires_minutes: int) -> None:
    """Deliver a six-digit registration code through the configured provider.

    The code is message content, never a log line: no caller may echo it and no
    transport failure path here includes it in an exception message.
    """
    send_account_email(
        recipient=recipient,
        subject="Your RetailMind AI verification code",
        heading="Confirm your email address",
        body=(
            "Enter the six-digit code below to finish creating your RetailMind AI "
            f"account. The code expires in {expires_minutes} minutes and can be used once.\n\n"
            "If you did not ask to create an account, you can ignore this email. No "
            "account exists until a code is verified."
        ),
        details=(("Verification code", code), ("Expires in", f"{expires_minutes} minutes")),
        security_note=(
            "Never share this code. RetailMind AI will not ask for it by phone, chat or "
            "any other email."
        ),
    )
