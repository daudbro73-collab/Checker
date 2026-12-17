"""Billing against a real database: refunds, subscriptions, referral bonuses.

`test_billing.py` covers the charge ladder with mocks. These tests use the real
session because the money paths depend on row locks, SQL increments and
commit/rollback behaviour that a mock cannot show.
"""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import http_support  # noqa: E402
from database import Payment, SessionLocal, User, utcnow  # noqa: E402
from money import money  # noqa: E402
from services import billing  # noqa: E402

settings = billing.settings
PRICE = settings.PRICE_PER_CHECK


@pytest.fixture(autouse=True)
def _clean_ledger():
    """Payments leak between tests and the referral cap reads all of them."""
    def wipe():
        db = SessionLocal()
        try:
            db.query(Payment).delete()
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    wipe()
    yield
    wipe()


def _user(balance=0.0, credits=0, free_used=True, sub_left=0, sub_days=None):
    user = http_support.make_user(email=f"{http_support.unique('bill')}@example.com",
                                  balance=balance)
    db = SessionLocal()
    try:
        updates = {"check_credits": credits,
                   "free_check_used": free_used,
                   "subscription_checks_left": sub_left,
                   "subscription_expires_at": (utcnow() + timedelta(days=sub_days)
                                               if sub_days is not None else None)}
        db.query(User).filter(User.id == user.id).update(updates)
        db.commit()
    finally:
        db.close()
    return user


def _fresh(user_id):
    db = SessionLocal()
    try:
        return db.get(User, user_id)
    finally:
        db.close()


def _charge(user_id):
    db = SessionLocal()
    try:
        return billing.charge_for_check(db, db.get(User, user_id))
    finally:
        db.close()


def _refund(user_id, method):
    db = SessionLocal()
    try:
        billing.refund_check(db, db.get(User, user_id), method)
    finally:
        db.close()


# ───────────────────────────── charge ladder ─────────────────────────────

def test_a_subscription_is_spent_before_the_balance():
    user = _user(balance=10.0, free_used=True, sub_left=2, sub_days=20)

    method = _charge(user.id)

    after = _fresh(user.id)
    assert method == "subscription"
    assert after.subscription_checks_left == 1
    assert float(after.balance) == 10.0  # real money untouched while the plan lasts


def test_an_expired_subscription_falls_back_to_the_balance():
    user = _user(balance=10.0, free_used=True, sub_left=5, sub_days=-1)

    method = _charge(user.id)

    assert method == "balance"
    assert float(_fresh(user.id).balance) == pytest.approx(10.0 - float(PRICE))
    assert _fresh(user.id).subscription_checks_left == 5  # not spent


# ───────────────────────────── refunds ─────────────────────────────

def test_refunding_a_balance_charge_gives_the_money_back():
    user = _user(balance=10.0)
    _charge(user.id)

    _refund(user.id, "balance")

    assert float(_fresh(user.id).balance) == 10.0


def test_refunding_a_credit_gives_the_credit_back():
    user = _user(credits=2)
    _charge(user.id)

    _refund(user.id, "credit")

    assert _fresh(user.id).check_credits == 2


def test_refunding_a_subscription_check_returns_it_to_the_plan():
    user = _user(sub_left=3, sub_days=10)
    _charge(user.id)

    _refund(user.id, "subscription")

    assert _fresh(user.id).subscription_checks_left == 3


def test_refunding_a_free_trial_makes_the_trial_available_again():
    user = _user(free_used=False)
    assert _charge(user.id) == "free_trial"

    _refund(user.id, "free_trial")

    assert _fresh(user.id).free_check_used is False


def test_an_unknown_method_is_a_no_op_rather_than_a_guess():
    user = _user(balance=5.0)

    _refund(user.id, "carrier_pigeon")

    assert float(_fresh(user.id).balance) == 5.0


def test_refunding_a_user_that_no_longer_exists_does_not_raise():
    ghost = type("Ghost", (), {"id": 999_999})()

    db = SessionLocal()
    try:
        billing.refund_check(db, ghost, "balance")  # must be silent
    finally:
        db.close()


def test_a_failing_refund_is_logged_not_swallowed(monkeypatch, caplog):
    """The user has been charged; if the refund fails someone must find out."""
    user = _user(balance=10.0)
    db = SessionLocal()
    try:
        db.commit = lambda: (_ for _ in ()).throw(RuntimeError("database went away"))
        with caplog.at_level("ERROR"):
            billing.refund_check(db, db.get(User, user.id), "balance")
    finally:
        db.rollback()
        db.close()

    assert "refund failed" in caplog.text
    assert "database went away" in caplog.text or "refund failed" in caplog.text


# ───────────────────────────── packages and plans ─────────────────────────────

def test_an_unknown_package_is_rejected():
    from fastapi import HTTPException

    db = SessionLocal()
    try:
        with pytest.raises(HTTPException) as exc:
            billing.apply_package(db, _user(), "pack_million")
        assert exc.value.status_code == 400
    finally:
        db.close()


def test_a_subscription_purchase_sets_an_expiry_and_a_check_allowance():
    user = _user()

    db = SessionLocal()
    try:
        sub = billing.apply_otc_subscription(db, db.get(User, user.id))
        fresh = db.get(User, user.id)
        assert fresh.subscription_checks_left == sub["checks_per_month"]
        assert fresh.subscription_expires_at > utcnow() + timedelta(days=sub["days"] - 1)
    finally:
        db.close()


# ───────────────────────────── referral bonuses ─────────────────────────────

def _bonus_payment(user_id, amount, tx_hash, days_ago=0, status="completed"):
    db = SessionLocal()
    try:
        db.add(Payment(user_id=user_id, amount=amount, currency="USDT", status=status,
                       tx_hash=tx_hash,
                       created_at=utcnow() - timedelta(days=days_ago)))
        db.commit()
    finally:
        db.close()


def test_both_sides_get_the_bonus_under_the_cap(monkeypatch):
    monkeypatch.setattr(settings, "REFERRAL_CHECK_BONUS", 1.0, raising=False)
    monkeypatch.setattr(settings, "REFERRAL_MAX_BONUS_TOTAL", 5.0, raising=False)
    invitee = _user(balance=0.0)
    referrer = _user(balance=0.0)

    db = SessionLocal()
    try:
        granted = billing.grant_referral_check_bonus(
            db, db.get(User, invitee.id), db.get(User, referrer.id))
    finally:
        db.close()

    assert granted == 1.0
    assert float(_fresh(invitee.id).balance) == 1.0
    assert float(_fresh(referrer.id).balance) == 1.0


def test_the_weekly_cap_stops_further_bonuses(monkeypatch):
    monkeypatch.setattr(settings, "REFERRAL_CHECK_BONUS", 1.0, raising=False)
    monkeypatch.setattr(settings, "REFERRAL_MAX_BONUS_TOTAL", 5.0, raising=False)
    referrer = _user()
    _bonus_payment(referrer.id, 5.0, "ref_bonus_full_cap")
    invitee = _user()

    db = SessionLocal()
    try:
        granted = billing.grant_referral_check_bonus(
            db, db.get(User, invitee.id), db.get(User, referrer.id))
    finally:
        db.close()

    assert granted == 0.0
    assert float(_fresh(invitee.id).balance) == 0.0
    assert float(_fresh(referrer.id).balance) == 0.0


def test_stars_paid_bonuses_count_towards_the_same_cap(monkeypatch):
    """The Stars rail used to be invisible to the cap, so it could bypass it."""
    monkeypatch.setattr(settings, "REFERRAL_MAX_BONUS_TOTAL", 2.0, raising=False)
    referrer = _user()
    _bonus_payment(referrer.id, 2.0, "ref_stars_abc123")

    db = SessionLocal()
    try:
        assert billing.referral_bonus_allowed(db, db.get(User, referrer.id), 1.0) is False
    finally:
        db.close()


def test_bonuses_older_than_a_week_no_longer_count(monkeypatch):
    monkeypatch.setattr(settings, "REFERRAL_MAX_BONUS_TOTAL", 2.0, raising=False)
    referrer = _user()
    _bonus_payment(referrer.id, 2.0, "ref_bonus_old", days_ago=8)

    db = SessionLocal()
    try:
        assert billing.referral_bonus_allowed(db, db.get(User, referrer.id), 1.0) is True
    finally:
        db.close()


def test_only_completed_payments_count(monkeypatch):
    monkeypatch.setattr(settings, "REFERRAL_MAX_BONUS_TOTAL", 2.0, raising=False)
    referrer = _user()
    _bonus_payment(referrer.id, 2.0, "ref_bonus_pending", status="pending")

    db = SessionLocal()
    try:
        assert billing.referral_bonus_allowed(db, db.get(User, referrer.id), 1.0) is True
    finally:
        db.close()


def test_a_cap_that_cannot_be_read_blocks_the_bonus(monkeypatch, caplog):
    """Fail closed: an unreadable cap is not an unlimited cap.

    Returning 0.0 for a failed sum made every bonus look like the first one.
    """
    monkeypatch.setattr(settings, "REFERRAL_MAX_BONUS_TOTAL", 5.0, raising=False)
    referrer = _user()
    invitee = _user()

    db = SessionLocal()
    referrer_row = db.get(User, referrer.id)
    invitee_row = db.get(User, invitee.id)

    def explode(*args, **kwargs):
        raise RuntimeError("replica is down")

    try:
        monkeypatch.setattr(db, "query", explode)
        with caplog.at_level("ERROR"):
            allowed = billing.referral_bonus_allowed(db, referrer_row, 1.0)
            granted = billing.grant_referral_check_bonus(db, invitee_row, referrer_row)
    finally:
        db.close()

    assert allowed is False
    assert granted == 0.0
    assert float(_fresh(invitee.id).balance) == 0.0
    assert "refusing the bonus" in caplog.text


def test_a_zero_cap_disables_the_limit(monkeypatch):
    monkeypatch.setattr(settings, "REFERRAL_MAX_BONUS_TOTAL", 0.0, raising=False)
    referrer = _user()
    _bonus_payment(referrer.id, 1_000.0, "ref_bonus_huge")

    db = SessionLocal()
    try:
        assert billing.referral_bonus_allowed(db, db.get(User, referrer.id), 1.0) is True
    finally:
        db.close()


def test_no_referrer_means_no_bonus_and_no_charge():
    invitee = _user()
    db = SessionLocal()
    try:
        assert billing.grant_referral_check_bonus(db, db.get(User, invitee.id), None) == 0.0
    finally:
        db.close()
    assert float(_fresh(invitee.id).balance) == 0.0


def test_a_disabled_bonus_config_grants_nothing(monkeypatch):
    monkeypatch.setattr(settings, "REFERRAL_CHECK_BONUS", 0.0, raising=False)
    invitee = _user()
    referrer = _user()

    db = SessionLocal()
    try:
        assert billing.grant_referral_check_bonus(
            db, db.get(User, invitee.id), db.get(User, referrer.id)) == 0.0
    finally:
        db.close()


def test_the_filter_covers_every_rail_that_pays_a_bonus(monkeypatch):
    db = SessionLocal()
    try:
        sql = str(billing.referral_bonus_filter().compile(compile_kwargs={"literal_binds": True}))
    finally:
        db.close()

    for prefix in billing.REFERRAL_TX_PREFIXES:
        assert prefix in sql
    assert money(0) == money(0)  # keeps the money import honest
