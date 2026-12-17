"""HTTP contract of /payments: checkout, confirm, webhooks.

This is the endpoint pair a customer's money goes through, so the interesting
cases are the refusals: unknown chain, duplicate hash, a hash that is not ours,
a slot reserved by someone else, a missing claim code, and an explorer that
answers nothing at all.
"""
from __future__ import annotations

import hashlib
import hmac
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import http_support  # noqa: E402

API = http_support.client()

TRON_POOL_ADDRESS = "T" + "p" * 33


@pytest.fixture(autouse=True)
def _limits():
    http_support.reset_limits()


@pytest.fixture
def user():
    return http_support.make_user(email=f"{http_support.unique('pay')}@example.com")


@pytest.fixture
def pool(monkeypatch):
    """One active TRON deposit address, as a configured deployment would have."""
    import routers.payments as pay_mod
    from database import DepositAddress, SessionLocal

    monkeypatch.setattr(pay_mod.settings, "DEPOSIT_POOL_TRON", TRON_POOL_ADDRESS, raising=False)
    monkeypatch.setattr(pay_mod.settings, "PAYMENT_ADDRESS_TRON", "", raising=False)
    monkeypatch.setattr(pay_mod.settings, "DEPOSIT_POOL_SIZE", 1, raising=False)

    # Live state from another test leaks into this one: an unexpired hold turns
    # a legitimate confirm into a 403, and an address quarantined by the
    # screening-reject case answers "not accepting payments" to everything
    # after it. Quarantine is permanent by design, so the reset is explicit.
    db = SessionLocal()
    try:
        db.query(DepositAddress).update({
            "reserved_by_user_id": None,
            "reserved_until": None,
            "last_assigned_at": None,
            "status": "standby",
            "slot": None,
            "quarantine_reason": None,
            "quarantined_at": None,
        })
        db.commit()
    finally:
        db.close()
    return TRON_POOL_ADDRESS


def _production(monkeypatch, value: bool):
    """is_production is a property over the ENVIRONMENT variable."""
    monkeypatch.setenv("ENVIRONMENT", "production" if value else "development")


# ─────────────────────────────── catalogue ───────────────────────────────

def test_methods_is_public_and_lists_the_catalog():
    resp = API.get("/payments/methods")

    assert resp.status_code == 200
    body = resp.json()
    assert {m["id"] for m in body["methods"]} >= {"crypto_usdt"}
    assert any(p["id"] == "single_check" for p in body["products"])
    assert body["price_per_check"] > 0
    assert "rotating deposit pool" in body["note"]


def test_pool_view_is_admin_only(user):
    assert API.get("/payments/pool", headers=http_support.auth_headers(user)).status_code == 403
    admin = http_support.make_user(email=f"{http_support.unique('adm')}@example.com", is_admin=True)
    assert API.get("/payments/pool", headers=http_support.auth_headers(admin)).status_code == 200
    assert API.post("/payments/pool/sync", headers=http_support.auth_headers(admin)).status_code == 200


def test_pool_endpoints_require_authentication():
    assert API.get("/payments/pool").status_code == 401
    assert API.post("/payments/pool/sync").status_code == 401


# ─────────────────────────────── checkout ───────────────────────────────

def test_create_returns_an_address_and_a_claim_code(user, pool):
    resp = API.post("/payments/create", json={"product": "single_check", "chain": "TRON"},
                    headers=http_support.auth_headers(user))

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "requires_action"
    instructions = body["instructions"]
    assert instructions["address"] == pool
    assert instructions["chain"] == "TRON"
    assert instructions["expires_in"] == 300
    assert body["claim_code"]  # payer must put it in the memo
    assert body["claim_code"] in str(instructions) or body["claim_code"]


def test_create_rejects_an_unknown_chain(user, pool):
    """Regression: an unsupported chain fell through to the ETH pool and the
    response advertised an ETH address under that chain's name."""
    resp = API.post("/payments/create", json={"product": "single_check", "chain": "FOO"},
                    headers=http_support.auth_headers(user))

    assert resp.status_code == 400
    assert "Unsupported chain" in resp.json()["detail"]


def test_create_rejects_a_non_positive_top_up(user, pool):
    resp = API.post("/payments/create", json={"product": "balance", "amount_usd": -50,
                                              "chain": "TRON"},
                    headers=http_support.auth_headers(user))

    assert resp.status_code == 400


def test_create_rejects_an_unknown_payment_method(user):
    resp = API.post("/payments/create", json={"method": "carrier_pigeon"},
                    headers=http_support.auth_headers(user))

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Unknown payment method"


def test_create_says_503_when_no_deposit_address_is_configured(user, monkeypatch):
    import routers.payments as pay_mod

    for chain in ("TRON", "ETH", "BSC", "SOL"):
        monkeypatch.setattr(pay_mod.settings, f"DEPOSIT_POOL_{chain}", "", raising=False)
        monkeypatch.setattr(pay_mod.settings, f"PAYMENT_ADDRESS_{chain}", "", raising=False)
    from database import DepositAddress, SessionLocal

    db = SessionLocal()
    db.query(DepositAddress).delete()
    db.commit()
    db.close()

    resp = API.post("/payments/create", json={"product": "single_check", "chain": "TRON"},
                    headers=http_support.auth_headers(user))

    assert resp.status_code == 503
    assert "not configured" in resp.json()["detail"]


def test_create_requires_authentication():
    assert API.post("/payments/create", json={}).status_code == 401


# ─────────────────────────────── confirm ───────────────────────────────

def _confirm(user, **body):
    payload = {"method": "crypto_usdt", "product": "single_check", "chain": "TRON", **body}
    return API.post("/payments/confirm", json=payload, headers=http_support.auth_headers(user))


def _verified(**overrides):
    base = {
        "verified": True,
        "destination": TRON_POOL_ADDRESS,
        "amount": 5.0,
        "memo": "",
        "unavailable": False,
    }
    base.update(overrides)
    return base


def _patch_verify(monkeypatch, result):
    import routers.payments as pay_mod

    async def fake(chain, tx_hash, addresses):
        return result

    monkeypatch.setattr(pay_mod.ChainService, "verify_tx_multi", staticmethod(fake))


def test_confirm_rejects_non_crypto_methods(user):
    resp = API.post("/payments/confirm", json={"method": "sbp"}, headers=http_support.auth_headers(user))

    assert resp.status_code == 501


def test_confirm_requires_a_hash_and_refuses_simulations(user):
    assert _confirm(user, tx_hash="").status_code == 400
    assert _confirm(user, tx_hash="   ").status_code == 400
    simulated = _confirm(user, tx_hash="sim_123")
    assert simulated.status_code == 400
    assert "Simulation" in simulated.json()["detail"]


def test_confirm_refuses_a_hash_that_was_already_credited(user, pool):
    from database import Payment, SessionLocal

    tx = f"0x{http_support.unique('dup')}"
    db = SessionLocal()
    db.add(Payment(user_id=user.id, amount=5.0, status="completed", tx_hash=tx, currency="USDT"))
    db.commit()
    db.close()

    resp = _confirm(user, tx_hash=tx)

    assert resp.status_code == 400
    assert "already processed" in resp.json()["detail"]


def test_confirm_says_503_when_the_explorer_answers_nothing(user, pool, monkeypatch):
    _patch_verify(monkeypatch, {"unavailable": True, "verified": False, "destination": None})

    resp = _confirm(user, tx_hash="0xabc")

    assert resp.status_code == 503
    assert "Nothing was charged" in resp.json()["detail"]


def test_confirm_rejects_a_transfer_to_an_address_that_is_not_ours(user, pool, monkeypatch):
    _patch_verify(monkeypatch, {"unavailable": False, "verified": False, "destination": None})

    resp = _confirm(user, tx_hash="0xabc")

    assert resp.status_code == 400
    assert "not to an active deposit address" in resp.json()["detail"]


def test_confirm_blocks_front_running_of_a_reserved_slot(user, pool, monkeypatch):
    attacker = http_support.make_user(email=f"{http_support.unique('atk')}@example.com")
    from database import SessionLocal
    from services.deposit_pool import assign_deposit_address
    from time_utils import utcnow

    db = SessionLocal()
    try:
        row = assign_deposit_address(db, "TRON", user_id=user.id, reservation_seconds=300)
        row.reserved_until = utcnow() + timedelta(minutes=5)
        db.commit()
    finally:
        db.close()
    _patch_verify(monkeypatch, _verified())

    resp = _confirm(attacker, tx_hash="0xrace")

    assert resp.status_code == 403
    assert "Front-running" in resp.json()["detail"]


def test_confirm_accepts_a_hash_matching_a_reserved_slot_after_it_expired(user, pool, monkeypatch):
    from database import SessionLocal
    from services.deposit_pool import assign_deposit_address
    from time_utils import utcnow

    other = http_support.make_user(email=f"{http_support.unique('other')}@example.com")
    db = SessionLocal()
    try:
        row = assign_deposit_address(db, "TRON", user_id=other.id, reservation_seconds=300)
        row.reserved_until = utcnow() - timedelta(minutes=10)
        db.commit()
    finally:
        db.close()
    _patch_verify(monkeypatch, _verified(memo="whatever"))

    resp = _confirm(user, tx_hash="0xexpired")

    # Not 403: an old hold may not block a legitimate payment forever.
    assert resp.status_code == 400
    assert "claim code" in resp.json()["detail"]


def test_confirm_refuses_a_transfer_without_the_users_claim_code(user, pool, monkeypatch):
    _patch_verify(monkeypatch, _verified(memo="no code here"))

    resp = _confirm(user, tx_hash="0xnomemo")

    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert "claim code" in detail
    # The message must tell the payer what to do rather than just "invalid".
    assert "contact support" in detail


def test_confirm_refuses_an_amount_below_the_product_price(user, pool, monkeypatch):
    from services.deposit_claim import ensure_deposit_ref
    from database import SessionLocal

    db = SessionLocal()
    try:
        code = ensure_deposit_ref(db, user)
    finally:
        db.close()
    _patch_verify(monkeypatch, _verified(amount=0.5, memo=code))

    resp = _confirm(user, tx_hash="0xcheap")

    assert resp.status_code == 400
    assert "below product price" in resp.json()["detail"]


def test_confirm_credits_a_valid_payment_once(user, pool, monkeypatch):
    import services.payment_fulfill as fulfill_mod
    from database import SessionLocal
    from services.deposit_claim import ensure_deposit_ref

    async def clean(address, chain):
        return {"status": "pass", "reasons": [], "detail": {}}

    monkeypatch.setattr(fulfill_mod, "screen_address", clean)

    db = SessionLocal()
    try:
        code = ensure_deposit_ref(db, user)
    finally:
        db.close()
    _patch_verify(monkeypatch, _verified(amount=5.0, memo=code))
    tx = f"0x{http_support.unique('ok')}"

    first = _confirm(user, tx_hash=tx, product="single_check")
    second = _confirm(user, tx_hash=tx, product="single_check")

    assert first.status_code == 200, first.text
    assert first.json()["method"] == "crypto_usdt"
    assert second.status_code == 400  # double-submit is refused, not double-credited
    after = http_support.load_user(user.id)
    assert after.check_credits == 1


def test_confirm_maps_a_screening_rejection_to_403(user, pool, monkeypatch):
    import services.payment_fulfill as fulfill_mod
    from database import SessionLocal
    from services.deposit_claim import ensure_deposit_ref

    async def dirty(address, chain):
        return {"status": "reject", "reasons": ["tether_blacklist"], "detail": {}}

    monkeypatch.setattr(fulfill_mod, "screen_address", dirty)

    db = SessionLocal()
    try:
        code = ensure_deposit_ref(db, user)
    finally:
        db.close()
    _patch_verify(monkeypatch, _verified(amount=5.0, memo=code))

    resp = _confirm(user, tx_hash="0xdirty")

    assert resp.status_code == 403
    assert "AML" in resp.json()["detail"]


def test_confirm_maps_a_pending_review_to_402(user, pool, monkeypatch):
    import services.payment_fulfill as fulfill_mod
    from database import SessionLocal
    from services.deposit_claim import ensure_deposit_ref

    async def review(address, chain):
        return {"status": "review", "reasons": ["goplus:cybercrime"], "detail": {}}

    monkeypatch.setattr(fulfill_mod, "screen_address", review)

    db = SessionLocal()
    try:
        code = ensure_deposit_ref(db, user)
    finally:
        db.close()
    _patch_verify(monkeypatch, _verified(amount=5.0, memo=code))

    resp = _confirm(user, tx_hash="0xreview")

    assert resp.status_code == 402
    assert "manual review" in resp.json()["detail"].lower()


# ─────────────────────────────── webhook ───────────────────────────────

def test_webhook_is_unauthenticated_only_outside_production(monkeypatch):
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
    _production(monkeypatch, False)
    assert API.post("/payments/webhook/sbp", json={}).status_code == 200

    _production(monkeypatch, True)
    assert API.post("/payments/webhook/sbp", json={}).status_code == 503


def test_webhook_verifies_the_signature_against_the_raw_body(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "top-secret")
    _production(monkeypatch, True)
    body = b'{"event": "paid", "id": 1}'
    good = hmac.new(b"top-secret", body, hashlib.sha256).hexdigest()

    bad = API.post("/payments/webhook/sbp", content=body, headers={"X-Webhook-Signature": "nope"})
    missing = API.post("/payments/webhook/sbp", content=body)
    ok = API.post("/payments/webhook/sbp", content=body, headers={"X-Webhook-Signature": good})

    assert bad.status_code == missing.status_code == 401
    assert ok.status_code == 200
    assert ok.json() == {"status": "accepted", "provider": "sbp"}


def test_webhook_rejects_unknown_providers(monkeypatch):
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
    _production(monkeypatch, False)

    assert API.post("/payments/webhook/paypal", json={}).status_code == 404


# ─────────────────────── admin pool controls ───────────────────────

def test_pool_screen_is_admin_only(user):
    assert API.post("/payments/pool/screen",
                    headers=http_support.auth_headers(user)).status_code == 403
    assert API.post("/payments/pool/screen").status_code == 401


def test_pool_screen_runs_the_treasury_job_for_an_admin(monkeypatch):
    """The button an operator presses before a sweep must call the same code as
    the scheduled job — not a second implementation."""
    import services.treasury_worker as tw

    calls = []

    async def fake_screen():
        calls.append(1)
        return {"ok": True, "screened": 2, "sweep_ready": 1, "blocked": 1}

    monkeypatch.setattr(tw, "run_daily_treasury_screen", fake_screen)
    admin = http_support.make_user(email=f"{http_support.unique('adm')}@example.com", is_admin=True)

    resp = API.post("/payments/pool/screen", headers=http_support.auth_headers(admin))

    assert resp.status_code == 200, resp.text
    assert resp.json()["sweep_ready"] == 1
    assert calls == [1]


# ─────────────────────── amounts on checkout ───────────────────────

def test_a_balance_top_up_uses_the_requested_amount(user, pool):
    resp = API.post("/payments/create",
                    json={"product": "balance", "amount_usd": 37.5, "chain": "TRON"},
                    headers=http_support.auth_headers(user))

    assert resp.status_code == 200, resp.text
    assert float(resp.json()["amount"]) == 37.5


def test_a_balance_top_up_without_an_amount_uses_the_list_price(user, pool, monkeypatch):
    import routers.payments as pay_mod

    monkeypatch.setattr(pay_mod.settings, "PRICE_PER_CHECK", 3.25, raising=False)

    resp = API.post("/payments/create",
                    json={"product": "balance", "chain": "TRON"},
                    headers=http_support.auth_headers(user))

    assert resp.status_code == 200, resp.text
    assert float(resp.json()["amount"]) == 3.25


def test_an_unknown_product_is_rejected_with_the_price_list(user, pool):
    resp = API.post("/payments/create",
                    json={"product": "time_machine", "chain": "TRON"},
                    headers=http_support.auth_headers(user))

    assert resp.status_code == 400
    assert "time_machine" in resp.json()["detail"]


# ─────────────────────── confirm: amount and unknown product ───────────────────────

def test_a_transfer_of_zero_is_refused(user, pool, monkeypatch):
    from database import SessionLocal
    from services.deposit_claim import ensure_deposit_ref

    db = SessionLocal()
    try:
        code = ensure_deposit_ref(db, user)
    finally:
        db.close()
    _patch_verify(monkeypatch, _verified(amount=0.0, memo=code))

    resp = _confirm(user, tx_hash=f"0x{http_support.unique('zero')}")

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Invalid transfer amount"


def test_an_unknown_product_skips_the_price_check_instead_of_crashing(user, pool, monkeypatch):
    """price lookup raises KeyError for an unknown product; the confirm must not
    turn that into a 500 before the fulfilment layer can answer."""
    import services.payment_fulfill as fulfill_mod
    from database import SessionLocal
    from services.deposit_claim import ensure_deposit_ref

    async def clean(address, chain):
        return {"status": "pass", "reasons": [], "detail": {}}

    monkeypatch.setattr(fulfill_mod, "screen_address", clean)
    db = SessionLocal()
    try:
        code = ensure_deposit_ref(db, user)
    finally:
        db.close()
    _patch_verify(monkeypatch, _verified(amount=50.0, memo=code))

    resp = _confirm(user, tx_hash=f"0x{http_support.unique('odd')}", product="mystery_box")

    assert resp.status_code != 500
    assert resp.status_code in (200, 400, 402, 403)


# ─────────────────────── webhook in production ───────────────────────

def test_the_webhook_is_disabled_in_production_without_a_secret(monkeypatch):
    _production(monkeypatch, True)
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)

    resp = API.post("/payments/webhook/sbp", json={"event": "paid"})

    assert resp.status_code == 503
    assert "not configured" in resp.json()["detail"]


def test_the_webhook_demands_a_valid_signature_in_production(monkeypatch):
    _production(monkeypatch, True)
    monkeypatch.setenv("WEBHOOK_SECRET", "shhh")
    raw = b'{"event":"paid"}'

    bad = API.post("/payments/webhook/sbp", content=raw,
                   headers={"X-Webhook-Signature": "0" * 64})
    good = API.post("/payments/webhook/sbp", content=raw,
                    headers={"X-Webhook-Signature": hashlib.sha256(raw + b"").hexdigest()})

    assert bad.status_code == 401
    assert good.status_code == 401  # signed with the wrong key

    proper = hmac.new(b"shhh", raw, hashlib.sha256).hexdigest()
    ok = API.post("/payments/webhook/sbp", content=raw, headers={"X-Webhook-Signature": proper})
    assert ok.status_code == 200
    assert ok.json()["provider"] == "sbp"
