"""
Regression tests for the production-readiness audit fixes.

Every test here maps to a bug that was reproduced before the fix, so a future
change that reintroduces it fails CI instead of production.
"""
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from decimal import Decimal  # noqa: E402

from fastapi import HTTPException  # noqa: E402

from rate_limit import resolve_client_ip  # noqa: E402
from time_utils import utcnow


def main_app():
    """Import the app lazily: main.py reads settings at import time."""
    import main

    return main.app


# ── 1. Client IP resolution (free-check / rate-limit spoofing) ──────────────

class _Req:
    def __init__(self, peer, headers=None):
        self.client = type("C", (), {"host": peer})()
        self.headers = headers or {}


def test_xff_ignored_from_untrusted_peer():
    """A client with a random source IP cannot forge its IP via X-Forwarded-For."""
    req = _Req("203.0.113.9", {"X-Forwarded-For": "10.0.0.1"})
    assert resolve_client_ip(req) == "203.0.113.9"


def test_xff_honoured_from_loopback_proxy():
    """Behind a local reverse proxy the left-most XFF hop is the real client."""
    req = _Req("127.0.0.1", {"X-Forwarded-For": "203.0.113.9, 10.0.0.1"})
    assert resolve_client_ip(req) == "203.0.113.9"


def test_cf_header_honoured_from_trusted_peer():
    req = _Req("127.0.0.1", {"CF-Connecting-IP": "198.51.100.7"})
    assert resolve_client_ip(req) == "198.51.100.7"


def test_no_headers_returns_peer():
    assert resolve_client_ip(_Req("198.51.100.5")) == "198.51.100.5"


# ── 2. report_id uniqueness & unpredictability ──────────────────────────────

def test_report_ids_unique_and_random():
    from services.report_v2 import compute_report_metadata

    now = datetime(2026, 1, 1, 12, 0, 0)
    addr = "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045"
    ids = {compute_report_metadata("ETH", addr, 5, now)[0] for _ in range(100)}
    assert len(ids) == 100

    guess = f"AG-20260101-ETH-{hashlib.md5(addr.encode()).hexdigest()[:6].upper()}"
    assert guess not in ids


# ── 3. Docker/интерпретатор: PEP 604 только с __future__ ───────────────────

def test_no_pep604_annotations_without_future_import():
    """Prevents reintroducing `dict | None` annotations on py<3.10 modules."""
    import ast

    root = Path(__file__).resolve().parents[1]
    offenders = []
    for path in root.rglob("*.py"):
        if ".venv" in path.parts or "__pycache__" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(errors="ignore"))
        except SyntaxError:
            continue
        future = any(
            isinstance(n, ast.ImportFrom)
            and n.module == "__future__"
            and any(a.name == "annotations" for a in n.names)
            for n in tree.body
        )
        if future:
            continue
        for node in ast.walk(tree):
            anns = []
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for a in list(node.args.args) + list(node.args.kwonlyargs) + list(node.args.posonlyargs):
                    if a.annotation:
                        anns.append(a.annotation)
                for maybe in (node.args.vararg, node.args.kwarg):
                    if maybe and maybe.annotation:
                        anns.append(maybe.annotation)
                if node.returns:
                    anns.append(node.returns)
            elif isinstance(node, ast.AnnAssign) and node.annotation:
                anns.append(node.annotation)
            for a in anns:
                if any(isinstance(x, ast.BinOp) and isinstance(x.op, ast.BitOr) for x in ast.walk(a)):
                    offenders.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not offenders, f"PEP 604 annotations without __future__: {offenders}"


# ── 4. Solana: datetime/tz imports present (was NameError on verify_tx) ────

def test_solana_service_has_datetime_imports():
    import services.solana_service as mod

    assert hasattr(mod, "datetime")
    assert hasattr(mod, "timezone")


# ── 5. Billing: refund restores the charged resource ────────────────────────

@pytest.mark.parametrize(
    "method,attr",
    [("credit", "check_credits"), ("subscription", "subscription_checks_left")],
)
def test_refund_check_restores_credits(method, attr):
    """Refund gives the resource back.

    These used to run against a hand-written fake session, which is why they
    could not catch the refund race: a fake has no locking to get wrong. They
    now go through a real session, and the refund path re-reads the row under
    FOR UPDATE (see refund_check).
    """
    from database import SessionLocal, User
    from services.billing import refund_check

    user_id, _ = _new_user_with_balance(0.0)
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        setattr(user, attr, 10)
        db.commit()
        before = getattr(db.get(User, user_id), attr)
        refund_check(db, user, method)
        assert getattr(db.get(User, user_id), attr) == before + 1
    finally:
        db.close()


def test_refund_balance_and_free_trial():
    """Refunding a balance charge credits it back exactly; free trial resets."""
    from database import SessionLocal, User
    from services.billing import refund_check

    user_id, _ = _new_user_with_balance(2.0)
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        refund_check(db, user, "balance")
        assert db.get(User, user_id).balance == Decimal("3.0000")

        db.get(User, user_id).free_check_used = True
        db.commit()
        refund_check(db, user, "free_trial")
        assert db.get(User, user_id).free_check_used is False
    finally:
        db.close()


def test_refund_failure_is_logged_not_swallowed(caplog):
    """A refund that fails must leave a trace.

    The user has been charged and will not get the report, so `except
    Exception: db.rollback()` with nothing else made the worst case silent.
    """
    from services.billing import refund_check

    class BrokenSession:
        def query(self, *_a, **_kw):
            raise RuntimeError("database is gone")

        def rollback(self):
            pass

    user = type("U", (), {"id": 7})()
    with caplog.at_level("ERROR"):
        refund_check(BrokenSession(), user, "balance")

    messages = [r.getMessage() for r in caplog.records]
    assert any("refund failed" in m for m in messages), messages


def test_concurrent_refunds_are_not_lost():
    """160 refunds from 8 threads must all land.

    refund_check read the balance and wrote it back with no lock, so updates
    committed in between were overwritten. Measured on PostgreSQL 16 before the
    fix: 160 refunds of 1.00 left 32.000000 — 128 of them destroyed. The row is
    now re-read under FOR UPDATE, giving exactly 160.000000.

    PostgreSQL only: SQLite ignores FOR UPDATE, so it cannot express this race.
    """
    import threading

    from database import SessionLocal, User, engine
    from services.billing import refund_check

    if engine.dialect.name != "postgresql":
        pytest.skip("row locks are what is under test; SQLite has none")

    user_id, _ = _new_user_with_balance(0.0)
    threads_count, per_thread = 8, 20

    def worker():
        for _ in range(per_thread):
            db = SessionLocal()
            try:
                refund_check(db, db.get(User, user_id), "balance")
            finally:
                db.close()

    threads = [threading.Thread(target=worker) for _ in range(threads_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    db = SessionLocal()
    try:
        expected = Decimal("1.0000") * threads_count * per_thread
        assert db.get(User, user_id).balance == expected
    finally:
        db.close()


# ── 6. Рефералы: бонус не начисляется при регистрации ───────────────────────

def test_referral_bonus_not_granted_on_register_source():
    """Register must not call the referral bonus helper (credit farming fix)."""
    src = (Path(__file__).resolve().parents[1] / "routers" / "auth.py").read_text()
    body = src.split("def register", 1)[1].split("@router", 1)[0]
    assert "grant_referral_check_bonus" not in body


# ── 7. API-ключи: квота сбрасывается по истечении периода ──────────────────

def test_api_quota_rollover():
    from dependencies import _roll_over_quota_period
    from database import ApiKey

    rec = ApiKey(
        user_id=1,
        key_hash="x",
        key_prefix="aml_x",
        quota_monthly=500,
        used_this_month=500,
        created_at=utcnow() - timedelta(days=31),
        quota_period_start=utcnow() - timedelta(days=31),
    )
    assert _roll_over_quota_period(rec) is True
    assert rec.used_this_month == 0


def test_api_quota_not_reset_within_period():
    from dependencies import _roll_over_quota_period
    from database import ApiKey

    rec = ApiKey(
        user_id=1,
        key_hash="y",
        key_prefix="aml_y",
        quota_monthly=10,
        used_this_month=3,
        created_at=utcnow() - timedelta(days=2),
        quota_period_start=utcnow() - timedelta(days=2),
    )
    assert _roll_over_quota_period(rec) is False
    assert rec.used_this_month == 3


# ── 8. Telegram dev-bypass закрыт, если ID не в allowlist ──────────────────

def test_dev_telegram_bypass_requires_allowlisted_id(monkeypatch):
    import routers.auth as auth_mod

    monkeypatch.setattr(auth_mod.settings, "ALLOW_DEV_TELEGRAM_AUTH", True)
    monkeypatch.setattr(auth_mod.settings, "ALLOWED_DEV_TELEGRAM_IDS", frozenset({"42"}))

    from fastapi import HTTPException

    # No hash, no allowlisted id → rejected even with the dev flag on
    with pytest.raises(HTTPException) as exc:
        auth_mod._validate_telegram_init_data("user=%7B%22id%22%3A777%7D")
    assert exc.value.status_code == 403

    # Allowlisted id → accepted
    parsed = auth_mod._validate_telegram_init_data("user=%7B%22id%22%3A42%7D")
    assert json.loads(parsed["user"])["id"] == 42


# ── 9. /report: BackgroundTasks действительно инжектится ───────────────────

def test_report_endpoint_declares_background_tasks():
    """The old signature `BackgroundTasks = None` silently leaked temp PDFs."""
    import inspect
    import main

    sig = inspect.signature(main.get_report)
    param = sig.parameters.get("background_tasks")
    assert param is not None
    assert param.default is inspect.Parameter.empty, "BackgroundTasks must be injected"


# ── 10. Security headers ────────────────────────────────────────────────────

def test_security_headers_present():
    import main

    client = TestClient(main.app)
    resp = client.get("/health")
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "SAMEORIGIN"
    assert "Referrer-Policy" in resp.headers


# ── 11. pending_review: админ может разобрать «застрявший» платёж ───────────

def _make_user(db, email, admin=False, balance=0.0):
    from database import User
    from services.auth import get_password_hash

    u = User(
        email=email,
        hashed_password=get_password_hash("password123"),
        balance=balance,
        check_credits=0,
        is_admin=admin,
        is_active=True,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_admin_can_approve_pending_payment_and_credit_user():
    """REVIEW verdict used to leave funds stuck with no exit path."""
    from database import Payment, SessionLocal, init_db
    from services.payment_fulfill import resolve_pending_review

    init_db()
    db = SessionLocal()
    try:
        user = _make_user(db, "pending-approve@test.local", balance=0.0)
        p = Payment(
            user_id=user.id,
            amount=5.0,
            currency="USDT",
            status="pending_review",
            tx_hash="0xpendingapprove",
            product="balance",
            screening_status="review",
        )
        db.add(p)
        db.commit()
        db.refresh(p)

        result = resolve_pending_review(db, payment=p, approve=True, admin_note="manual KYC ok")
        db.refresh(user)

        assert result["status"] == "completed"
        assert user.balance == 5.0
        assert "manual_approve_by_admin" in (p.screening_detail or "")
    finally:
        db.close()


def test_admin_can_reject_pending_payment_without_credit():
    from database import Payment, SessionLocal, init_db
    from services.payment_fulfill import resolve_pending_review

    init_db()
    db = SessionLocal()
    try:
        user = _make_user(db, "pending-reject@test.local", balance=2.0)
        p = Payment(
            user_id=user.id,
            amount=9.0,
            currency="USDT",
            status="pending_review",
            tx_hash="0xpendingreject",
            product="balance",
            screening_status="review",
        )
        db.add(p)
        db.commit()
        db.refresh(p)

        result = resolve_pending_review(db, payment=p, approve=False, admin_note="sanctioned sender")
        db.refresh(user)

        assert result["status"] == "rejected"
        assert user.balance == 2.0  # unchanged
        assert p.screening_status == "manual_rejected"
    finally:
        db.close()


def test_admin_endpoints_require_admin():
    import main
    from database import SessionLocal
    from services.auth import create_access_token

    db = SessionLocal()
    try:
        plain = _make_user(db, "not-admin@test.local")
        token = create_access_token(data={"sub": str(plain.id)})
    finally:
        db.close()

    client = TestClient(main.app)
    resp = client.get("/admin/stats", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403

    resp_anon = client.get("/admin/payments/pending")
    assert resp_anon.status_code == 401


def test_utcnow_is_naive_utc():
    """DB columns are naive-UTC; the helper must stay comparable with them."""
    from datetime import datetime, timezone

    from time_utils import utcnow

    now = utcnow()
    assert now.tzinfo is None, "utcnow() must be naive so it compares with DB values"
    drift = abs((datetime.now(timezone.utc).replace(tzinfo=None) - now).total_seconds())
    assert drift < 5


def test_iso_utc_carries_explicit_offset():
    """API output must be unambiguous: a bare 'T12:00:00' is read as local time."""
    from datetime import datetime

    from time_utils import iso_utc

    assert iso_utc(None) is None
    out = iso_utc(datetime(2026, 1, 1, 12, 0, 0))
    assert out == "2026-01-01T12:00:00+00:00"
    assert datetime.fromisoformat(out).utcoffset() is not None


def test_to_naive_utc_normalises_aware_values():
    from datetime import datetime, timedelta, timezone

    from time_utils import to_naive_utc

    aware = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    assert to_naive_utc(aware) == datetime(2026, 1, 1, 10, 0, 0)
    naive = datetime(2026, 1, 1, 12, 0, 0)
    assert to_naive_utc(naive) is naive


def test_request_id_is_echoed_and_safe():
    """Every response carries a request id; untrusted values are not echoed."""
    from fastapi.testclient import TestClient

    import main

    client = TestClient(main.app)
    ok = client.get("/health")
    assert ok.headers.get("X-Request-ID"), "response must carry a request id"

    echoed = client.get("/health", headers={"X-Request-ID": "trace_42-abc"})
    assert echoed.headers["X-Request-ID"] == "trace_42-abc"

    # A client must not be able to inject arbitrary text (e.g. newlines) into logs.
    hostile = client.get("/health", headers={"X-Request-ID": "bad id\nwith junk"})
    assert hostile.headers["X-Request-ID"] != "bad id\nwith junk"
    assert "\n" not in hostile.headers["X-Request-ID"]

    # Error responses are traced too, which is the whole point.
    missing = client.get("/definitely-not-a-route")
    assert missing.status_code == 404
    assert missing.headers.get("X-Request-ID")


def test_health_reports_503_when_database_is_down():
    """`curl -f /health` is the container healthcheck; it only fails on non-2xx.

    Returning 200 with status='degraded' marked a dead-database API as healthy,
    and `depends_on: service_healthy` then booted the bot/worker anyway.
    """
    from fastapi.testclient import TestClient

    import database
    import main

    client = TestClient(main.app, raise_server_exceptions=False)
    assert client.get("/health").status_code == 200

    original = database.SessionLocal

    class _Dead:
        def __init__(self, *a, **kw):
            raise RuntimeError("database is down")

    database.SessionLocal = _Dead
    try:
        resp = client.get("/health")
    finally:
        database.SessionLocal = original

    assert resp.status_code == 503
    checks = resp.json()["detail"]["checks"]
    assert checks["database"] == "error"
    # /health is public, so the body must not echo the driver's exception text
    # (socket path, database name, host). It used to: "error: (psycopg2...
    body = resp.text
    assert "database is down" not in body, body
    assert "psycopg2" not in body and "postgresql" not in body, body


def test_graph_failure_does_not_echo_the_upstream_url():
    """An upstream error must not hand the caller our RPC key.

    `detail=str(e)` forwarded provider exceptions verbatim. Those carry the
    request URL, and the TRON/TON RPC endpoints take the API key as a query
    parameter, so the response body leaked a credential.
    """
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    secret = "TRONGRID-SECRET-KEY-9f2a"
    boom = RuntimeError(
        f"401 from https://api.trongrid.io/v1/accounts?api_key={secret}"
    )

    user_id, _ = _new_user_with_balance(5.0)
    with patch("services.graph_expander.GraphExpanderService.expand_graph",
               side_effect=boom):
        resp = TestClient(main_app()).get(
            "/graph/expand?address=TAaWbC862cHV9vXzbxoCJZNUuQLJLKh9dy&chain=TRON",
            headers=_auth(user_id),
        )

    assert resp.status_code == 500
    assert secret not in resp.text, resp.text
    assert "api.trongrid.io" not in resp.text, resp.text
    # Still actionable: the caller gets a reference id that appears in the log.
    assert "Reference:" in resp.json()["detail"], resp.json()


def test_csp_enforced_in_production_only():
    """CSP stops injected scripts; enforcing it in dev would break local work."""
    from fastapi.testclient import TestClient

    import main

    headers = TestClient(main.app).get("/health").headers
    has_policy = "Content-Security-Policy" in headers
    has_report_only = "Content-Security-Policy-Report-Only" in headers
    assert has_policy or has_report_only, "every response must carry a CSP"

    policy = headers.get("Content-Security-Policy") or headers.get(
        "Content-Security-Policy-Report-Only"
    )
    # The directives that stop the worst outcomes must always be present.
    assert "object-src 'none'" in policy
    assert "base-uri 'self'" in policy
    assert "frame-ancestors" in policy

    if main.settings.is_production:
        assert has_policy, "CSP must be enforced in production"
    else:
        assert has_report_only, "CI/dev runs must not enforce CSP"


def test_csp_allows_every_third_party_host_the_templates_use():
    """A missing host would silently break Tailwind, fonts, icons or Telegram."""
    from pathlib import Path

    import main

    templates = Path(__file__).resolve().parents[1] / "templates"
    html = "".join(t.read_text(encoding="utf-8") for t in templates.glob("*.html"))
    hosts = set(re.findall(r"https://([a-z0-9.-]+)", html))
    hosts = {h for h in hosts if "telegram.org" not in h and h != "t.me"}

    _, policy = main._csp_header_and_policy()
    missing = sorted(h for h in hosts if h not in policy)
    assert not missing, f"templates load from hosts missing in the CSP: {missing}"


def _make_admin_and_user():
    """Fresh admin+user per test (email/username are UNIQUE across the session DB)."""
    import uuid

    from database import SessionLocal, User

    tag = uuid.uuid4().hex[:10]
    db = SessionLocal()
    admin = User(
        username=f"audit_admin_{tag}", email=f"audit_admin_{tag}@example.io",
        hashed_password="x", is_admin=True,
    )
    user = User(
        username=f"audit_user_{tag}", email=f"audit_user_{tag}@example.io",
        hashed_password="x", balance=0.0,
    )
    db.add_all([admin, user])
    db.commit()
    ids = (admin.id, user.id)
    db.close()
    return ids


def _auth(uid: int):
    from services.auth import create_access_token

    return {"Authorization": f"Bearer {create_access_token({'sub': str(uid)})}"}


def test_payment_review_persists_who_decided_and_why():
    """A manual credit is irreversible: the reviewer must survive in the DB.

    Before this, `reviewed_by` was echoed to the client and lost, so an audit
    months later could not answer "who approved this payment".
    """
    from fastapi.testclient import TestClient

    import main
    from database import Payment, SessionLocal

    admin_id, user_id = _make_admin_and_user()
    db = SessionLocal()
    payment = Payment(
        user_id=user_id, amount=100.0, product="pack_10",
        status="pending_review", currency="USDT",
    )
    db.add(payment)
    db.commit()
    payment_id = payment.id
    db.close()

    client = TestClient(main.app)
    resp = client.post(
        f"/admin/payments/{payment_id}/review",
        json={"approve": True, "note": "AML reviewed manually, tx confirmed"},
        headers=_auth(admin_id),
    )
    assert resp.status_code == 200
    assert resp.json()["credits_added"] == 10

    db = SessionLocal()
    payment = db.get(Payment, payment_id)
    assert payment.reviewed_by == admin_id
    assert payment.reviewed_at is not None
    assert payment.review_note == "AML reviewed manually, tx confirmed"
    db.close()

    # ...and it must be readable back, not just stored.
    listed = client.get("/admin/payments/pending?status=completed", headers=_auth(admin_id))
    item = next(p for p in listed.json()["payments"] if p["id"] == payment_id)
    assert item["reviewed_by"] == admin_id
    assert item["reviewed_at"] is not None and item["reviewed_at"].endswith("+00:00")
    assert item["review_note"] == "AML reviewed manually, tx confirmed"


def test_payment_review_defaults_note_when_admin_gives_none():
    from fastapi.testclient import TestClient

    import main
    from database import Payment, SessionLocal

    admin_id, user_id = _make_admin_and_user()
    db = SessionLocal()
    payment = Payment(user_id=user_id, amount=5.0, product="balance", status="pending_review")
    db.add(payment)
    db.commit()
    payment_id = payment.id
    db.close()

    resp = TestClient(main.app).post(
        f"/admin/payments/{payment_id}/review", json={"approve": False}, headers=_auth(admin_id)
    )
    assert resp.status_code == 200

    db = SessionLocal()
    payment = db.get(Payment, payment_id)
    assert payment.status == "rejected"
    assert payment.reviewed_by == admin_id
    assert payment.review_note == "rejected"
    db.close()


def test_dispute_resolution_records_reviewer_and_note():
    """Disputes used to change only `status` — no reviewer, no reason, no time."""
    from fastapi.testclient import TestClient

    import main
    from database import Dispute, SessionLocal

    admin_id, user_id = _make_admin_and_user()
    db = SessionLocal()
    dispute = Dispute(user_id=user_id, address="TXYZ", chain="tron", message="wrong score", status="open")
    db.add(dispute)
    db.commit()
    dispute_id = dispute.id
    db.close()

    client = TestClient(main.app)
    resp = client.patch(
        f"/admin/disputes/{dispute_id}",
        json={"status": "resolved", "note": "score corrected, user notified"},
        headers=_auth(admin_id),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "resolved"
    assert body["resolved_by"] == admin_id
    assert body["resolution_note"] == "score corrected, user notified"
    assert body["resolved_at"] is not None

    db = SessionLocal()
    dispute = db.get(Dispute, dispute_id)
    assert dispute.resolved_by == admin_id
    assert dispute.resolved_at is not None
    assert dispute.resolution_note == "score corrected, user notified"
    db.close()


def test_concurrent_package_credits_do_not_lose_updates():
    """Two overlapping credits must both land.

    apply_package used to do read-modify-write in Python: both requests loaded
    check_credits=0, both wrote 10, and one purchase was silently lost. Credits
    are paid for, so this is a money bug, not a UI glitch.
    """
    import uuid

    from database import SessionLocal, User
    from services.billing import apply_package

    tag = uuid.uuid4().hex[:10]
    db = SessionLocal()
    user = User(username=f"race_{tag}", email=f"race_{tag}@example.io", hashed_password="x", check_credits=0)
    db.add(user)
    db.commit()
    uid = user.id
    db.close()

    # Two sessions that have both read the row before either commits.
    s1, s2 = SessionLocal(), SessionLocal()
    try:
        u1 = s1.query(User).filter(User.id == uid).first()
        u2 = s2.query(User).filter(User.id == uid).first()
        apply_package(s1, u1, "pack_10")
        apply_package(s2, u2, "pack_10")
    finally:
        s1.close()
        s2.close()

    check = SessionLocal()
    try:
        assert check.get(User, uid).check_credits == 20, "one of the two credits was lost"
    finally:
        check.close()


def test_balance_credit_is_atomic_too():
    """The manual-review credit path had the same read-modify-write pattern."""
    import uuid

    from database import SessionLocal, User
    from services.payment_fulfill import _increment_user

    tag = uuid.uuid4().hex[:10]
    db = SessionLocal()
    user = User(username=f"bal_{tag}", email=f"bal_{tag}@example.io", hashed_password="x", balance=0.0)
    db.add(user)
    db.commit()
    uid = user.id
    db.close()

    s1, s2 = SessionLocal(), SessionLocal()
    try:
        # Both sessions hold a stale copy of the row.
        s1.query(User).filter(User.id == uid).first()
        s2.query(User).filter(User.id == uid).first()
        _increment_user(s1, uid, "balance", 10.0)
        s1.commit()
        _increment_user(s2, uid, "balance", 5.0)
        s2.commit()
    finally:
        s1.close()
        s2.close()

    check = SessionLocal()
    try:
        assert check.get(User, uid).balance == 15.0
    finally:
        check.close()


def test_wsgi_entrypoint_is_callable_by_a_wsgi_server():
    """PythonAnywhere calls application(environ, start_response).

    wsgi.py used to wrap the ASGI app in Starlette's WSGIMiddleware, which takes
    a *WSGI* app and returns another ASGI callable — every request died with
    'WSGIMiddleware.__call__() missing 1 required positional argument: send'.
    """
    import io

    import wsgi

    result = {}

    def start_response(status, headers, exc_info=None):
        result["status"] = status
        result["headers"] = headers

    environ = {
        "REQUEST_METHOD": "GET", "PATH_INFO": "/health", "QUERY_STRING": "",
        "SERVER_NAME": "testserver", "SERVER_PORT": "80", "SERVER_PROTOCOL": "HTTP/1.1",
        "wsgi.version": (1, 0), "wsgi.url_scheme": "http", "wsgi.input": io.BytesIO(b""),
        "wsgi.errors": io.StringIO(), "wsgi.multithread": False,
        "wsgi.multiprocess": False, "wsgi.run_once": False,
    }
    body = b"".join(wsgi.application(environ, start_response))

    assert result["status"].startswith("200"), result["status"]
    assert b'"status"' in body
    header_names = {h[0].lower() for h in result["headers"]}
    assert "x-request-id" in header_names, "middleware chain must survive the WSGI hop"


def test_sql_credits_do_not_leave_float_noise_in_balance():
    """SQL increments must round, not accumulate binary-float noise.

    Three consecutive atomic credits of 0.1/0.2/0.07 left 0.37000000000000005 in
    the row, which then reached users through /auth/me and admin reports.

    Money columns are NUMERIC(18, 6) now, so the value comes back as Decimal
    and can be compared exactly rather than with a tolerance.
    """
    from decimal import Decimal
    import uuid

    from database import SessionLocal, User
    from services.payment_fulfill import _increment_user

    tag = uuid.uuid4().hex[:10]
    db = SessionLocal()
    user = User(username=f"noise_{tag}", email=f"noise_{tag}@example.io",
                hashed_password="x", balance=0.0)
    db.add(user)
    db.commit()
    uid = user.id
    try:
        for amount in (0.1, 0.2, 0.07):
            _increment_user(db, uid, "balance", amount)
            db.commit()
        db.expire_all()
        balance = db.get(User, uid).balance
        assert isinstance(balance, Decimal), f"money must not be float, got {type(balance)}"
        assert balance == Decimal("0.370000"), balance
    finally:
        db.close()


def test_profile_and_revenue_are_rounded_for_display():
    import uuid

    from fastapi.testclient import TestClient

    import main
    from database import Payment, SessionLocal, User

    tag = uuid.uuid4().hex[:10]
    db = SessionLocal()
    admin = User(username=f"round_{tag}", email=f"round_{tag}@example.io",
                 hashed_password="x", is_admin=True, balance=0.30000000000000004)
    db.add(admin)
    db.commit()
    admin_id = admin.id
    # revenue_usd is a global SUM, so give this payment an unmistakable amount
    # instead of relying on a clean database: earlier tests leave payments behind.
    db.add(Payment(user_id=admin_id, amount=0.1, status="completed", tx_hash=f"r{tag}a"))
    db.add(Payment(user_id=admin_id, amount=0.2, status="completed", tx_hash=f"r{tag}b"))
    db.commit()
    db.close()

    client = TestClient(main.app)
    auth = _auth(admin_id)
    me = client.get("/auth/me", headers=auth).json()
    assert me["balance"] == 0.3, me["balance"]
    stats = client.get("/admin/stats", headers=auth).json()
    # Rounding contract: revenue is a clean 2-decimal number, never 0.30000000000000004.
    assert isinstance(stats["revenue_usd"], float)
    assert stats["revenue_usd"] == round(stats["revenue_usd"], 2), stats["revenue_usd"]


# ── Deposit claim codes (critical: anyone could claim a stranger's tx) ──────

def test_claim_code_is_unique_and_well_formed():
    from services.deposit_claim import CLAIM_CODE_ALPHABET, CLAIM_CODE_PREFIX, generate_claim_code

    from services.deposit_claim import extract_claim_code

    seen = set()
    for _ in range(200):
        code = generate_claim_code()
        assert code.startswith(CLAIM_CODE_PREFIX)
        assert len(code) == len(CLAIM_CODE_PREFIX) + 6
        assert all(ch in CLAIM_CODE_ALPHABET for ch in code[len(CLAIM_CODE_PREFIX):])
        # A generated code must be recoverable from the memo wrappers wallets use.
        for wrapper in (f"{code}", f"Deposit {code}", f"deposit {code.lower()}.", f"ref {code}!"):
            assert extract_claim_code(wrapper) == code, wrapper
        seen.add(code)
    assert len(seen) > 190, "codes must not repeat"


def test_claim_code_extraction_accepts_wallet_formats():
    from services.deposit_claim import extract_claim_code

    # Prefix AML + exactly 6 body characters.
    assert extract_claim_code("AML7K2QX9") == "AML7K2QX9"
    assert extract_claim_code("Deposit AML7K2QX9 please") == "AML7K2QX9"
    assert extract_claim_code("aml7k2qx9") == "AML7K2QX9"
    assert extract_claim_code("payment ref AML7K2QX9.") == "AML7K2QX9"
    assert extract_claim_code("AML7K2QX9") == "AML7K2QX9"
    # Must not match partial or unrelated text.
    assert extract_claim_code("AML7K2QX") is None, "truncated code must not match"
    # A longer alphanumeric run is NOT a code: grabbing a prefix would let a
    # wrong memo validate. Failing closed is the correct behaviour for money.
    assert extract_claim_code("AML7K2QX9Z") is None
    assert extract_claim_code("hello world") is None
    assert extract_claim_code(None) is None
    assert extract_claim_code("") is None


def test_claim_code_verification_requires_exact_match():
    import uuid

    from database import SessionLocal, User
    from services.deposit_claim import ensure_deposit_ref, verify_claim_code

    tag = uuid.uuid4().hex[:10]
    db = SessionLocal()
    user = User(username=f"claim_{tag}", email=f"claim_{tag}@example.io", hashed_password="x")
    db.add(user)
    db.commit()
    try:
        code = ensure_deposit_ref(db, user)
        assert verify_claim_code(db, user, f"Deposit {code}")
        assert not verify_claim_code(db, user, None)
        assert not verify_claim_code(db, user, "AMLZZZZZZ")
        # Same user always gets the same code.
        assert ensure_deposit_ref(db, user) == code
    finally:
        db.close()


def test_stranger_tx_hash_cannot_be_credited():
    """The reproduced attack: a public tx hash must not credit an unrelated user.

    Before the claim-code gate, verification only proved "this transfer hit one
    of our addresses". An attacker account was credited $50 from a wallet it did
    not control because tx hashes are public.
    """
    import uuid
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    import main
    from database import Payment, SessionLocal, User
    from services.deposit_claim import ensure_deposit_ref

    tag = uuid.uuid4().hex[:10]
    db = SessionLocal()
    attacker = User(username=f"att_{tag}", email=f"att_{tag}@example.io", hashed_password="x", balance=0.0)
    db.add(attacker)
    db.commit()
    ensure_deposit_ref(db, attacker)
    attacker_id = attacker.id
    db.close()

    # Verification succeeds (tx really did hit a pool address) but the memo
    # carries nothing of the attacker's.
    fake = {"verified": True, "amount": 50.0, "sender": "TVICTIMWALLET", "currency": "USDT", "memo": None}
    with patch("routers.payments.ChainService.verify_tx", return_value=fake), \
         patch("routers.payments._active_address_map", return_value={"TDEP1": None}):
        resp = TestClient(main.app).post(
            "/payments/confirm",
            json={"method": "crypto_usdt", "chain": "TRON", "tx_hash": f"victim_{tag}", "product": "balance"},
            headers=_auth(attacker_id),
        )

    assert resp.status_code == 400
    assert "claim code" in resp.json()["detail"].lower()

    db = SessionLocal()
    try:
        assert db.get(User, attacker_id).balance == 0.0, "attacker was credited"
        assert db.query(Payment).filter(Payment.tx_hash == f"victim_{tag}").first() is None
    finally:
        db.close()


def test_matching_memo_still_credits_normally():
    import uuid
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    import main
    from database import SessionLocal, User
    from services.deposit_claim import ensure_deposit_ref

    tag = uuid.uuid4().hex[:10]
    db = SessionLocal()
    payer = User(username=f"pay_{tag}", email=f"pay_{tag}@example.io", hashed_password="x", balance=0.0)
    db.add(payer)
    db.commit()
    code = ensure_deposit_ref(db, payer)
    payer_id = payer.id
    db.close()

    fake = {"verified": True, "amount": 25.0, "sender": "TME", "currency": "USDT", "memo": f"Deposit {code}"}
    with patch("routers.payments.ChainService.verify_tx", return_value=fake), \
         patch("routers.payments._active_address_map", return_value={"TDEP1": None}), \
         patch("services.payment_fulfill.screen_address", return_value={"status": "pass", "reasons": []}):
        resp = TestClient(main.app).post(
            "/payments/confirm",
            json={"method": "crypto_usdt", "chain": "TRON", "tx_hash": f"mine_{tag}", "product": "balance"},
            headers=_auth(payer_id),
        )

    assert resp.status_code == 200, resp.text

    db = SessionLocal()
    try:
        assert db.get(User, payer_id).balance == 25.0
    finally:
        db.close()


def test_create_payment_returns_instructions_and_claim_code():
    """The top-up modal reads both; dropping `instructions` broke the whole UI."""
    import uuid

    from fastapi.testclient import TestClient

    import main
    from database import SessionLocal, User

    tag = uuid.uuid4().hex[:10]
    db = SessionLocal()
    user = User(username=f"ui_{tag}", email=f"ui_{tag}@example.io", hashed_password="x", balance=0.0)
    db.add(user)
    db.commit()
    uid = user.id
    db.close()

    # A deposit address must exist for /payments/create to hand out instructions.
    from unittest.mock import patch

    with patch("routers.payments._resolve_deposit",
               return_value=type("Dep", (), {"address": "TDEPOSITTEST", "slot": 1, "id": 1,
                                             "reserved_until": None})()):
        resp = TestClient(main.app).post(
            "/payments/create",
            json={"method": "crypto_usdt", "product": "balance", "chain": "TRON", "amount_usd": 10},
            headers=_auth(uid),
        )
    body = resp.json()
    assert "instructions" in body, f"top-up instructions missing from response: {sorted(body)}"
    assert body["instructions"].get("address") == "TDEPOSITTEST"
    assert body.get("claim_code")
    assert body["claim_code"].startswith("AML")


def test_verify_tx_multi_checks_addresses_concurrently():
    """A confirm must not serialise one explorer round-trip per pool address."""
    import asyncio
    import time
    from unittest.mock import patch

    from services.chain import ChainService

    async def slow_verify(chain, tx_hash, dest):
        await asyncio.sleep(0.1)
        if dest == "TDEP3":
            return {"verified": True, "amount": 10.0}
        return {"verified": False, "error": "no match"}

    async def run():
        with patch.object(ChainService, "verify_tx", slow_verify):
            started = time.perf_counter()
            result = await ChainService.verify_tx_multi("TRON", "tx", ["TDEP1", "TDEP2", "TDEP3", "TDEP4", "TDEP5"])
            return result, time.perf_counter() - started

    result, elapsed = asyncio.run(run())
    assert result["verified"] is True
    assert result["destination"] == "TDEP3", "caller needs the matching address"
    # Sequential would be 0.5s; concurrent is ~0.1s. Allow generous slack.
    assert elapsed < 0.35, f"look-ups were serialised ({elapsed:.2f}s)"


def test_verify_tx_multi_survives_explorer_errors():
    import asyncio
    from unittest.mock import patch

    from services.chain import ChainService

    async def flaky(chain, tx_hash, dest):
        if dest == "BAD":
            raise RuntimeError("explorer 502")
        return {"verified": False, "error": "no match"}

    async def run():
        with patch.object(ChainService, "verify_tx", flaky):
            return await ChainService.verify_tx_multi("TRON", "tx", ["BAD", "TDEP1"])

    result = asyncio.run(run())
    assert result["verified"] is False
    assert "No matching transfer" in result["error"]


def test_shared_http_client_reuses_connections():
    """Outbound calls must reuse sockets, not handshake on every request.

    Every service used to create its own httpx.AsyncClient(), and a client owns a
    connection pool — so each call paid a fresh TCP+TLS handshake to a host we
    had just talked to.

    The test server must speak HTTP/1.1 and send Content-Length: a naive handler
    closes the socket after each response, which looks like "no reuse" even when
    the client is pooling correctly.
    """
    import http.server
    import socketserver
    import threading

    connections = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class CountingServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

        def verify_request(self, request, client_address):
            connections.append(client_address)
            return True

    server = CountingServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        async def run():
            from services.http_client import close_http_client, get_http_client

            client = get_http_client()
            for _ in range(5):
                resp = await client.get(f"http://127.0.0.1:{port}/x")
                assert resp.status_code == 200
            await close_http_client()

        asyncio_run(run())
    finally:
        server.shutdown()

    assert len(connections) == 1, f"expected one pooled connection, got {len(connections)}"


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


def test_csp_blocks_inline_script_everywhere():
    """No page may depend on 'unsafe-inline' any more.

    All three server-rendered pages now load their JavaScript from /static and
    route every interaction through delegated listeners, so script-src carries
    no 'unsafe-inline'. The test guards both halves: the header must not water
    the policy down, and the templates must not reintroduce inline code that
    would silently break under it.
    """
    import re
    from pathlib import Path

    from fastapi.testclient import TestClient

    import main

    client = TestClient(main.app)
    for path in ("/", "/webapp", "/health"):
        policy = client.get(path).headers.get(
            "Content-Security-Policy-Report-Only", ""
        ) or client.get(path).headers.get("Content-Security-Policy", "")
        assert policy, f"{path} must carry a CSP"
        script_directive = next(
            d for d in policy.split(";") if d.strip().startswith("script-src")
        )
        assert "'unsafe-inline'" not in script_directive, f"{path}: {script_directive}"
        assert "object-src 'none'" in policy

    templates = Path(__file__).resolve().parents[1] / "templates"
    for name in ("index.html", "webapp.html", "verify.html"):
        html = (templates / name).read_text(encoding="utf-8")
        assert not re.search(r"<script(?![^>]*\bsrc=)", html), f"inline script in {name}"
        assert not re.search(
            r"\son(?:click|change|input|keypress|paste|submit)=", html
        ), f"inline handler in {name}"

    # Handlers generated by script (innerHTML) and property assignment are just
    # as blocked as markup attributes, so check the static bundles too.
    static = Path(__file__).resolve().parents[1] / "static"
    for name in ("index.js", "webapp.js", "verify.js"):
        src = (static / name).read_text(encoding="utf-8")
        assert not re.search(
            r"""\bon(?:click|change|input|keypress|paste|submit)\s*=\s*["']""", src
        ), f"generated inline handler in {name}"
        assert not re.search(
            r"\.\s*on(?:click|change|input|submit)\s*=", src
        ), f"property-assigned handler in {name}"


def test_daily_quota_is_atomic_on_redis():
    """The quota counter must not overshoot under concurrent workers.

    The original implementation did GET -> compare in Python -> INCR. Twelve
    processes making 200 increments each against a limit of 1000 pushed the
    counter to 1008: every worker that read the counter just below the limit
    was allowed through. The check-and-increment now runs as one Lua script on
    the Redis server.

    Skipped when no Redis is reachable, because the in-memory fallback is
    per-process by construction and would prove nothing here.
    """
    import threading
    import time as _time
    import uuid

    import pytest

    from services import redis_client as rc

    client = rc.get_redis()
    if not client:
        pytest.skip("no Redis available (memory fallback is per-process)")

    bucket = "test_atomic_" + uuid.uuid4().hex[:8]
    key = f"rl:{bucket}:{_time.strftime('%Y%m%d')}"
    client.delete(key)

    limit = 200
    allowed = []
    lock = threading.Lock()

    def worker():
        local = 0
        for _ in range(60):
            ok, _remaining = rc.count_and_incr_daily(bucket, limit)
            if ok:
                local += 1
        with lock:
            allowed.append(local)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    total = sum(allowed)
    stored = int(client.get(key) or 0)
    client.delete(key)
    assert stored == limit, f"counter overshot: {stored}, limit is {limit}"
    assert total == limit, f"{total} requests allowed, limit is {limit}"


# ── Money arithmetic after NUMERIC(18, 6) ────────────────────────────────────
#
# Balances became Decimal when the money columns were migrated from Float.
# Prices stayed float, because they come from environment variables. Mixing
# the two raises TypeError, and `(balance or 0) + amount` hid it: a zero
# Decimal is falsy, so it fell back to the int 0 and only the *second* top-up
# of a customer crashed. These tests therefore never start from 0.00 — that
# is precisely the case the old tests covered, and it is the one that passed.


def _new_user_with_balance(balance):
    """Create a real user row and return (id, claim_code)."""
    import uuid

    from database import SessionLocal, User
    from services.deposit_claim import ensure_deposit_ref

    tag = uuid.uuid4().hex[:10]
    db = SessionLocal()
    try:
        user = User(
            username=f"money_{tag}",
            email=f"money_{tag}@example.io",
            hashed_password="x",
            balance=balance,
            free_check_used=True,
        )
        db.add(user)
        db.commit()
        return user.id, ensure_deposit_ref(db, user)
    finally:
        db.close()


def test_money_helpers_accept_every_type_money_is_mixed_with():
    """Decimal, float, int, str and None must interoperate without TypeError."""
    from decimal import Decimal

    from money import add, money, subtract, to_decimal

    assert add(Decimal("10.000000"), 5.0) == Decimal("15.0000")
    assert add(0, 2.5) == Decimal("2.5000")
    assert add(None, 1.25) == Decimal("1.2500")
    assert subtract(Decimal("3.000000"), 1.0) == Decimal("2.0000")
    assert money("0.1") == Decimal("0.1000")

    # str() conversion, not Decimal(float): 0.1 must stay 0.1, not the binary
    # expansion 0.1000000000000000055511151231257827.
    assert to_decimal(0.1) == Decimal("0.1")
    assert add(0.1, 0.2) == Decimal("0.3000")


def test_second_topup_credits_a_customer_who_already_has_a_balance():
    """The first top-up worked, the second returned HTTP 500 and was lost.

    Regression: `(balance or 0) + amount` used floats while the balance was
    zero and Decimals once it was not, so only returning customers crashed.
    """
    from unittest.mock import patch

    from database import SessionLocal, User

    user_id, code = _new_user_with_balance(10.0)
    fake = {"verified": True, "amount": 25.0, "sender": "TME",
            "currency": "USDT", "memo": f"Deposit {code}"}

    with patch("routers.payments.ChainService.verify_tx", return_value=fake), \
         patch("routers.payments._active_address_map", return_value={"TDEP1": None}), \
         patch("services.payment_fulfill.screen_address",
               return_value={"status": "pass", "reasons": []}):
        resp = TestClient(main_app()).post(
            "/payments/confirm",
            json={"method": "crypto_usdt", "chain": "TRON",
                  "tx_hash": f"second_{user_id}", "product": "balance"},
            headers=_auth(user_id),
        )

    assert resp.status_code == 200, resp.text

    db = SessionLocal()
    try:
        assert db.get(User, user_id).balance == Decimal("35.000000")
    finally:
        db.close()


def test_charge_for_check_deducts_a_real_decimal_balance():
    """Paying per check from a funded balance used to raise TypeError -> 500.

    The old unit test built a User with a float balance in memory, so it could
    never see this; only a value loaded from the database is a Decimal.
    """
    from decimal import Decimal

    from database import SessionLocal, User
    from services.billing import charge_for_check

    user_id, _ = _new_user_with_balance(3.0)
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        assert isinstance(user.balance, Decimal)
        method = charge_for_check(db, user)
        assert method == "balance"
        assert user.balance == Decimal("2.000000")
    finally:
        db.close()


def test_api_key_purchase_deducts_a_real_decimal_balance():
    """Buys an API key for a funded customer — used to be HTTP 500."""
    from config import get_settings
    from database import SessionLocal, User

    price = get_settings().API_PLANS["api_starter"]["price"]
    user_id, _ = _new_user_with_balance(float(price) + 5.0)

    resp = TestClient(main_app()).post("/auth/api-keys?plan=api_starter",
                                       headers=_auth(user_id))
    assert resp.status_code == 200, resp.text

    db = SessionLocal()
    try:
        assert db.get(User, user_id).balance == Decimal("5.000000")
    finally:
        db.close()


def test_concurrent_charges_charge_only_once():
    """Two simultaneous charges from 1.00 must not both succeed.

    `with_for_update()` alone was not enough: the user was already in the
    session (loaded by get_current_user), so the identity map returned the
    stale instance and both transactions deducted the old balance — two checks
    for one payment, second debit lost. populate_existing() fixes it.

    PostgreSQL only: SQLite ignores FOR UPDATE and serialises writers, so it
    cannot express the race this test is about.
    """
    import threading

    from database import SessionLocal, User, engine
    from services.billing import charge_for_check

    if engine.dialect.name != "postgresql":
        pytest.skip("row locks are what is under test; SQLite has none")

    user_id, _ = _new_user_with_balance(1.0)
    results = {}
    barrier = threading.Barrier(2)

    def worker(name):
        db = SessionLocal()
        try:
            user = db.get(User, user_id)      # what get_current_user does
            barrier.wait()                    # both reach the charge together
            try:
                results[name] = charge_for_check(db, user)
            except HTTPException as exc:
                results[name] = exc.status_code
        finally:
            db.close()

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("A", "B")]
    threads[0].start()
    threads[1].start()
    for t in threads:
        t.join()

    charged = [v for v in results.values() if v == "balance"]
    refused = [v for v in results.values() if v == 402]
    assert len(charged) == 1, f"expected exactly one charge, got {results}"
    assert len(refused) == 1, f"the other request must be refused, got {results}"

    db = SessionLocal()
    try:
        assert db.get(User, user_id).balance == Decimal("0.000000")
    finally:
        db.close()
