"""HTTP contract of the account router: history, legacy top-up, disputes, API keys.

`/auth/topup` is the legacy twin of `/payments/confirm`. It used to accept any
public transaction hash with no claim code, which let an authenticated user be
credited for a stranger's deposit; those gates are pinned here.
"""
from __future__ import annotations

import hashlib
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import http_support  # noqa: E402

API = http_support.client()

TRON_POOL = "T" + "p" * 33
SENDER = "T" + "s" * 33


@pytest.fixture(autouse=True)
def _limits():
    http_support.reset_limits()


@pytest.fixture
def user():
    return http_support.make_user(email=f"{http_support.unique('acc')}@example.com")


@pytest.fixture
def pool(monkeypatch):
    import routers.account as acc_mod
    from database import DepositAddress, SessionLocal

    monkeypatch.setattr(acc_mod.settings, "DEPOSIT_POOL_TRON", TRON_POOL, raising=False)
    monkeypatch.setattr(acc_mod.settings, "PAYMENT_ADDRESS_TRON", TRON_POOL, raising=False)

    db = SessionLocal()
    try:
        db.query(DepositAddress).update({
            "reserved_by_user_id": None, "reserved_until": None, "last_assigned_at": None,
            "status": "standby", "slot": None, "quarantine_reason": None, "quarantined_at": None,
        })
        db.commit()
    finally:
        db.close()
    return TRON_POOL


def _auth(user):
    return http_support.auth_headers(user)


def _patch_verify(monkeypatch, **overrides):
    import routers.account as acc_mod

    result = {"verified": True, "amount": 5.0, "memo": "", "destination": TRON_POOL,
              "sender": SENDER, "unavailable": False}
    result.update(overrides)

    async def fake(chain, tx_hash, dest):
        return result

    monkeypatch.setattr(acc_mod.ChainService, "verify_tx", staticmethod(fake))


def _patch_screening(monkeypatch, status="pass", reasons=()):
    import services.payment_fulfill as fulfill_mod

    async def fake(address, chain):
        return {"status": status, "reasons": list(reasons), "detail": {}}

    monkeypatch.setattr(fulfill_mod, "screen_address", fake)


def _code(user):
    from database import SessionLocal
    from services.deposit_claim import ensure_deposit_ref

    db = SessionLocal()
    try:
        return ensure_deposit_ref(db, user)
    finally:
        db.close()


def _topup(user, **body):
    payload = {"tx_hash": "0xtx", "chain": "TRON", "product": "balance", **body}
    return API.post("/auth/topup", json=payload, headers=_auth(user))


# ─────────────────────────────── history ───────────────────────────────

def test_history_returns_only_the_callers_records(user):
    other = http_support.make_user(email=f"{http_support.unique('other')}@example.com")
    from database import CheckHistory, Payment, SessionLocal

    db = SessionLocal()
    db.add_all([
        Payment(user_id=user.id, amount=5.0, status="completed",
                tx_hash=http_support.unique("mine"), currency="USDT"),
        Payment(user_id=other.id, amount=9.0, status="completed",
                tx_hash=http_support.unique("theirs"), currency="USDT"),
        CheckHistory(user_id=user.id, address="T" + "a" * 33, chain="TRON", risk_score=10),
    ])
    db.commit()
    db.close()

    body = API.get("/auth/history", headers=_auth(user)).json()

    assert len(body["payments"]) == 1
    assert body["payments"][0]["amount"] == 5.0
    assert len(body["checks"]) == 1


def test_history_requires_authentication():
    assert API.get("/auth/history").status_code == 401


def test_payment_config_is_public_and_lists_the_transfer_targets(pool):
    body = API.get("/auth/payment/config").json()

    assert body["addresses"]["TRON"] == TRON_POOL
    assert "TRON" in body["chains"]
    assert body["preferred_method"] == "crypto_usdt"
    assert body["price_per_check"] > 0
    assert any(m["id"] == "crypto_usdt" for m in body["methods"])


# ─────────────────────────────── legacy top-up ───────────────────────────────

def test_topup_validates_the_hash(user, pool):
    assert _topup(user, tx_hash="").status_code == 400
    assert _topup(user, tx_hash="   ").status_code == 400
    simulated = _topup(user, tx_hash="sim_1")
    assert simulated.status_code == 400
    assert "Simulation" in simulated.json()["detail"]


def test_topup_refuses_an_already_credited_hash(user, pool):
    from database import Payment, SessionLocal

    tx = http_support.unique("used")
    db = SessionLocal()
    db.add(Payment(user_id=user.id, amount=1.0, status="completed", tx_hash=tx, currency="USDT"))
    db.commit()
    db.close()

    resp = _topup(user, tx_hash=tx)

    assert resp.status_code == 400
    assert "already processed" in resp.json()["detail"]


def test_topup_reports_an_unconfigured_pool(user, monkeypatch):
    import routers.account as acc_mod
    from database import DepositAddress, SessionLocal

    for chain in ("TRON", "ETH"):
        monkeypatch.setattr(acc_mod.settings, f"DEPOSIT_POOL_{chain}", "", raising=False)
        monkeypatch.setattr(acc_mod.settings, f"PAYMENT_ADDRESS_{chain}", "", raising=False)
    db = SessionLocal()
    db.query(DepositAddress).delete()
    db.commit()
    db.close()

    resp = _topup(user)

    assert resp.status_code == 503


def test_topup_distinguishes_an_unreachable_explorer_from_a_wrong_transfer(user, pool, monkeypatch):
    _patch_verify(monkeypatch, verified=False, unavailable=True, destination=None)
    unavailable = _topup(user, tx_hash="0xunknown")
    assert unavailable.status_code == 503

    _patch_verify(monkeypatch, verified=False, unavailable=False, destination=None)
    wrong = _topup(user, tx_hash="0xunknown")
    assert wrong.status_code == 400
    assert "not to active deposit address" in wrong.json()["detail"]


def test_topup_refuses_a_zero_amount(user, pool, monkeypatch):
    _patch_verify(monkeypatch, amount=0.0)

    assert _topup(user).status_code == 400


def test_topup_refuses_a_strangers_transaction_without_a_claim_code(user, pool, monkeypatch):
    """Regression: this path had no claim-code gate, so any public hash paid out."""
    _patch_verify(monkeypatch, amount=50.0, memo="")
    _patch_screening(monkeypatch)

    resp = _topup(user, tx_hash="stranger-deposit")

    assert resp.status_code == 400
    assert "claim code" in resp.json()["detail"]
    assert float(http_support.load_user(user.id).balance) == 0.0


def test_topup_blocks_front_running_of_a_reserved_slot(user, pool, monkeypatch):
    owner = http_support.make_user(email=f"{http_support.unique('owner')}@example.com")
    from database import SessionLocal
    from services.deposit_pool import assign_deposit_address
    from time_utils import utcnow

    db = SessionLocal()
    try:
        row = assign_deposit_address(db, "TRON", user_id=owner.id, reservation_seconds=300)
        row.reserved_until = utcnow() + timedelta(minutes=5)
        db.commit()
    finally:
        db.close()
    _patch_verify(monkeypatch, memo=_code(user))
    _patch_screening(monkeypatch)

    resp = _topup(user, tx_hash="0xrace")

    assert resp.status_code == 403
    assert "Front-running" in resp.json()["detail"]


def test_topup_credits_with_the_claim_code(user, pool, monkeypatch):
    _patch_verify(monkeypatch, amount=5.0, memo=f"Deposit {_code(user)}")
    _patch_screening(monkeypatch)

    resp = _topup(user, tx_hash=http_support.unique("good"))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "success"
    assert body["amount"] == pytest.approx(5.0)
    assert body["screening"] == "pass"
    assert float(http_support.load_user(user.id).balance) == pytest.approx(5.0)


def test_topup_rejects_a_package_paid_below_its_price(user, pool, monkeypatch):
    _patch_verify(monkeypatch, amount=0.5, memo=_code(user))
    _patch_screening(monkeypatch)

    resp = _topup(user, product="pack_10")

    assert resp.status_code == 400
    assert "below product price" in resp.json()["detail"]


def test_topup_maps_screening_verdicts(user, pool, monkeypatch):
    _patch_verify(monkeypatch, memo=_code(user))

    _patch_screening(monkeypatch, "reject", ["tether_blacklist"])
    rejected = _topup(user, tx_hash=http_support.unique("dirty"))
    assert rejected.status_code == 403

    # A REJECT quarantines the deposit address, and quarantine is permanent, so
    # the second case needs a live address again.
    from database import DepositAddress, SessionLocal

    db = SessionLocal()
    db.query(DepositAddress).update({"status": "standby", "slot": None,
                                     "quarantine_reason": None, "quarantined_at": None})
    db.commit()
    db.close()

    _patch_screening(monkeypatch, "review", ["goplus:cybercrime"])
    review = _topup(user, tx_hash=http_support.unique("hold"))
    assert review.status_code == 402


def test_buying_an_api_plan_returns_the_key_once(user, pool, monkeypatch):
    _patch_verify(monkeypatch, amount=50.0, memo=_code(user))
    _patch_screening(monkeypatch)

    resp = _topup(user, product="api_starter", tx_hash=http_support.unique("api"))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["api_key"].startswith("aml_")
    assert "not be shown again" in body["api_key_note"]

    from database import ApiKey, SessionLocal

    db = SessionLocal()
    try:
        key = db.query(ApiKey).filter(ApiKey.user_id == user.id).one()
        assert key.key_hash == hashlib.sha256(body["api_key"].encode()).hexdigest()
        assert key.key_prefix == body["api_key"][:10]
        assert key.plan == "api_starter"
        assert key.active is True
    finally:
        db.close()


# ─────────────────────────────── disputes ───────────────────────────────

def test_dispute_can_only_reference_your_own_check(user):
    other = http_support.make_user(email=f"{http_support.unique('own2')}@example.com")
    from database import CheckHistory, SessionLocal

    db = SessionLocal()
    mine = CheckHistory(user_id=user.id, address="T" + "a" * 33, chain="TRON", risk_score=5)
    theirs = CheckHistory(user_id=other.id, address="T" + "b" * 33, chain="TRON", risk_score=5)
    db.add_all([mine, theirs])
    db.commit()
    mine_id, theirs_id = mine.id, theirs.id
    db.close()

    assert API.post("/auth/dispute", json={"address": "T" + "a" * 33, "check_id": theirs_id,
                                           "message": "x"}, headers=_auth(user)).status_code == 404

    created = API.post("/auth/dispute", json={"address": "T" + "a" * 33, "check_id": mine_id,
                                              "message": "score seems wrong"},
                       headers=_auth(user))
    assert created.status_code == 200
    assert created.json()["status"] == "ok"


def test_dispute_message_is_truncated_to_the_column(user):
    from database import Dispute, SessionLocal

    resp = API.post("/auth/dispute", json={"address": "T" + "a" * 33, "chain": "tron",
                                           "message": "y" * 5000}, headers=_auth(user))
    assert resp.status_code == 200

    db = SessionLocal()
    try:
        row = db.query(Dispute).filter(Dispute.id == resp.json()["id"]).one()
        assert len(row.message) == 2000
        assert row.chain == "TRON"
        assert row.status == "open"
    finally:
        db.close()


def test_dispute_requires_authentication():
    assert API.post("/auth/dispute", json={"address": "x", "message": "y"}).status_code == 401


# ─────────────────────────────── API keys ───────────────────────────────

def test_api_key_purchase_rejects_unknown_plans(user):
    resp = API.post("/auth/api-keys", params={"plan": "api_platinum"}, headers=_auth(user))

    assert resp.status_code == 400


def test_api_key_purchase_needs_balance(user):
    resp = API.post("/auth/api-keys", params={"plan": "api_starter"}, headers=_auth(user))

    assert resp.status_code == 402


def test_api_key_purchase_charges_the_balance_and_records_it(user, monkeypatch):
    import routers.account as acc_mod
    from database import ApiKey, Payment, SessionLocal

    price = acc_mod.settings.API_PLANS["api_starter"]["price"]
    db = SessionLocal()
    db.query(type(user)).filter(type(user).id == user.id).update({"balance": price + 3.0})
    db.commit()
    db.close()

    resp = API.post("/auth/api-keys", params={"plan": "api_starter"}, headers=_auth(user))

    assert resp.status_code == 200, resp.text
    assert resp.json()["quota"] == acc_mod.settings.API_PLANS["api_starter"]["quota"]
    assert float(http_support.load_user(user.id).balance) == pytest.approx(3.0)
    db = SessionLocal()
    try:
        assert db.query(ApiKey).filter(ApiKey.user_id == user.id).count() == 1
        charge = db.query(Payment).filter(Payment.user_id == user.id).one()
        assert charge.tx_hash.startswith("api_key_")
        assert float(charge.amount) == pytest.approx(price)
    finally:
        db.close()
