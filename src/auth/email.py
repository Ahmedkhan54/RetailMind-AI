"""Transactional account email delivery. Credentials never leave the server.

Two transports are supported:

* **Resend HTTPS API** (preferred, and the only one that works on hosts that
  block outbound SMTP such as Render's free web services). Enabled by setting
  ``RESEND_API_KEY``.
* **SMTP with TLS** as an optional fallback for environments where outbound
  SMTP is permitted.

Both share the same rendered message, so links and wording cannot drift. No
transport reports success unless the remote service accepted the message.
"""
from __future__ import annotations

from email.message import EmailMessage
from html import escape
import json
import logging
import os
import smtplib
import ssl
import urllib.error
import urllib.request

logger = logging.getLogger(__name__)

RESEND_ENDPOINT = "https://api.resend.com/emails"
RESEND_TIMEOUT_SECONDS = 10
DELIVERY_FAILED = "Email delivery is temporarily unavailable."


class EmailDeliveryError(Exception):
    """Raised when account email cannot be handed to the configured provider."""


class EmailNotConfigured(EmailDeliveryError):
    """Raised when the deployment has no usable email transport configured."""


# --- configuration ---------------------------------------------------------


def _resend_key() -> str:
    return os.getenv("RESEND_API_KEY", "").strip()


def _sender() -> tuple[str, str]:
    """Return (sender address, display name) from the shared sender settings."""
    sender = os.getenv("SMTP_FROM_EMAIL", "").strip()
    name = os.getenv("SMTP_FROM_NAME", "RetailMind AI").strip() or "RetailMind AI"
    return sender, name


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


def resend_configured() -> bool:
    """True when an API key and a sender address are present. No network access."""
    return bool(_resend_key() and _sender()[0])


def smtp_configured() -> bool:
    """True when the SMTP fallback has all of its settings. No network access."""
    try:
        _smtp_settings()
    except EmailNotConfigured:
        return False
    return bool(_sender()[0])


def email_provider() -> str:
    """Which transport will be used: ``resend``, ``smtp`` or ``none``."""
    if resend_configured():
        return "resend"
    if smtp_configured():
        return "smtp"
    return "none"


def email_delivery_configured() -> bool:
    return email_provider() != "none"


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


def _render(*, heading: str, body: str, action_label: str, action_url: str) -> tuple[str, str]:
    """Return the plain-text and HTML bodies for one account email."""
    text = (
        f"{heading}\n\n{body}\n\n{action_label}: {action_url}\n\n"
        "If you did not request this, you can safely ignore this email."
    )
    safe_heading, safe_body, safe_label, safe_url = map(escape, (heading, body, action_label, action_url))
    html = f"""<!doctype html><html><body style=\"margin:0;background:#f5f9f4;font-family:Arial,sans-serif;color:#24352c\"><main style=\"max-width:600px;margin:24px auto;background:#fff;border:1px solid #d4e2d8;border-radius:14px;overflow:hidden\"><header style=\"padding:24px;background:#1a3a2a;color:#fff;font-size:22px;font-weight:700\">RetailMind <span style=\"color:#81c784\">AI</span></header><section style=\"padding:28px\"><h1 style=\"margin:0 0 16px;color:#1e5233;font-size:22px\">{safe_heading}</h1><p style=\"line-height:1.6\">{safe_body}</p><p style=\"margin:26px 0\"><a href=\"{safe_url}\" style=\"display:inline-block;padding:12px 18px;border-radius:8px;background:#1e5233;color:#fff;text-decoration:none;font-weight:700\">{safe_label}</a></p><p style=\"color:#6b7d72;font-size:13px;line-height:1.5\">If you did not request this, you can safely ignore this email.</p></section></main></body></html>"""
    return text, html


# --- transports ------------------------------------------------------------


def _send_with_resend(*, recipient: str, subject: str, text: str, html: str, sender: str, name: str) -> None:
    """POST the message to Resend over HTTPS. Raises unless it is accepted."""
    payload = json.dumps(
        {"from": f"{name} <{sender}>", "to": [recipient], "subject": subject, "text": text, "html": html},
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        RESEND_ENDPOINT,
        data=payload,
        method="POST",
        headers={
            # The key travels only in this request header: never logged, never
            # returned in an error, never part of a message body.
            "Authorization": f"Bearer {_resend_key()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "RetailMindAI/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=RESEND_TIMEOUT_SECONDS) as response:
            status = int(getattr(response, "status", 0) or 0)
            response.read(2048)
    except urllib.error.HTTPError as error:
        # HTTPError carries the provider's response body, which may echo the
        # recipient; only the status code is recorded.
        logger.warning("Resend rejected account email: HTTP %s", error.code)
        raise EmailDeliveryError(DELIVERY_FAILED) from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        logger.warning("Resend account email transport failed: %s", type(error).__name__)
        raise EmailDeliveryError(DELIVERY_FAILED) from error
    if not 200 <= status < 300:
        logger.warning("Resend returned an unexpected status: %s", status)
        raise EmailDeliveryError(DELIVERY_FAILED)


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


def send_account_email(*, recipient: str, subject: str, heading: str, body: str, action_label: str, action_url: str) -> None:
    """Deliver one branded account email; log no tokens or credentials."""
    sender, name = _sender()
    provider = email_provider()
    if provider == "none" or not sender:
        raise EmailNotConfigured("No email provider is configured.")
    text, html = _render(heading=heading, body=body, action_label=action_label, action_url=action_url)
    if provider == "resend":
        _send_with_resend(recipient=recipient, subject=subject, text=text, html=html, sender=sender, name=name)
    else:
        _send_with_smtp(recipient=recipient, subject=subject, text=text, html=html, sender=sender, name=name)
