"""main.py: middleware, security headers, startup/shutdown and the paid checks.

`main.py` is where a request becomes a charge, so the tests cover the ordering
that protects the user (store the result before taking money, delete it if the
charge fails) as well as the operational edges (request ids, CSP, bootstrap).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import http_support  # noqa: E402
import main  # noqa: E402
from database import CheckHistory, SessionLocal  # noqa: E402

API = http_support.client()

TRON = "T" + "z" * 33


@pytest.fixture(autouse=True)
def _limits():
    http_support.reset_limits()


@pytest.fixture
def user():
    """A user with money and no free trial left, so /check really charges."""
    from database import SessionLocal, User

    created = http_support.make_user(email=f"{http_support.unique('main')}@example.com",
                                     balance=5.0)
    db = SessionLocal()
    db.query(User).filter(User.id == created.id).update({"free_check_used": True})
    db.commit()
    db.close()
    return created


def _result(address=TRON, chain="TRON", score=10, level="SAFE"):
    return {
        "address": address,
        "chain": chain,
        "risk_score": score,
        "risk_level": level,
        "list_versions": {"ofac": "2025-01"},
        "sanctions": {"is_sanctioned": False},
    }


def _patch_analyze(monkeypatch, result=None, exc=None):
    async def fake(address, chain, db=None):
        if exc:
            raise exc
        return dict(result or _result(address, chain))

    monkeypatch.setattr(main, "analyze_wallet", fake)


def _checks_count():
    db = SessionLocal()
    try:
        return db.query(CheckHistory).count()
    finally:
        db.close()


# ───────────────────────────── request context ─────────────────────────────

def test_every_response_carries_a_request_id():
    response = API.get("/health")

    assert response.status_code == 200
    assert len(response.headers["X-Request-ID"]) == 16


def test_a_sane_client_request_id_is_kept_for_correlation():
    response = API.get("/health", headers={"X-Request-ID": "abc-123_XYZ"})

    assert response.headers["X-Request-ID"] == "abc-123_XYZ"


@pytest.mark.parametrize("junk", [
    "x" * 80,            # too long
    "bad id with spaces",
    "newline\ninjection",
    "0" * 100,
])
def test_a_junk_request_id_is_replaced_not_logged(junk):
    response = API.get("/health", headers={"X-Request-ID": junk})

    assert response.headers["X-Request-ID"] != junk
    assert len(response.headers["X-Request-ID"]) == 16


def test_internal_errors_expose_a_reference_not_the_exception():
    from fastapi import HTTPException

    class Request:
        state = type("S", (), {"request_id": "abc123"})()

    err = main._internal_error(Request(), "Graph expansion", RuntimeError("trongrid?api_key=SECRET"))

    assert isinstance(err, HTTPException)
    assert err.status_code == 500
    assert "abc123" in err.detail
    assert "SECRET" not in err.detail and "trongrid" not in err.detail


# ───────────────────────────── security headers ─────────────────────────────

def test_html_pages_get_a_csp_and_frame_protection():
    response = API.get("/")

    assert response.status_code == 200
    headers = {k.lower(): v for k, v in response.headers.items()}
    # Report-only outside production, enforced in production — see config.py.
    csp = headers.get("content-security-policy") or headers.get(
        "content-security-policy-report-only")
    assert csp, "no CSP of either flavour"
    assert "default-src" in csp
    assert headers.get("x-frame-options") in ("DENY", "SAMEORIGIN")
    assert headers.get("x-content-type-options") == "nosniff"
    assert "referrer-policy" in headers
    assert "permissions-policy" in headers


def test_csp_allows_the_asset_hosts_the_templates_use():
    header, policy = main._csp_header_and_policy()

    assert header in ("Content-Security-Policy", "Content-Security-Policy-Report-Only")
    for host in ("https://cdn.tailwindcss.com", "https://fonts.gstatic.com", "https://flagcdn.com"):
        assert host in policy
    assert "'unsafe-eval'" not in policy
    assert "object-src 'none'" in policy
    assert "frame-ancestors" in policy


def test_csp_is_enforced_in_production(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")

    header, _ = main._csp_header_and_policy()

    assert header == "Content-Security-Policy"


def test_hsts_appears_only_in_production(monkeypatch):
    dev_headers = {k.lower() for k in API.get("/").headers}
    assert "strict-transport-security" not in dev_headers

    monkeypatch.setenv("ENVIRONMENT", "production")
    prod_response = API.get("/")
    assert prod_response.headers["Strict-Transport-Security"].startswith("max-age=31536000")


def test_json_endpoints_do_not_get_a_csp(monkeypatch):
    _patch_analyze(monkeypatch)
    response = API.get("/detect", params={"q": TRON})

    assert response.status_code == 200
    assert "content-security-policy" not in {k.lower() for k in response.headers}


# ───────────────────────────── lifecycle ─────────────────────────────

def test_bootstrap_failure_does_not_stop_startup(monkeypatch):
    import services.deposit_pool as pool_mod

    def explode(db):
        raise RuntimeError("database is not migrated yet")

    monkeypatch.setattr(pool_mod, "sync_all_pools", explode)

    main._bootstrap_deposit_pool()  # must log, not raise


def test_lifespan_bootstraps_and_releases_the_http_client(monkeypatch):
    import asyncio

    import services.http_client as http_mod

    booted, closed = [], []
    monkeypatch.setattr(main, "_bootstrap_deposit_pool", lambda: booted.append(1))

    async def fake_close():
        closed.append(1)

    monkeypatch.setattr(http_mod, "close_http_client", fake_close)

    async def run():
        async with main.lifespan(main.app):
            assert booted == [1]
        assert closed == [1]

    asyncio.run(run())


# ───────────────────────────── paid checks ─────────────────────────────

def test_check_stores_the_result_then_charges(user, monkeypatch):
    _patch_analyze(monkeypatch)
    before = _checks_count()

    response = API.get("/check", params={"address": TRON, "chain": "TRON"},
                       headers=http_support.auth_headers(user))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["report_id"] and body["sha256"]
    assert body["check_id"]
    assert body["share_token"]
    assert body["billing_method"] in ("balance", "credit", "free", "subscription", "free_trial")
    assert _checks_count() == before + 1
    assert float(http_support.load_user(user.id).balance) < 5.0


def test_check_refuses_when_the_user_cannot_pay(user, monkeypatch):
    from database import SessionLocal, User

    db = SessionLocal()
    db.query(User).filter(User.id == user.id).update(
        {"balance": 0.0, "check_credits": 0, "subscription_checks_left": 0,
         "subscription_expires_at": None, "free_check_used": True})
    db.commit()
    db.close()
    _patch_analyze(monkeypatch)
    before = _checks_count()

    response = API.get("/check", params={"address": TRON, "chain": "TRON"},
                       headers=http_support.auth_headers(user))

    assert response.status_code == 402
    assert _checks_count() == before  # nothing analysed or stored for free


def test_check_deletes_the_stored_result_when_billing_fails(user, monkeypatch):
    """A storage failure must never cost money — and a billing failure must not
    leave a free report behind either."""
    _patch_analyze(monkeypatch)
    before = _checks_count()

    def explode(db, current):
        raise RuntimeError("could not lock the user row")

    monkeypatch.setattr(main, "charge_for_check", explode)

    response = API.get("/check", params={"address": TRON, "chain": "TRON"},
                       headers=http_support.auth_headers(user))

    assert response.status_code == 500
    assert "could not lock" not in response.text  # internals stay in the log
    assert _checks_count() == before  # the saved row was rolled back
    assert float(http_support.load_user(user.id).balance) == 5.0


def test_check_does_not_charge_when_analysis_fails(user, monkeypatch):
    from fastapi import HTTPException

    _patch_analyze(monkeypatch, exc=HTTPException(status_code=502, detail="explorer unreachable"))
    before = _checks_count()

    response = API.get("/check", params={"address": TRON, "chain": "TRON"},
                       headers=http_support.auth_headers(user))

    assert response.status_code == 502
    assert _checks_count() == before
    assert float(http_support.load_user(user.id).balance) == 5.0


def test_check_requires_authentication():
    assert API.get("/check", params={"address": TRON}).status_code == 401


# ───────────────────────────── free trial ─────────────────────────────

def test_free_check_is_anonymous_and_reports_remaining_quota(monkeypatch):
    # Deterministic: the counter lives in Redis when Redis is up, and a stale key
    # from an earlier run would make this test flap.
    monkeypatch.setattr(main, "peek_daily", lambda bucket, limit: limit)
    monkeypatch.setattr(main, "count_and_incr_daily",
                        lambda bucket, limit: (True, limit - 1))
    _patch_analyze(monkeypatch)

    response = API.get("/check-free", params={"address": TRON, "chain": "TRON"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["trial"] is True
    assert body["free_checks_remaining"] == main.settings.FREE_CHECKS_PER_DAY - 1
    assert body["share_token"]
    assert body["check_id"]


def test_free_check_stops_at_the_daily_limit(monkeypatch):
    monkeypatch.setattr(main, "peek_daily", lambda bucket, limit: 0)
    _patch_analyze(monkeypatch)

    response = API.get("/check-free", params={"address": TRON, "chain": "TRON"})

    assert response.status_code == 429
    assert response.json()["detail"] == "FREE_LIMIT_REACHED"


def test_a_failed_free_check_does_not_consume_quota(monkeypatch):
    from fastapi import HTTPException

    spent = []
    monkeypatch.setattr(main, "peek_daily", lambda bucket, limit: 3)
    monkeypatch.setattr(main, "count_and_incr_daily",
                        lambda bucket, limit: spent.append(bucket) or (True, 2))
    _patch_analyze(monkeypatch, exc=HTTPException(status_code=400, detail="bad address"))

    response = API.get("/check-free", params={"address": "junk", "chain": "TRON"})

    assert response.status_code == 400
    assert spent == []  # quota is only taken after a successful analysis


def test_free_check_counts_the_second_call_against_the_same_bucket(monkeypatch):
    buckets = []
    monkeypatch.setattr(main, "peek_daily", lambda bucket, limit: 2)
    monkeypatch.setattr(main, "count_and_incr_daily",
                        lambda bucket, limit: buckets.append(bucket) or (True, 1))
    _patch_analyze(monkeypatch)

    API.get("/check-free", params={"address": TRON, "chain": "TRON"})
    API.get("/check-free", params={"address": TRON, "chain": "TRON"})

    assert len(buckets) == 2
    assert buckets[0] == buckets[1]


# ───────────────────────────── API key checks ─────────────────────────────

def test_api_check_counts_usage_and_returns_quota(user, monkeypatch):
    import hashlib

    from database import ApiKey, SessionLocal

    raw = "aml_" + http_support.unique("k")
    db = SessionLocal()
    db.add(ApiKey(user_id=user.id, key_hash=hashlib.sha256(raw.encode()).hexdigest(),
                  key_prefix=raw[:10], plan="api_starter", quota_monthly=5,
                  used_this_month=0, active=True))
    db.commit()
    db.close()

    _patch_analyze(monkeypatch, _result("0x" + "a" * 40, "ETH"))
    response = API.get("/v1/check", params={"address": "0x" + "a" * 40, "chain": "ETH"},
                       headers={"X-API-Key": raw})

    assert response.status_code == 200, response.text
    assert response.json()["quota_remaining"] == 4
    assert response.json()["check_id"]
    db = SessionLocal()
    try:
        key = db.query(ApiKey).filter(ApiKey.key_prefix == raw[:10]).one()
        assert key.used_this_month == 1
    finally:
        db.close()


def test_api_check_requires_a_key():
    assert API.get("/v1/check", params={"address": TRON}).status_code == 401


# ───────────────────────────── pages and helpers ─────────────────────────────

@pytest.mark.parametrize("path", ["/", "/webapp", "/privacy", "/terms"])
def test_static_pages_render(path):
    response = API.get(path)

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_unknown_language_falls_back_to_english():
    assert API.get("/", params={"lang": "xx"}).status_code == 200


def test_detect_returns_chain_and_kind():
    body = API.get("/detect", params={"q": TRON}).json()

    assert body["chain"] == "TRON"
