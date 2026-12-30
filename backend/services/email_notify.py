"""E-mail alerts over SMTP (stdlib `smtplib`, no new dependency).

Why: address monitoring had exactly one delivery channel — Telegram. A
compliance officer who does not live in Telegram never learns that a
counterparty went CRITICAL, which is the single alert the product is sold for.

Design decisions worth knowing:

* **Off by default.** No `SMTP_HOST` in the environment means e-mail is not
  configured; `send_alert` returns False without touching the network, and the
  worker carries on with Telegram only. Nothing breaks on an install that never
  configures mail.
* **Blocking I/O in a thread.** `smtplib` is synchronous; it runs through
  `asyncio.to_thread` so a slow relay cannot stall the monitor pass (which
  rechecks dozens of wallets in one loop).
* **Header injection is stripped, not escaped.** The monitor label is
  user-controlled and ends up in the Subject; a `\r\n` there would let a user
  forge headers in our own alert mail.
* **Errors never propagate.** A failed send returns False and logs; a mail
  server outage must not turn into a failed recheck pass.
"""
from __future__ import annotations

import asyncio
import logging
import smtplib
from email.message import EmailMessage
from email.utils import formataddr, formatdate
from typing import Optional

from config import get_settings

logger = logging.getLogger(__name__)

_SUBJECT_MAX = 180


def _clean_header(value: Optional[str]) -> str:
    """One line, no CR/LF, bounded length."""
    text = str(value or "")
    text = text.replace("\r", " ").replace("\n", " ").strip()
    return text[:_SUBJECT_MAX]


def is_configured(settings=None) -> bool:
    s = settings or get_settings()
    return bool(str(getattr(s, "SMTP_HOST", "") or "").strip() and str(getattr(s, "SMTP_FROM", "") or "").strip())


def build_message(to: str, subject: str, body: str, settings=None) -> EmailMessage:
    """Plain-text alert. Kept text-only: HTML mail from a risk product looks
    like the phishing it warns about."""
    s = settings or get_settings()
    msg = EmailMessage()
    msg["To"] = _clean_header(to)
    msg["From"] = formataddr(("AML Guard", _clean_header(getattr(s, "SMTP_FROM", ""))))
    msg["Subject"] = _clean_header(subject)
    msg["Date"] = formatdate(localtime=False)
    msg["Auto-Submitted"] = "auto-generated"  # no auto-responder loops
    msg.set_content(str(body or ""))
    return msg


def _send_sync(msg: EmailMessage, settings) -> bool:
    host = str(getattr(settings, "SMTP_HOST", "") or "").strip()
    if not host:
        return False
    port = int(getattr(settings, "SMTP_PORT", 587) or 587)
    timeout = int(getattr(settings, "SMTP_TIMEOUT", 15) or 15)
    user = str(getattr(settings, "SMTP_USER", "") or "")
    password = str(getattr(settings, "SMTP_PASSWORD", "") or "")

    if port == 465:
        client = smtplib.SMTP_SSL(host, port, timeout=timeout)
    else:
        client = smtplib.SMTP(host, port, timeout=timeout)

    with client as smtp:
        smtp.ehlo()
        if getattr(settings, "SMTP_STARTTLS", True) and port != 465:
            try:
                smtp.starttls()
                smtp.ehlo()
            except smtplib.SMTPException as e:
                # A relay on 25 inside a private network often has no TLS.
                logger.warning("[email] STARTTLS unavailable: %s", e)
        if user:
            smtp.login(user, password)
        smtp.send_message(msg)
    return True


async def send_email(to: str, subject: str, body: str, settings=None) -> bool:
    """Best-effort send. Never raises."""
    s = settings or get_settings()
    if not to or not str(to).strip():
        return False
    if not is_configured(s):
        logger.debug("[email] SMTP not configured — skipping %s", _clean_header(subject))
        return False
    try:
        msg = build_message(to, subject, body, s)
        return await asyncio.to_thread(_send_sync, msg, s)
    except Exception as e:  # SMTP error, DNS, TLS, timeout
        logger.warning("[email] send failed: %s", e)
        return False


async def send_alert(to: str, title: str, lines: list[str], settings=None) -> bool:
    """Alert-shaped wrapper: subject = title, body = title + bullet lines."""
    body = "\n".join([title] + [f"- {line}" for line in lines] + [
        "",
        "Informational only — not legal advice.",
        "You are receiving this because you enabled e-mail alerts for this address.",
    ])
    return await send_email(to, title, body, settings)
