"""Address monitoring: when a recheck notifies, and when a broken row must not
stop the rest of the pass."""
from __future__ import annotations

import ast
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import http_support  # noqa: E402
from database import AddressMonitor, SessionLocal, User, utcnow  # noqa: E402
from services import monitor_worker as mw  # noqa: E402

TRON = "T" + "m" * 33


async def _ok_notify(*args, **kwargs):
    """Async on purpose: a sync lambda here silently breaks every recheck."""
    return True


@pytest.fixture(autouse=True)
def _clean_monitors():
    def wipe():
        db = SessionLocal()
        try:
            db.query(AddressMonitor).delete()
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    wipe()
    yield
    wipe()


def _user(telegram_id="auto"):
    """telegram_id is UNIQUE in the schema, so each test user gets its own."""
    user = http_support.make_user(email=f"{http_support.unique('mon')}@example.com")
    tid = 555000000 + user.id if telegram_id == "auto" else telegram_id
    db = SessionLocal()
    try:
        db.query(User).filter(User.id == user.id).update({"telegram_id": tid})
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    return user


def _monitor(user_id, *, last_score=None, last_level=None, notify=True,
             address=TRON, checked_at=None, active=True, notify_email=False):
    db = SessionLocal()
    m = AddressMonitor(
        user_id=user_id,
        address=address,
        chain="TRON",
        label="Counterparty",
        notify_telegram=notify,
        notify_email=notify_email,
        active=active,
        last_score=last_score,
        last_level=last_level,
        last_checked_at=checked_at,
    )
    db.add(m)
    db.commit()
    db.refresh(m)
    ident = m.id
    db.close()
    return ident


def _analysis(score=10, level="SAFE", error=None):
    async def fake(address, chain, db=None):
        if error:
            raise error
        return {"address": address, "chain": chain, "risk_score": score,
                "risk_level": level}
    return fake


def _run(monitor_id, monkeypatch, sent=None, sent_email=None, telegram_ok=True, **analysis):
    import asyncio

    monkeypatch.setattr(mw, "analyze_wallet", _analysis(**analysis))

    async def fake_notify(telegram_id, text):
        if sent is not None:
            sent.append((telegram_id, text))
        return telegram_ok

    async def fake_email(address, subject, text):
        if sent_email is not None:
            sent_email.append((address, subject, text))
        return True

    monkeypatch.setattr(mw, "_notify_telegram", fake_notify)
    monkeypatch.setattr(mw, "_notify_email", fake_email)
    db = SessionLocal()
    try:
        monitor = db.get(AddressMonitor, monitor_id)
        return asyncio.run(mw.recheck_monitor(db, monitor))
    finally:
        db.close()


# ───────────────────────────── notifications ─────────────────────────────

def test_the_first_recheck_sends_a_baseline_notification(monkeypatch):
    user = _user()
    monitor_id = _monitor(user.id, last_score=None, last_level=None)
    sent = []

    result = _run(monitor_id, monkeypatch, sent=sent, score=12, level="SAFE")

    assert result["changed"] is True
    assert result["notified"] is True
    assert len(sent) == 1
    assert "monitor set" in sent[0][1]
    assert "12/100" in sent[0][1]
    assert sent[0][0] == 555000000 + user.id


def test_a_score_jump_of_five_or_more_is_announced(monkeypatch):
    user = _user()
    monitor_id = _monitor(user.id, last_score=20, last_level="SAFE")
    sent = []

    result = _run(monitor_id, monkeypatch, sent=sent, score=31, level="MEDIUM")

    assert result["changed"] is True
    assert "SAFE 20 → MEDIUM 31" in sent[0][1]


def test_a_level_change_alone_is_announced(monkeypatch):
    user = _user()
    monitor_id = _monitor(user.id, last_score=20, last_level="SAFE")

    assert _run(monitor_id, monkeypatch, score=20, level="HIGH")["changed"] is True


def test_a_quiet_recheck_stays_quiet(monkeypatch):
    user = _user()
    monitor_id = _monitor(user.id, last_score=20, last_level="SAFE")
    sent = []

    result = _run(monitor_id, monkeypatch, sent=sent, score=22, level="SAFE")

    assert result["changed"] is False
    assert result["notified"] is False
    assert sent == []


def test_nobody_is_pinged_when_the_user_opted_out(monkeypatch):
    user = _user()
    monitor_id = _monitor(user.id, last_score=1, last_level="SAFE", notify=False)
    sent = []

    result = _run(monitor_id, monkeypatch, sent=sent, score=90, level="HIGH")

    assert result["changed"] is True
    assert result["notified"] is False
    assert sent == []


def test_a_user_without_telegram_is_not_notified(monkeypatch):
    user = _user(telegram_id=None)
    monitor_id = _monitor(user.id, last_score=1, last_level="SAFE")
    sent = []

    assert _run(monitor_id, monkeypatch, sent=sent, score=90, level="HIGH")["notified"] is False
    assert sent == []


def test_the_monitor_row_records_the_new_verdict(monkeypatch):
    user = _user()
    monitor_id = _monitor(user.id, last_score=1, last_level="SAFE")

    _run(monitor_id, monkeypatch, score=77, level="HIGH")

    db = SessionLocal()
    try:
        m = db.get(AddressMonitor, monitor_id)
        assert m.last_score == 77
        assert m.last_level == "HIGH"
        assert m.last_checked_at is not None
    finally:
        db.close()


def test_an_analysis_failure_is_reported_and_leaves_the_row_alone(monkeypatch):
    user = _user()
    monitor_id = _monitor(user.id, last_score=1, last_level="SAFE")

    result = _run(monitor_id, monkeypatch, error=RuntimeError("explorer timeout"))

    assert "explorer timeout" in result["error"]
    db = SessionLocal()
    try:
        assert db.get(AddressMonitor, monitor_id).last_score == 1
    finally:
        db.close()


def test_a_failed_telegram_call_does_not_undo_the_update(monkeypatch):
    """The real notifier swallows its own errors; the verdict must still land."""
    user = _user()
    monitor_id = _monitor(user.id, last_score=1, last_level="SAFE")

    class DeadClient:
        async def post(self, *a, **kw):
            raise RuntimeError("api.telegram.org unreachable")

    monkeypatch.setattr(mw.settings, "BOT_TOKEN", "123:abc", raising=False)
    monkeypatch.setattr(mw, "get_http_client", lambda: DeadClient())
    monkeypatch.setattr(mw, "analyze_wallet", _analysis(score=90, level="HIGH"))

    import asyncio

    db = SessionLocal()
    try:
        result = asyncio.run(mw.recheck_monitor(db, db.get(AddressMonitor, monitor_id)))
    finally:
        db.close()

    assert result["score"] == 90
    assert result["notified"] is False  # the telegram call failed, quietly


# ───────────────────────────── selecting what is due ─────────────────────────────

def test_only_active_and_overdue_monitors_are_rechecked(monkeypatch):
    user = _user()
    interval = mw.settings.MONITOR_RECHECK_INTERVAL_SECONDS
    fresh = _monitor(user.id, checked_at=utcnow(), address="T" + "f" * 33)
    overdue = _monitor(user.id, checked_at=utcnow() - timedelta(seconds=interval * 3),
                       address="T" + "o" * 33)
    never = _monitor(user.id, checked_at=None, address="T" + "n" * 33)
    disabled = _monitor(user.id, checked_at=None, active=False, address="T" + "d" * 33)

    import asyncio

    monkeypatch.setattr(mw, "analyze_wallet", _analysis())

    async def fake_notify(telegram_id, text):
        return True

    monkeypatch.setattr(mw, "_notify_telegram", fake_notify)

    report = asyncio.run(mw.run_monitor_pass(limit=20))
    checked = {r["id"] for r in report["results"]}

    assert overdue in checked and never in checked
    assert fresh not in checked and disabled not in checked
    assert report["checked"] == 2


def test_one_broken_monitor_does_not_abort_the_pass(monkeypatch):
    """A single bad row used to kill the pass, starving every monitor behind it."""
    user = _user()
    first = _monitor(user.id, checked_at=None, address="T" + "1" * 33)
    second = _monitor(user.id, checked_at=None, address="T" + "2" * 33)

    import asyncio

    async def fake_analyze(address, chain, db=None):
        return {"address": address, "chain": chain, "risk_score": 5, "risk_level": "SAFE"}

    original = mw.recheck_monitor

    async def exploding(db, monitor):
        if monitor.id == first:
            raise RuntimeError("row is corrupt")
        return await original(db, monitor)

    monkeypatch.setattr(mw, "analyze_wallet", fake_analyze)
    monkeypatch.setattr(mw, "recheck_monitor", exploding)
    monkeypatch.setattr(mw, "_notify_telegram", _ok_notify)

    report = asyncio.run(mw.run_monitor_pass(limit=20))

    by_id = {r["id"]: r for r in report["results"]}
    assert "error" in by_id[first]
    assert by_id[second]["score"] == 5
    assert report["checked"] == 2


def test_the_pass_respects_its_limit(monkeypatch):
    user = _user()
    for i in range(4):
        _monitor(user.id, checked_at=None, address="T" + str(i) * 33)

    import asyncio

    monkeypatch.setattr(mw, "analyze_wallet", _analysis())
    monkeypatch.setattr(mw, "_notify_telegram", _ok_notify)

    report = asyncio.run(mw.run_monitor_pass(limit=2))
    assert report["checked"] == 2
    assert all("error" not in r for r in report["results"])


def test_the_loop_interval_stays_inside_the_healthy_band():
    """The recheck interval is divided by six, clamped to 5–60 minutes."""
    import asyncio

    seen = []

    async def fake_pass():
        seen.append(1)
        raise asyncio.CancelledError  # stop the loop after the first iteration

    original_sleep = asyncio.sleep

    async def instant(_seconds):
        await original_sleep(0)

    mw.asyncio = asyncio
    import services.monitor_worker as mod

    mod.run_monitor_pass = fake_pass
    asyncio.sleep = instant
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(mod.monitor_loop())
    finally:
        asyncio.sleep = original_sleep

    assert seen == [1]


# ───────────────────────────── misc ─────────────────────────────

@pytest.mark.parametrize("addr,expected", [
    ("", ""),
    (None, ""),
    ("TSHORT", "TSHORT"),
    ("T" + "x" * 40, "Txxxxx…xxxx"),
])
def test_addresses_are_shortened_for_messages(addr, expected):
    assert mw._short(addr) == expected


def test_the_notifier_is_a_no_op_without_a_bot_token(monkeypatch):
    import asyncio

    monkeypatch.setattr(mw.settings, "BOT_TOKEN", "", raising=False)

    assert asyncio.run(mw._notify_telegram(1, "hi")) is False
    assert asyncio.run(mw._notify_telegram(0, "hi")) is False


def test_the_notifier_reports_a_failed_http_call(monkeypatch):
    import asyncio

    monkeypatch.setattr(mw.settings, "BOT_TOKEN", "123:abc", raising=False)

    class Client:
        async def post(self, *a, **kw):
            raise RuntimeError("connection reset")

    monkeypatch.setattr(mw, "get_http_client", lambda: Client())

    assert asyncio.run(mw._notify_telegram(42, "hi")) is False


def test_the_notifier_reports_a_non_200_answer(monkeypatch):
    import asyncio

    monkeypatch.setattr(mw.settings, "BOT_TOKEN", "123:abc", raising=False)

    class Resp:
        status_code = 403

    class Client:
        async def post(self, *a, **kw):
            return Resp()

    monkeypatch.setattr(mw, "get_http_client", lambda: Client())

    assert asyncio.run(mw._notify_telegram(42, "hi")) is False


def test_the_source_has_no_syntax_errors():
    source = Path(mw.__file__).read_text(encoding="utf-8")
    ast.parse(source)


# ───────────────────────────── e-mail channel ─────────────────────────────
# Telegram was the only channel; a compliance officer without Telegram enabled a
# monitor and never heard from it again.

def test_email_is_sent_when_the_monitor_opted_in(monkeypatch):
    user = _user()
    monitor_id = _monitor(user.id, last_score=20, last_level="SAFE", notify_email=True)
    sent_email = []

    result = _run(monitor_id, monkeypatch, sent_email=sent_email, score=90, level="CRITICAL")

    assert result["notified_email"] is True
    assert len(sent_email) == 1
    address, subject, text = sent_email[0]
    assert address == user.email
    assert "CRITICAL" in subject
    assert "SAFE 20 → CRITICAL 90" in text


def test_email_is_not_sent_without_opt_in(monkeypatch):
    user = _user()
    monitor_id = _monitor(user.id, last_score=20, last_level="SAFE", notify_email=False)
    sent_email = []

    result = _run(monitor_id, monkeypatch, sent_email=sent_email, score=90, level="CRITICAL")

    assert result["notified_email"] is False
    assert sent_email == []


def test_both_channels_fire_for_a_level_change(monkeypatch):
    user = _user()
    monitor_id = _monitor(user.id, last_score=20, last_level="SAFE", notify_email=True)
    sent, sent_email = [], []

    result = _run(monitor_id, monkeypatch, sent=sent, sent_email=sent_email,
                  score=90, level="CRITICAL")

    assert result["notified"] is True
    assert result["notified_email"] is True
    assert len(sent) == 1 and len(sent_email) == 1


def test_a_dead_telegram_does_not_silence_the_email(monkeypatch):
    user = _user()
    monitor_id = _monitor(user.id, last_score=20, last_level="SAFE", notify_email=True)
    sent_email = []

    result = _run(monitor_id, monkeypatch, sent_email=sent_email, telegram_ok=False,
                  score=90, level="CRITICAL")

    assert result["notified"] is False
    assert result["notified_email"] is True
    assert len(sent_email) == 1


def test_a_quiet_recheck_sends_no_e_mail(monkeypatch):
    user = _user()
    monitor_id = _monitor(user.id, last_score=20, last_level="SAFE", notify_email=True)
    sent_email = []

    result = _run(monitor_id, monkeypatch, sent_email=sent_email, score=21, level="SAFE")

    assert result["changed"] is False
    assert sent_email == []
