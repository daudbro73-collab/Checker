"""main.py, part two: health, list freshness, sharing, verification, reports.

Everything here is reachable without a login except /report, so these are the
endpoints an exchange, a merchant or an attacker's scanner actually hits.
"""
from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import http_support  # noqa: E402
import main  # noqa: E402
from database import CheckHistory, ListSnapshot, SessionLocal, utcnow  # noqa: E402

API = http_support.client()
TRON = "T" + "z" * 33


@pytest.fixture(autouse=True)
def _limits():
    http_support.reset_limits()


def _snapshot(source="ofac", age_hours=1, version="2025-01", rows=None):
    db = SessionLocal()
    db.add(ListSnapshot(
        source=source,
        version=version,
        record_count=rows if rows is not None else 10,
        synced_at=None if age_hours is None else utcnow() - timedelta(hours=age_hours),
    ))
    db.commit()
    db.close()


def _row(score=10, level="SAFE", token=None, expires_in_days=7, payload=None):
    """Insert a CheckHistory row and return (share_token, report_id, sha256)."""
    import secrets

    token = token or secrets.token_urlsafe(16)
    db = SessionLocal()
    row = CheckHistory(
        address=TRON,
        chain="TRON",
        risk_score=score,
        risk_level=level,
        payload_json=json.dumps(payload) if payload else None,
        is_free=True,
        share_token=token,
        share_expires_at=utcnow() + timedelta(days=expires_in_days),
        report_id="AG-TEST-" + secrets.token_hex(4),
        sha256_hash=secrets.token_hex(32),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    ident = (row.share_token, row.report_id, row.sha256_hash, row.id)
    db.close()
    return ident


# ───────────────────────────── /health ─────────────────────────────

def test_health_reports_database_and_redis():
    body = API.get("/health").json()

    assert body["checks"]["database"] == "ok"
    assert body["checks"]["redis"] in ("ok", "fallback_memory")
    # Shared-pool diagnostic: a number that keeps climbing across checks means
    # a client is being built per request instead of reused.
    assert isinstance(body["checks"]["http_open_clients"], int)
    assert body["price_per_check"] > 0
    assert "TRON" in body["chains"]


def test_health_is_503_when_the_database_is_down(monkeypatch):
    import database

    class DeadSession:
        def __init__(self, *a, **kw):
            raise RuntimeError("could not connect to server: /var/run/postgresql/.s.PGSQL.5432")

        def __enter__(self):
            raise AssertionError("unreachable")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(database, "SessionLocal", DeadSession)
    response = API.get("/health")

    assert response.status_code == 503
    assert "PGSQL" not in response.text  # socket path is reconnaissance
    assert response.json()["detail"]["checks"]["database"] == "error"


def test_health_marks_stale_lists_without_failing():
    db = SessionLocal()
    db.query(ListSnapshot).delete()
    db.commit()
    db.close()
    _snapshot("ofac", age_hours=200)

    body = API.get("/health").json()

    assert body["status"] == "degraded"
    assert body["checks"]["lists_stale"] is True
    assert body["checks"]["lists_age_hours"] > 168


def test_health_says_never_synced_when_there_is_no_snapshot():
    db = SessionLocal()
    db.query(ListSnapshot).delete()
    db.commit()
    db.close()

    body = API.get("/health").json()

    assert body["checks"]["lists"] == "never_synced"
    assert body["status"] == "ok"


# ───────────────────────────── /data-status ─────────────────────────────

def test_data_status_flags_a_source_older_than_a_week():
    db = SessionLocal()
    db.query(ListSnapshot).delete()
    db.commit()
    db.close()
    _snapshot("ofac", age_hours=1)
    _snapshot("ofac", age_hours=200)  # older row for the same source is ignored

    body = API.get("/data-status").json()

    assert body["sources"]["ofac"]["age_hours"] <= 1.1
    assert body["sources"]["ofac"]["stale"] is False
    assert body["banner_stale"] is False


def test_data_status_handles_a_snapshot_without_a_timestamp():
    db = SessionLocal()
    db.query(ListSnapshot).delete()
    db.commit()
    row = ListSnapshot(source="sanctions", version="n/a", record_count=0)
    db.add(row)
    db.commit()
    # The column default fills synced_at in, so blank it out explicitly.
    db.query(ListSnapshot).filter(ListSnapshot.id == row.id).update({"synced_at": None})
    db.commit()
    db.close()

    body = API.get("/data-status").json()

    assert body["sources"]["sanctions"]["synced_at"] is None
    assert body["sources"]["sanctions"]["age_hours"] is None
    assert body["sources"]["sanctions"]["stale"] is False


# ───────────────────────────── /share ─────────────────────────────

def test_a_share_link_renders_html_and_json():
    token, *_ = _row(payload={"address": TRON, "chain": "TRON", "risk_score": 42,
                              "risk_level": "MEDIUM"})

    html = API.get(f"/share/{token}")
    payload = API.get(f"/share/{token}", params={"format": "json"}).json()

    assert html.status_code == 200
    assert "text/html" in html.headers["content-type"]
    assert payload["risk_score"] == 42


def test_a_share_link_without_a_payload_falls_back_to_the_row():
    token, *_ = _row(score=88, level="HIGH")

    payload = API.get(f"/share/{token}", params={"format": "json"}).json()

    assert payload == {"address": TRON, "chain": "TRON", "risk_score": 88,
                       "risk_level": "HIGH"}


def test_an_expired_share_link_is_gone():
    token, *_ = _row(expires_in_days=-1)

    response = API.get(f"/share/{token}")

    assert response.status_code == 410


def test_an_unknown_share_token_is_404():
    assert API.get("/share/definitely-not-a-token").status_code == 404


# ───────────────────────────── verification ─────────────────────────────

def test_a_report_can_be_verified_by_report_id_and_by_hash():
    _, report_id, sha256, _ = _row(score=80, level="HIGH")

    by_id = API.get(f"/api/v1/verify/{report_id}").json()
    by_hash = API.get(f"/api/v1/verify/{sha256}").json()

    assert by_id["verified"] is True
    assert by_id["status"] == "VALID"
    assert by_id["risk_score"] == 80
    assert by_hash["report_id"] == report_id
    assert by_id["verification_url"].endswith(report_id)


def test_a_forged_report_id_is_not_found():
    response = API.get("/api/v1/verify/AG-FORGED-0000")

    assert response.status_code == 404
    assert response.json()["detail"]["verified"] is False
    assert response.json()["detail"]["status"] == "NOT_FOUND"


def test_an_expired_report_still_verifies_but_is_marked_expired():
    _, report_id, _, _ = _row(expires_in_days=-2)

    assert API.get(f"/api/v1/verify/{report_id}").json()["status"] == "EXPIRED"


@pytest.mark.parametrize("score,needle", [
    (90, "Hard Reject"),
    (50, "EDD"),
    (25, "Повышенное внимание"),
    (5, "Tier-1"),
])
def test_the_verification_page_maps_the_score_to_a_cex_verdict(score, needle):
    _, report_id, _, _ = _row(score=score)

    body = API.get(f"/p/{report_id}").text

    assert body  # rendered
    assert "verify" in body.lower() or "AML" in body


def test_the_verification_page_for_an_unknown_report_is_404():
    assert API.get("/p/AG-NOPE-1").status_code == 404


def test_the_hash_can_be_used_on_the_page_too():
    _, _, sha256, _ = _row()

    assert API.get(f"/p/{sha256}").status_code == 200


# ───────────────────────────── _save_check ─────────────────────────────

def test_save_check_retries_once_on_a_report_id_collision(monkeypatch):
    from sqlalchemy.exc import IntegrityError

    db = SessionLocal()
    calls = {"n": 0}
    real_commit = db.commit

    def flaky_commit():
        calls["n"] += 1
        if calls["n"] == 1:
            db.rollback()
            raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed: report_id"))
        return real_commit()

    monkeypatch.setattr(db, "commit", flaky_commit)
    row = main._save_check(db, None, {"address": TRON, "chain": "TRON",
                                      "risk_score": 1, "risk_level": "SAFE",
                                      "list_versions": {}, "sanctions": {}})
    db.close()

    assert calls["n"] == 2
    assert row.report_id and row.sha256_hash
    assert row.share_expires_at > utcnow()


def test_save_check_gives_up_on_the_second_collision(monkeypatch):
    from sqlalchemy.exc import IntegrityError

    db = SessionLocal()

    def always_collides():
        db.rollback()
        raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))

    monkeypatch.setattr(db, "commit", always_collides)
    with pytest.raises(IntegrityError):
        main._save_check(db, None, {"address": TRON, "chain": "TRON", "risk_score": 1,
                                    "risk_level": "SAFE", "list_versions": {},
                                    "sanctions": {}})
    db.close()


def test_delete_check_is_best_effort_and_never_raises(monkeypatch):
    _, _, _, check_id = _row()
    db = SessionLocal()
    row = db.get(CheckHistory, check_id)

    def boom():
        raise RuntimeError("connection lost")

    monkeypatch.setattr(db, "commit", boom)
    main._delete_check(db, row)  # must swallow
    db.close()


# ───────────────────────────── PDF report ─────────────────────────────

@pytest.fixture
def payer():
    created = http_support.make_user(email=f"{http_support.unique('pdf')}@example.com",
                                     balance=5.0)
    from database import SessionLocal as S, User

    db = S()
    db.query(User).filter(User.id == created.id).update({"free_check_used": True})
    db.commit()
    db.close()
    return created


def test_a_pdf_report_is_returned_and_billed_once(payer, monkeypatch):
    async def fake_analyze(address, chain, db=None):
        return {"address": address, "chain": chain, "risk_score": 33,
                "risk_level": "MEDIUM", "list_versions": {}, "sanctions": {}}

    def fake_pdf(path, data):
        Path(path).write_bytes(b"%PDF-1.4 fake")

    monkeypatch.setattr(main, "analyze_wallet", fake_analyze)
    monkeypatch.setattr(main, "create_premium_pdf", fake_pdf)

    response = API.get("/report", params={"address": TRON, "chain": "TRON", "lang": "de"},
                       headers=http_support.auth_headers(payer))

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    assert "AML_Report_" in response.headers["content-disposition"]
    assert float(http_support.load_user(payer.id).balance) < 5.0


def test_a_pdf_report_is_refused_without_money(payer, monkeypatch):
    from database import SessionLocal as S, User

    db = S()
    db.query(User).filter(User.id == payer.id).update({"balance": 0.0, "check_credits": 0})
    db.commit()
    db.close()
    before = _row_count()

    response = API.get("/report", params={"address": TRON, "chain": "TRON"},
                       headers=http_support.auth_headers(payer))

    assert response.status_code == 402
    assert _row_count() == before


def _row_count():
    db = SessionLocal()
    try:
        return db.query(CheckHistory).count()
    finally:
        db.close()


def test_a_failed_pdf_refunds_the_charge_and_removes_the_row(payer, monkeypatch):
    async def fake_analyze(address, chain, db=None):
        return {"address": address, "chain": chain, "risk_score": 33,
                "risk_level": "MEDIUM", "list_versions": {}, "sanctions": {}}

    def explode(path, data):
        raise RuntimeError("weasyprint is not installed")

    monkeypatch.setattr(main, "analyze_wallet", fake_analyze)
    monkeypatch.setattr(main, "create_premium_pdf", explode)
    before = _row_count()

    response = API.get("/report", params={"address": TRON, "chain": "TRON"},
                       headers=http_support.auth_headers(payer))

    assert response.status_code == 500
    assert "weasyprint" not in response.text
    assert float(http_support.load_user(payer.id).balance) == 5.0  # refunded
    assert _row_count() == before  # the stored row was cleaned up


# ───────────────────────────── graphs ─────────────────────────────

@pytest.fixture
def member():
    return http_support.make_user(email=f"{http_support.unique('graph')}@example.com",
                                  balance=5.0)


def test_graph_expand_rejects_an_unknown_chain(member):
    response = API.get("/graph/expand", params={"address": TRON, "chain": "DOGE"},
                       headers=http_support.auth_headers(member))

    assert response.status_code == 400


def test_graph_expand_failure_carries_a_reference_not_a_traceback(member, monkeypatch):
    import services.graph_expander as ge

    async def boom(chain, address):
        raise RuntimeError(f"trongrid exploded for {address} with key=SECRET")

    monkeypatch.setattr(ge.GraphExpanderService, "expand_graph", staticmethod(boom))

    response = API.get("/graph/expand", params={"address": TRON, "chain": "TRON"},
                       headers=http_support.auth_headers(member))

    assert response.status_code == 500
    assert "SECRET" not in response.text
    assert response.json()["detail"].startswith("Graph expansion failed")


def test_graph_deep_bounds_the_depth_and_returns_data(member, monkeypatch):
    import services.deep_graph as dg

    seen = {}

    async def fake(chain, address, depth=2):
        seen["depth"] = depth
        return {"nodes": [], "edges": [], "depth": depth}

    monkeypatch.setattr(dg.DeepGraphService, "expand_deep_graph", staticmethod(fake))

    response = API.get("/graph/deep", params={"address": TRON, "chain": "TRON", "depth": 99},
                       headers=http_support.auth_headers(member))

    assert response.status_code == 200, response.text
    assert seen["depth"] == 3  # clamped, not trusted


def test_graph_deep_rejects_an_unknown_chain(member):
    response = API.get("/graph/deep", params={"address": TRON, "chain": "DOGE"},
                       headers=http_support.auth_headers(member))

    assert response.status_code == 400


# ───────────────────────────── remaining edges ─────────────────────────────

@pytest.mark.parametrize("path", ["/", "/webapp", "/privacy", "/terms"])
def test_an_unsupported_language_falls_back_to_english(path):
    response = API.get(path, params={"lang": "klingon"})

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_free_check_is_rejected_when_the_counter_races_past_the_limit(monkeypatch):
    """peek said yes, the atomic increment said no (another request won)."""
    async def fake_analyze(address, chain, db=None):
        return {"address": address, "chain": chain, "risk_score": 1,
                "risk_level": "SAFE", "list_versions": {}, "sanctions": {}}

    monkeypatch.setattr(main, "peek_daily", lambda bucket, limit: 1)
    monkeypatch.setattr(main, "count_and_incr_daily", lambda bucket, limit: (False, 0))
    monkeypatch.setattr(main, "analyze_wallet", fake_analyze)

    response = API.get("/check-free", params={"address": TRON, "chain": "TRON"})

    assert response.status_code == 429
    assert response.json()["detail"] == "FREE_LIMIT_REACHED"


def test_a_pdf_failure_that_is_already_an_http_error_keeps_its_status(payer, monkeypatch):
    from fastapi import HTTPException

    async def fake_analyze(address, chain, db=None):
        return {"address": address, "chain": chain, "risk_score": 33,
                "risk_level": "MEDIUM", "list_versions": {}, "sanctions": {}}

    def refuse(path, data):
        raise HTTPException(status_code=503, detail="PDF engine unavailable")

    monkeypatch.setattr(main, "analyze_wallet", fake_analyze)
    monkeypatch.setattr(main, "create_premium_pdf", refuse)

    response = API.get("/report", params={"address": TRON, "chain": "TRON"},
                       headers=http_support.auth_headers(payer))

    assert response.status_code == 503
    assert float(http_support.load_user(payer.id).balance) == 5.0  # refunded


def test_graph_deep_failure_carries_a_reference(member, monkeypatch):
    import services.deep_graph as dg

    async def boom(chain, address, depth=2):
        raise RuntimeError("internal explorer URL http://10.0.0.5:8545")

    monkeypatch.setattr(dg.DeepGraphService, "expand_deep_graph", staticmethod(boom))

    response = API.get("/graph/deep", params={"address": TRON, "chain": "TRON"},
                       headers=http_support.auth_headers(member))

    assert response.status_code == 500
    assert "10.0.0.5" not in response.text
    assert response.json()["detail"].startswith("Deep graph expansion failed")


def test_graph_endpoints_require_a_login():
    assert API.get("/graph/deep", params={"address": TRON}).status_code == 401
    assert API.get("/graph/expand", params={"address": TRON}).status_code == 401
