"""Telegram bot: commands, Stars fulfilment and the liveness heartbeat.

`bot.py` had no tests at all. It is the only place where a payment arrives
without our API in front of it — Telegram hands us a `successful_payment` and
whatever the handler does with it is final — so the fulfilment branches are the
point of this file.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# config.py evaluates its env defaults once, when the Settings class is defined
# (i.e. at `import config`), so exporting variables here would be too late for
# anything already imported. The bot reads WEBAPP_URL from the class attribute;
# tests set the module attribute instead of pretending the env works.
import bot as bot_mod  # noqa: E402

APP_URL = "https://app.example.test/webapp"
bot_mod.WEBAPP_URL = APP_URL
import http_support  # noqa: E402
from database import Payment, SessionLocal, User  # noqa: E402


class FakeMessage:
    """Only the attributes the handlers touch."""

    def __init__(self, text: str = "", from_id: int | None = None, payment=None):
        self.text = text
        self.from_user = SimpleNamespace(id=from_id) if from_id is not None else None
        self.successful_payment = payment
        self.sent: list[dict] = []

    async def answer(self, text: str, **kwargs):
        self.sent.append({"text": text, "kwargs": kwargs})
        return SimpleNamespace()

    @property
    def last_text(self) -> str:
        return self.sent[-1]["text"] if self.sent else ""


def _payment(**overrides):
    base = {
        "telegram_payment_charge_id": f"charge-{http_support.unique('c')}",
        "provider_payment_charge_id": "provider-1",
        "total_amount": 50,
        "invoice_payload": json.dumps({"user_id": 1, "product": "single_check", "stars": 50}),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture
def user():
    return http_support.make_user(email=f"{http_support.unique('bot')}@example.com")


# ─────────────────────────────── commands ───────────────────────────────

def test_open_app_keyboard_builds_a_webapp_url_without_double_slashes():
    kb = bot_mod._open_app_kb()
    button = kb.inline_keyboard[0][0]

    assert button.web_app.url == APP_URL
    assert button.text == "Open AML Guard"

    with_path = bot_mod._open_app_kb("/?wallet=1")
    assert with_path.inline_keyboard[0][0].web_app.url == f"{APP_URL}/?wallet=1"


@pytest.mark.asyncio
async def test_start_explains_the_service_and_opens_the_app():
    message = FakeMessage(text="/start")

    await bot_mod.cmd_start(message)

    text = message.last_text
    assert "AML Guard" in text
    assert "/check" in text
    assert "not legal or compliance advice" in text
    assert message.sent[-1]["kwargs"]["reply_markup"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("address", [
    "T" + "a" * 33,
    "0x" + "ab" * 20,
    "bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq",
    "1BoatSLRHtKNngkdXEeobR76b53LETtpyT",
])
async def test_check_accepts_known_address_formats(address):
    message = FakeMessage(text=f"/check {address}")

    await bot_mod.cmd_check(message)

    assert address in message.last_text
    assert "Usage" not in message.last_text


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/check", "/check ", "/check not-an-address", "/check 0x123"])
async def test_check_without_a_valid_address_shows_usage(text):
    message = FakeMessage(text=text)

    await bot_mod.cmd_check(message)

    assert message.last_text.startswith("Usage: /check")
    assert message.sent[-1]["kwargs"]["reply_markup"] is not None


@pytest.mark.asyncio
async def test_monitor_and_help_explain_themselves():
    monitor = FakeMessage(text="/monitor")
    await bot_mod.cmd_monitor(monitor)
    assert "monitoring" in monitor.last_text.lower()
    assert "20 watched wallets" in monitor.last_text

    help_msg = FakeMessage(text="/help")
    await bot_mod.cmd_help(help_msg)
    assert "/check" in help_msg.last_text and "/monitor" in help_msg.last_text


@pytest.mark.asyncio
async def test_pre_checkout_query_is_always_answered_ok():
    class Query:
        def __init__(self):
            self.answered = None

        async def answer(self, ok=False, **kwargs):
            self.answered = ok

    query = Query()
    await bot_mod.process_pre_checkout_query(query)

    assert query.answered is True


# ─────────────────────────── Stars fulfilment ───────────────────────────

@pytest.mark.asyncio
async def test_successful_payment_credits_the_product_from_the_payload(user):
    charge = f"charge-{http_support.unique('ok')}"
    message = FakeMessage(payment=_payment(
        telegram_payment_charge_id=charge,
        invoice_payload=json.dumps({"user_id": user.id, "product": "single_check", "stars": 50}),
    ))

    await bot_mod.process_successful_payment(message)

    assert "Оплата получена" in message.last_text
    assert "+1" in message.last_text
    assert http_support.load_user(user.id).check_credits == 1
    db = SessionLocal()
    try:
        row = db.query(Payment).filter(Payment.tx_hash == charge).one()
        assert row.status == "completed"
        assert row.product == "single_check"
        assert row.currency == "XTR"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_successful_payment_is_not_credited_twice(user):
    charge = f"charge-{http_support.unique('twice')}"
    payload = json.dumps({"user_id": user.id, "product": "single_check", "stars": 50})

    first = FakeMessage(payment=_payment(telegram_payment_charge_id=charge, invoice_payload=payload))
    second = FakeMessage(payment=_payment(telegram_payment_charge_id=charge, invoice_payload=payload))
    await bot_mod.process_successful_payment(first)
    await bot_mod.process_successful_payment(second)

    assert http_support.load_user(user.id).check_credits == 1
    db = SessionLocal()
    try:
        assert db.query(Payment).filter(Payment.tx_hash == charge).count() == 1
    finally:
        db.close()


@pytest.mark.asyncio
async def test_balance_top_up_reports_the_amount(user):
    message = FakeMessage(payment=_payment(
        total_amount=250,  # 250 stars = $5.00 at 50 stars/USD
        invoice_payload=json.dumps({"user_id": user.id, "product": "balance", "stars": 250}),
    ))

    await bot_mod.process_successful_payment(message)

    assert "$5.00" in message.last_text
    # make_user starts at 0.0; the signup bonus is only granted by /auth/register.
    assert float(http_support.load_user(user.id).balance) == pytest.approx(5.0)


@pytest.mark.asyncio
async def test_a_corrupt_payload_falls_back_to_the_telegram_account():
    account = http_support.make_user(email=f"{http_support.unique('tg')}@example.com",
                                     telegram_id=777000111)
    message = FakeMessage(from_id=777000111,
                          payment=_payment(invoice_payload="{not json"))

    await bot_mod.process_successful_payment(message)

    assert "Оплата получена" in message.last_text
    assert http_support.load_user(account.id).check_credits == 1


@pytest.mark.asyncio
async def test_payment_from_an_unknown_account_tells_the_user_to_ask_support():
    message = FakeMessage(from_id=999000999, payment=_payment(invoice_payload="{}"))

    await bot_mod.process_successful_payment(message)

    assert "аккаунт не найден" in message.last_text
    assert "поддержку" in message.last_text


@pytest.mark.asyncio
async def test_a_message_without_a_payment_is_ignored():
    message = FakeMessage(payment=None)

    await bot_mod.process_successful_payment(message)

    assert message.sent == []


@pytest.mark.asyncio
async def test_fulfilment_failure_is_reported_honestly_and_leaks_no_internals(user, monkeypatch):
    """The old text claimed "Платеж зафиксирован" while nothing was written."""
    import services.payments.stars as stars_mod

    def boom(*args, **kwargs):
        raise RuntimeError("database is locked: /var/lib/postgresql/secret.conf")

    monkeypatch.setattr(stars_mod, "fulfill_stars_payment", boom)
    charge = f"charge-{http_support.unique('fail')}"
    message = FakeMessage(payment=_payment(
        telegram_payment_charge_id=charge,
        invoice_payload=json.dumps({"user_id": user.id, "product": "single_check"}),
    ))

    await bot_mod.process_successful_payment(message)

    text = message.last_text
    assert "не записан" in text
    assert "зафиксирован" not in text
    assert charge in text  # the payer can quote it to support
    assert "postgresql" not in text and "secret.conf" not in text
    db = SessionLocal()
    try:
        assert db.query(Payment).filter(Payment.tx_hash == charge).count() == 0
    finally:
        db.close()


@pytest.mark.asyncio
async def test_stars_payment_pays_the_referrer(user):
    referrer = http_support.make_user(email=f"{http_support.unique('ref')}@example.com",
                                      balance=0.0)
    invited = http_support.make_user(email=f"{http_support.unique('kid')}@example.com",
                                     referrer_id=referrer.id)
    message = FakeMessage(payment=_payment(
        total_amount=500,  # $10 -> 10% bonus
        invoice_payload=json.dumps({"user_id": invited.id, "product": "balance", "stars": 500}),
    ))

    await bot_mod.process_successful_payment(message)

    assert float(http_support.load_user(referrer.id).balance) == pytest.approx(1.0)
    db = SessionLocal()
    try:
        bonus = db.query(Payment).filter(Payment.user_id == referrer.id,
                                         Payment.product == "referral").one()
        assert bonus.tx_hash.startswith("ref_stars_")
    finally:
        db.close()


# ─────────────────────────────── heartbeat ───────────────────────────────

def test_beat_writes_the_key_the_healthcheck_reads(monkeypatch):
    written = {}
    monkeypatch.setattr(bot_mod, "cache_set",
                        lambda key, value, ttl_seconds=0: written.update(key=key, ttl=ttl_seconds))

    bot_mod._beat()

    assert written["key"] == "bot:heartbeat"
    assert written["ttl"] == 600  # healthcheck tolerates 300s of silence


def test_beat_survives_a_dead_redis(monkeypatch):
    def explode(*args, **kwargs):
        raise ConnectionError("redis down")

    monkeypatch.setattr(bot_mod, "cache_set", explode)

    bot_mod._beat()  # must not take the bot down with it


@pytest.mark.asyncio
async def test_heartbeat_loop_beats_until_stopped(monkeypatch):
    beats = []
    monkeypatch.setattr(bot_mod, "_beat", lambda: beats.append(1))
    stop = asyncio.Event()

    task = asyncio.create_task(bot_mod.heartbeat_loop(stop, interval=0.01))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, 1)

    assert len(beats) >= 2
    assert task.done()


@pytest.fixture
def live_bot(monkeypatch):
    """A bot object without a token: `main()` only checks that one exists."""
    monkeypatch.setattr(bot_mod, "bot", SimpleNamespace(), raising=False)


@pytest.mark.asyncio
async def test_main_beats_and_cleans_up_when_polling_ends(monkeypatch, live_bot):
    beats = []
    monkeypatch.setattr(bot_mod, "_beat", lambda: beats.append(1))
    seen = {}

    async def stop_polling(_bot):
        await asyncio.sleep(0)
        seen["polling"] = True

    monkeypatch.setattr(bot_mod.dp, "start_polling", stop_polling)

    await asyncio.wait_for(bot_mod.main(), 2)

    assert seen["polling"] is True
    assert beats  # heartbeat ran at least once before polling
    assert all(task.done() for task in asyncio.all_tasks() if task is not asyncio.current_task())


@pytest.mark.asyncio
async def test_main_still_stops_the_heartbeat_when_polling_raises(monkeypatch, live_bot):
    monkeypatch.setattr(bot_mod, "_beat", lambda: None)

    async def exploding_polling(_bot):
        raise RuntimeError("telegram rejected the token")

    monkeypatch.setattr(bot_mod.dp, "start_polling", exploding_polling)

    with pytest.raises(RuntimeError):
        await asyncio.wait_for(bot_mod.main(), 2)

    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    assert pending == []  # the heartbeat task was cancelled, not left running


def test_bot_starts_without_a_token_only_to_fail_polling():
    """Importing must stay side-effect free; `main()` is where a missing token matters."""
    env = {**os.environ, "BOT_TOKEN": ""}
    imported = subprocess.run(
        [sys.executable, "-c", "import bot; print(bot.bot)"],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        capture_output=True,
        text=True,
    )
    assert imported.returncode == 0
    assert imported.stdout.strip() == "None"

    started = subprocess.run(
        [sys.executable, "-c", "import asyncio, bot; asyncio.run(bot.main())"],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        capture_output=True,
        text=True,
    )
    assert started.returncode != 0
    assert "BOT_TOKEN" in started.stderr

    with_token = subprocess.run(
        [sys.executable, "-c", "import bot; print(bot.bot is not None)"],
        cwd=str(Path(__file__).resolve().parents[1]),
        env={**os.environ, "BOT_TOKEN": "123456:TEST-TOKEN"},
        capture_output=True,
        text=True,
    )
    assert with_token.stdout.strip() == "True"


def test_users_table_is_reachable_from_the_handler_module():
    # Guards against a rename that would only show up in production.
    assert User.__tablename__ == "users"
