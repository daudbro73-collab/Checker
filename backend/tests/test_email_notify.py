"""E-mail alerts: off by default, one line per header, never fatal.

Monitoring shipped with one channel (Telegram) and no way to add another. The
SMTP path has three ways to hurt a running worker: it can block the event loop,
it can leak user text into headers, and it can raise inside the recheck pass.
Each has a test here.
"""
from __future__ import annotations

import asyncio
import smtplib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import email_notify as en  # noqa: E402


class FakeSettings:
    SMTP_HOST = "smtp.example.com"
    SMTP_PORT = 587
    SMTP_USER = "robot@example.com"
    SMTP_PASSWORD = "secret"
    SMTP_FROM = "AML Guard <robot@example.com>"
    SMTP_STARTTLS = True
    SMTP_TIMEOUT = 5


class FakeSMTP:
    instances: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.ehlo_calls = 0
        self.starttls_calls = 0
        self.login_calls: list[tuple[str, str]] = []
        self.messages = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ehlo(self):
        self.ehlo_calls += 1

    def starttls(self):
        self.starttls_calls += 1

    def login(self, user, password):
        self.login_calls.append((user, password))

    def send_message(self, msg):
        self.messages.append(msg)


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSMTP.instances = []
    monkeypatch.setattr(en.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(en.smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


@pytest.fixture(autouse=True)
def _no_real_settings(monkeypatch):
    """Never let a developer's .env turn a unit test into a mail shot."""
    monkeypatch.setattr(en, "get_settings", lambda: FakeSettings())
    return FakeSettings


def _last() -> FakeSMTP:
    return FakeSMTP.instances[-1]


# ───────────────────────────── defaults ─────────────────────────────

def test_e_mail_is_off_when_smtp_is_not_configured(monkeypatch, fake_smtp):
    class NoSmtp(FakeSettings):
        SMTP_HOST = ""

    monkeypatch.setattr(en, "get_settings", lambda: NoSmtp())

    assert en.is_configured() is False
    assert asyncio.run(en.send_email("a@b.c", "hi", "body")) is False
    assert fake_smtp.instances == []


def test_a_blank_recipient_is_not_sent_to(fake_smtp):
    assert asyncio.run(en.send_email("", "hi", "body")) is False
    assert asyncio.run(en.send_email("   ", "hi", "body")) is False
    assert fake_smtp.instances == []


def test_configured_means_host_and_sender():
    assert en.is_configured() is True


# ───────────────────────────── headers ─────────────────────────────

def test_a_newline_in_the_subject_cannot_forge_a_header():
    msg = en.build_message("a@b.c", "alert\r\nBcc: victim@example.com", "body")

    # The injection becomes visible text in the subject line — ugly, but it
    # stays a subject: no Bcc header is created and nothing reaches a new line.
    assert "\n" not in msg["Subject"]
    assert "Bcc" not in msg.keys()
    assert "victim@example.com" in msg["Subject"]


def test_the_recipient_header_is_single_line():
    msg = en.build_message("a@b.c\nBcc: x@y.z", "hi", "body")

    assert "\n" not in msg["To"]


def test_an_absurd_subject_is_truncated():
    msg = en.build_message("a@b.c", "A" * 500, "body")

    assert len(msg["Subject"]) <= en._SUBJECT_MAX


def test_the_body_is_plain_text():
    msg = en.build_message("a@b.c", "hi", "line one\nline two")

    assert msg.get_content_type() == "text/plain"
    assert "line one" in msg.get_content()


def test_alerts_are_marked_automatic_so_out_of_office_does_not_loop():
    msg = en.build_message("a@b.c", "hi", "body")

    assert msg["Auto-Submitted"] == "auto-generated"


# ───────────────────────────── transport ─────────────────────────────

def test_a_configured_relay_gets_the_message(fake_smtp):
    assert asyncio.run(en.send_email("a@b.c", "alert", "body")) is True

    sent = _last()
    assert (sent.host, sent.port) == ("smtp.example.com", 587)
    assert sent.starttls_calls == 1
    assert sent.login_calls == [("robot@example.com", "secret")]
    assert len(sent.messages) == 1


def test_port_465_uses_implicit_tls(monkeypatch, fake_smtp):
    class SslSettings(FakeSettings):
        SMTP_PORT = 465

    monkeypatch.setattr(en, "get_settings", lambda: SslSettings())

    asyncio.run(en.send_email("a@b.c", "alert", "body"))

    assert _last().port == 465
    assert _last().starttls_calls == 0  # already encrypted


def test_a_relay_without_starttls_still_sends(monkeypatch, fake_smtp):
    class NoTls(FakeSettings):
        SMTP_STARTTLS = False

    monkeypatch.setattr(en, "get_settings", lambda: NoTls())

    assert asyncio.run(en.send_email("a@b.c", "alert", "body")) is True
    assert _last().starttls_calls == 0


def test_a_refused_starttls_is_not_fatal(monkeypatch, fake_smtp):
    def refuse(self):
        raise smtplib.SMTPException("TLS not offered")

    monkeypatch.setattr(FakeSMTP, "starttls", refuse)

    assert asyncio.run(en.send_email("a@b.c", "alert", "body")) is True


def test_no_login_without_a_username(monkeypatch, fake_smtp):
    class Anonymous(FakeSettings):
        SMTP_USER = ""

    monkeypatch.setattr(en, "get_settings", lambda: Anonymous())

    asyncio.run(en.send_email("a@b.c", "alert", "body"))

    assert _last().login_calls == []
    assert _last().messages


def test_a_dead_relay_returns_false_instead_of_raising(monkeypatch):
    def explode(*a, **kw):
        raise ConnectionRefusedError("no route to host")

    monkeypatch.setattr(en.smtplib, "SMTP", explode)

    assert asyncio.run(en.send_email("a@b.c", "alert", "body")) is False


def test_the_worker_thread_is_used_so_the_loop_is_not_blocked(monkeypatch, fake_smtp):
    calls = {}
    real = asyncio.to_thread

    async def spy(fn, *args, **kwargs):
        calls["used"] = True
        return await real(fn, *args, **kwargs)

    monkeypatch.setattr(en.asyncio, "to_thread", spy)

    asyncio.run(en.send_email("a@b.c", "alert", "body"))

    assert calls.get("used") is True


# ───────────────────────────── alert shape ─────────────────────────────

def test_an_alert_carries_the_title_and_every_line(fake_smtp):
    ok = asyncio.run(en.send_alert(
        "a@b.c", "AML Guard alert: OTC counterparty is now CRITICAL",
        ["OTC counterparty (TRON)", "SAFE 12 → CRITICAL 95"],
    ))

    assert ok is True
    body = _last().messages[0].get_content()
    assert "CRITICAL" in body
    assert "SAFE 12 → CRITICAL 95" in body
    assert "not legal advice" in body


def test_an_alert_says_why_you_are_receiving_it(fake_smtp):
    asyncio.run(en.send_alert("a@b.c", "title", ["line"]))

    assert "enabled e-mail alerts" in _last().messages[0].get_content()


def test_the_transport_refuses_a_host_that_disappeared(monkeypatch):
    class Vanished(FakeSettings):
        SMTP_HOST = ""

    msg = en.build_message("a@b.c", "hi", "body")

    assert en._send_sync(msg, Vanished()) is False
