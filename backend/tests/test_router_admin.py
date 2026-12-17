"""HTTP contract of /admin — the only exit for parked money.

Screening can park a payment in `pending_review`, and a human has to decide.
These endpoints are that decision, so the tests cover the refusals (non-admin,
stale state, unknown ids) as carefully as the approvals.
"""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import http_support  # noqa: E402
from database import CheckHistory, Dispute, Payment, SessionLocal, User  # noqa: E402
from time_utils import utcnow  # noqa: E402

API = http_support.client()


@pytest.fixture(autouse=True)
def _limits():
    http_support.reset_limits()


@pytest.fixture(autouse=True)
def _clean_ledger():
    """The admin endpoints report on the whole table, so each case needs a blank one."""
    db = SessionLocal()
    try:
        db.query(Dispute).delete()
        db.query(Payment).delete()
        db.query(CheckHistory).delete()
        db.commit()
    finally:
        db.close()
    yield


@pytest.fixture
def admin():
    return http_support.make_user(email=f"{http_support.unique('adm')}@example.com", is_admin=True)


@pytest.fixture
def user():
    return http_support.make_user(email=f"{http_support.unique('usr')}@example.com", balance=0.0)


def _auth(account):
    return http_support.auth_headers(account)


def _payment(user, **overrides):
    row = Payment(
        user_id=user.id,
        amount=overrides.pop("amount", 10.0),
        currency=overrides.pop("currency", "USDT"),
        status=overrides.pop("status", "pending_review"),
        tx_hash=overrides.pop("tx_hash", http_support.unique("pay")),
        product=overrides.pop("product", "balance"),
        screening_status=overrides.pop("screening_status", "review"),
        screening_detail=overrides.pop("screening_detail", "goplus:cybercrime"),
        **overrides,
    )
    db = SessionLocal()
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    finally:
        db.close()


# ─────────────────────────────── access control ───────────────────────────────

@pytest.mark.parametrize("method,path,body", [
    ("get", "/admin/stats", None),
    ("get", "/admin/health/worker", None),
    ("get", "/admin/payments/pending", None),
    ("post", "/admin/payments/1/review", {"approve": True, "note": ""}),
    ("get", "/admin/disputes", None),
    ("patch", "/admin/disputes/1", {"status": "resolved"}),
    ("get", "/admin/users", None),
])
def test_every_admin_endpoint_refuses_anonymous_and_non_admins(method, path, body, user):
    call = getattr(API, method)

    anonymous = call(path, json=body) if body is not None else call(path)
    assert anonymous.status_code == 401

    headers = _auth(user)
    forbidden = call(path, json=body, headers=headers) if body is not None else call(path, headers=headers)
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"] == "Admin only"


# ─────────────────────────────── stats ───────────────────────────────

def test_stats_counts_and_splits_revenue_by_currency(admin, user):
    from services.payments.stars import fulfill_stars_payment

    _payment(user, amount=10.0, status="completed", currency="USDT")
    _payment(user, amount=4.0, status="completed", currency="USDT")
    _payment(user, amount=1.0, status="completed", currency="USD", tx_hash="ref_bonus_x",
             product="referral")
    _payment(user, amount=7.0, status="completed", currency="USD", tx_hash="api_key_x")
    _payment(user, amount=2.0, status="pending_review")
    db = SessionLocal()
    try:
        db.add(CheckHistory(user_id=user.id, address="T" + "a" * 33, chain="TRON", risk_score=1))
        db.commit()
        fulfill_stars_payment(db, user_id=user.id, product="balance", stars_amount=250,
                              telegram_charge_id=f"charge-{http_support.unique('s')}")
    finally:
        db.close()

    body = API.get("/admin/stats", headers=_auth(admin)).json()

    # $14 of stablecoin revenue; referral and api_key_ rows are internal moves.
    assert body["revenue_usd"] == pytest.approx(14.0)
    # 250 stars bought by the user above, converted at 50 stars per USD.
    assert body["revenue_stars"] == pytest.approx(250.0)
    assert body["revenue_stars_usd"] == pytest.approx(5.0)
    assert body["revenue_total_usd"] == pytest.approx(19.0)
    assert body["pending_reviews"] == 1
    assert body["redis"] in ("ok", "fallback_memory")
    assert body["users"] >= 2


def test_stats_does_not_treat_stars_as_dollars(admin, user):
    """Regression: 500 stars used to be counted as $500 of revenue."""
    _payment(user, amount=500.0, status="completed", currency="XTR")

    body = API.get("/admin/stats", headers=_auth(admin)).json()

    assert body["revenue_usd"] == 0.0
    assert body["revenue_total_usd"] == pytest.approx(10.0)


# ─────────────────────────────── worker health ───────────────────────────────

def test_worker_health_reports_a_missing_heartbeat(admin, monkeypatch):
    import services.redis_client as redis_mod

    monkeypatch.setattr(redis_mod, "cache_get", lambda key: None)

    body = API.get("/admin/health/worker", headers=_auth(admin)).json()

    assert body["alive"] is False
    assert "no heartbeat" in body["reason"]


def test_worker_health_reads_a_fresh_and_a_stale_heartbeat(admin, monkeypatch):
    import services.redis_client as redis_mod

    fresh = utcnow().isoformat()
    monkeypatch.setattr(redis_mod, "cache_get", lambda key: fresh)
    body = API.get("/admin/health/worker", headers=_auth(admin)).json()
    assert body["alive"] is True
    assert body["age_seconds"] <= 2

    stale = (utcnow() - timedelta(minutes=10)).isoformat()
    monkeypatch.setattr(redis_mod, "cache_get", lambda key: stale)
    body = API.get("/admin/health/worker", headers=_auth(admin)).json()
    assert body["alive"] is False


def test_worker_health_survives_an_unreadable_heartbeat(admin, monkeypatch):
    import services.redis_client as redis_mod

    monkeypatch.setattr(redis_mod, "cache_get", lambda key: "not-a-date")

    body = API.get("/admin/health/worker", headers=_auth(admin)).json()

    assert body["alive"] is False
    assert "unreadable" in body["reason"]


# ─────────────────────────── pending payments ───────────────────────────

def test_pending_list_defaults_to_the_review_queue(admin, user):
    pending = _payment(user, amount=3.0)
    _payment(user, amount=4.0, status="completed")

    body = API.get("/admin/payments/pending", headers=_auth(admin)).json()

    assert body["count"] == 1
    assert body["payments"][0]["id"] == pending.id
    assert body["payments"][0]["screening_detail"] == "goplus:cybercrime"
    assert body["payments"][0]["created_at"]


def test_pending_list_can_read_back_decided_payments(admin, user):
    _payment(user, amount=4.0, status="completed", reviewed_by=admin.id)

    body = API.get("/admin/payments/pending", params={"status": "completed"},
                   headers=_auth(admin)).json()

    assert body["count"] == 1
    assert body["payments"][0]["reviewed_by"] == admin.id


def test_pending_list_rejects_a_bogus_status_and_absurd_limits(admin):
    assert API.get("/admin/payments/pending", params={"status": "refunded"},
                   headers=_auth(admin)).status_code == 422
    assert API.get("/admin/payments/pending", params={"limit": 5000},
                   headers=_auth(admin)).status_code == 422
    assert API.get("/admin/payments/pending", params={"limit": 0},
                   headers=_auth(admin)).status_code == 422


# ─────────────────────────── review decisions ───────────────────────────

def test_approving_a_parked_payment_credits_the_user(admin, user):
    payment = _payment(user, amount=12.5, product="balance")

    resp = API.post(f"/admin/payments/{payment.id}/review",
                    json={"approve": True, "note": "sender verified with support"},
                    headers=_auth(admin))

    assert resp.status_code == 200, resp.text
    assert resp.json()["reviewed_by"] == admin.id
    assert float(http_support.load_user(user.id).balance) == pytest.approx(12.5)
    db = SessionLocal()
    try:
        row = db.query(Payment).filter(Payment.id == payment.id).one()
        assert row.status == "completed"
        assert row.screening_status == "manual_approved"
        assert row.reviewed_by == admin.id
        assert row.reviewed_at is not None
        assert "sender verified with support" in (row.screening_detail or "")
    finally:
        db.close()


def test_approving_a_package_payment_adds_checks(admin, user):
    payment = _payment(user, amount=25.0, product="pack_10")

    resp = API.post(f"/admin/payments/{payment.id}/review", json={"approve": True},
                    headers=_auth(admin))

    assert resp.status_code == 200
    assert http_support.load_user(user.id).check_credits >= 10


def test_rejecting_a_payment_credits_nothing(admin, user):
    payment = _payment(user, amount=12.5)

    resp = API.post(f"/admin/payments/{payment.id}/review",
                    json={"approve": False, "note": "sanctioned sender"},
                    headers=_auth(admin))

    assert resp.status_code == 200
    assert float(http_support.load_user(user.id).balance) == 0.0
    db = SessionLocal()
    try:
        row = db.query(Payment).filter(Payment.id == payment.id).one()
        assert row.status == "rejected"
        assert row.screening_status == "manual_rejected"
    finally:
        db.close()


def test_review_notes_are_bounded(admin, user):
    payment = _payment(user)

    resp = API.post(f"/admin/payments/{payment.id}/review",
                    json={"approve": True, "note": "x" * 5000}, headers=_auth(admin))

    assert resp.status_code == 200
    db = SessionLocal()
    try:
        row = db.query(Payment).filter(Payment.id == payment.id).one()
        assert len(row.review_note) <= 500
    finally:
        db.close()


def test_review_refuses_an_unknown_payment(admin):
    assert API.post("/admin/payments/999999/review", json={"approve": True},
                    headers=_auth(admin)).status_code == 404


def test_review_refuses_a_payment_in_the_wrong_state(admin, user):
    payment = _payment(user, status="rejected")

    resp = API.post(f"/admin/payments/{payment.id}/review", json={"approve": True},
                    headers=_auth(admin))

    assert resp.status_code == 409
    assert "only pending_review" in resp.json()["detail"]


# ─────────────────────────────── disputes ───────────────────────────────

def _dispute(user, **overrides):
    row = Dispute(
        user_id=user.id,
        address=overrides.pop("address", "T" + "a" * 33),
        chain="TRON",
        message=overrides.pop("message", "score looks wrong"),
        status=overrides.pop("status", "open"),
    )
    db = SessionLocal()
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    finally:
        db.close()


def test_disputes_are_listed_for_an_admin(admin, user):
    open_one = _dispute(user)
    _dispute(user, status="resolved", message="done")

    everything = API.get("/admin/disputes", headers=_auth(admin)).json()
    only_open = API.get("/admin/disputes", params={"status": "open"}, headers=_auth(admin)).json()

    assert everything["count"] == 2
    assert only_open["count"] == 1
    assert only_open["disputes"][0]["id"] == open_one.id
    assert only_open["disputes"][0]["message"] == "score looks wrong"


def test_dispute_status_moves_through_the_pipeline(admin, user):
    dispute = _dispute(user)

    reviewing = API.patch(f"/admin/disputes/{dispute.id}", json={"status": "reviewing"},
                          headers=_auth(admin))
    assert reviewing.status_code == 200
    assert reviewing.json()["status"] == "reviewing"
    assert reviewing.json()["resolved_by"] is None

    resolved = API.patch(f"/admin/disputes/{dispute.id}",
                         json={"status": "resolved", "note": "score re-run, corrected"},
                         headers=_auth(admin))
    assert resolved.status_code == 200
    body = resolved.json()
    assert body["status"] == "resolved"
    assert body["resolved_by"] == admin.id
    assert body["resolved_at"] is not None
    assert body["resolution_note"] == "score re-run, corrected"


def test_dispute_update_validates_status_and_id(admin, user):
    dispute = _dispute(user)

    assert API.patch(f"/admin/disputes/{dispute.id}", json={"status": "closed"},
                     headers=_auth(admin)).status_code == 400
    assert API.patch("/admin/disputes/999999", json={"status": "resolved"},
                     headers=_auth(admin)).status_code == 404


# ─────────────────────────────── users ───────────────────────────────

def test_user_search_matches_email_and_username(admin, user):
    tag = http_support.unique("find")
    db = SessionLocal()
    db.add(User(email=f"{tag}@example.com", username=f"{tag}_nick", hashed_password="x"))
    db.commit()
    db.close()

    by_email = API.get("/admin/users", params={"query": tag}, headers=_auth(admin)).json()
    assert by_email["count"] == 1

    by_query = API.get("/admin/users", params={"query": "no-such-user-anywhere"},
                       headers=_auth(admin)).json()
    assert by_query["count"] == 0


def test_user_list_never_leaks_hashes(admin, user):
    body = API.get("/admin/users", params={"query": user.email}, headers=_auth(admin)).json()

    row = body["users"][0]
    assert row["email"] == user.email
    assert "hashed_password" not in row
    assert "password" not in str(row).lower()


def test_user_list_limit_is_bounded(admin):
    assert API.get("/admin/users", params={"limit": 0}, headers=_auth(admin)).status_code == 422
    assert API.get("/admin/users", params={"limit": 201}, headers=_auth(admin)).status_code == 422
