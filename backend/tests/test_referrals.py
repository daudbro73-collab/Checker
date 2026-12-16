"""Referral bonuses across both payment rails.

A bonus is recorded as a Payment with a magic tx_hash prefix: crypto uses
`ref_bonus_*`, Telegram Stars used `ref_stars_*`. Only the first prefix was ever
queried, so a Stars-paid bonus was invisible to the weekly cap (and the Stars
rail skipped the cap check entirely) and missing from the profile totals.
"""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import http_support  # noqa: E402
from database import Payment, SessionLocal  # noqa: E402
from services.billing import (  # noqa: E402
    REFERRAL_TX_PREFIXES,
    _referral_bonus_total,
    referral_bonus_allowed,
    referral_bonus_filter,
)
from services.payments.stars import (  # noqa: E402
    fulfill_stars_payment,
    stars_to_usd,
    usd_to_stars,
)
from sqlalchemy.dialects import postgresql  # noqa: E402
from time_utils import utcnow  # noqa: E402


@pytest.fixture
def referrer():
    return http_support.make_user(email=f"{http_support.unique('ref')}@example.com", balance=0.0)


def _bonus(db, user, amount, prefix="ref_bonus_", days_ago=0):
    row = Payment(
        user_id=user.id,
        amount=amount,
        currency="USD",
        status="completed",
        tx_hash=f"{prefix}{http_support.unique('b')}",
        product="referral",
        created_at=utcnow() - timedelta(days=days_ago),
    )
    db.add(row)
    db.commit()
    return row


# ─────────────────────────────── conversion ───────────────────────────────

@pytest.mark.parametrize("stars,usd", [(50, 1.0), (250, 5.0), (1, 0.02), (0, 0.0)])
def test_star_conversion(stars, usd):
    assert stars_to_usd(stars) == pytest.approx(usd)


def test_usd_to_stars_never_asks_for_less_than_one_star():
    assert usd_to_stars(1.0) == 50
    assert usd_to_stars(0.001) == 1
    assert usd_to_stars(0) == 1


# ─────────────────────────────── the filter ───────────────────────────────

def test_both_rails_are_counted(referrer):
    db = SessionLocal()
    try:
        _bonus(db, referrer, 1.0, prefix="ref_bonus_")
        _bonus(db, referrer, 2.0, prefix="ref_stars_")
        _bonus(db, referrer, 99.0, prefix="topup_")  # a real payment, not a bonus

        assert _referral_bonus_total(db, referrer) == pytest.approx(3.0)
        assert set(REFERRAL_TX_PREFIXES) == {"ref_bonus_", "ref_stars_"}
        compiled = referral_bonus_filter().compile(dialect=postgresql.dialect())
        assert set(compiled.params.values()) == {"ref_bonus_%", "ref_stars_%"}
    finally:
        db.close()


def test_only_the_last_seven_days_count(referrer):
    db = SessionLocal()
    try:
        _bonus(db, referrer, 1.0, days_ago=1)
        _bonus(db, referrer, 4.0, days_ago=8)  # outside the window

        assert _referral_bonus_total(db, referrer) == pytest.approx(1.0)
    finally:
        db.close()


# ─────────────────────────────── the cap ───────────────────────────────

def test_cap_accounts_for_stars_bonuses(monkeypatch, referrer):
    import services.billing as billing

    monkeypatch.setattr(billing.settings, "REFERRAL_MAX_BONUS_TOTAL", 5.0, raising=False)
    db = SessionLocal()
    try:
        _bonus(db, referrer, 4.5, prefix="ref_stars_")

        assert referral_bonus_allowed(db, referrer, 0.5) is True
        assert referral_bonus_allowed(db, referrer, 0.51) is False
    finally:
        db.close()


def test_a_zero_cap_disables_the_limit(monkeypatch, referrer):
    import services.billing as billing

    monkeypatch.setattr(billing.settings, "REFERRAL_MAX_BONUS_TOTAL", 0.0, raising=False)
    db = SessionLocal()
    try:
        assert referral_bonus_allowed(db, referrer, 1_000_000.0) is True
    finally:
        db.close()


def test_stars_fulfillment_withholds_the_bonus_once_the_cap_is_reached(monkeypatch, referrer):
    """The Stars rail used to pay the referral bonus with no cap check at all."""
    import services.payments.stars as stars_mod

    monkeypatch.setattr(stars_mod.settings, "REFERRAL_MAX_BONUS_TOTAL", 1.0, raising=False)
    invited = http_support.make_user(email=f"{http_support.unique('kid')}@example.com",
                                     referrer_id=referrer.id)
    db = SessionLocal()
    try:
        _bonus(db, referrer, 1.0, prefix="ref_bonus_")  # cap already spent on the crypto rail
        result = fulfill_stars_payment(
            db,
            user_id=invited.id,
            product="balance",
            stars_amount=500,
            telegram_charge_id=f"charge-{http_support.unique('cap')}",
        )
    finally:
        db.close()

    assert result["referrer_bonus"] == 0.0
    assert float(http_support.load_user(referrer.id).balance) == pytest.approx(0.0)


def test_stars_bonus_is_paid_when_the_cap_allows_it(monkeypatch, referrer):
    import services.payments.stars as stars_mod

    monkeypatch.setattr(stars_mod.settings, "REFERRAL_MAX_BONUS_TOTAL", 5.0, raising=False)
    invited = http_support.make_user(email=f"{http_support.unique('kid2')}@example.com",
                                     referrer_id=referrer.id)
    db = SessionLocal()
    try:
        result = fulfill_stars_payment(
            db,
            user_id=invited.id,
            product="balance",
            stars_amount=500,  # $10 -> 10% = $1
            telegram_charge_id=f"charge-{http_support.unique('pay')}",
        )
    finally:
        db.close()

    assert result["referrer_bonus"] == pytest.approx(1.0)
    assert float(http_support.load_user(referrer.id).balance) == pytest.approx(1.0)


# ─────────────────────────────── the profile ───────────────────────────────

def test_profile_shows_earnings_from_both_rails(referrer):
    db = SessionLocal()
    try:
        _bonus(db, referrer, 1.25, prefix="ref_bonus_")
        _bonus(db, referrer, 0.75, prefix="ref_stars_")
    finally:
        db.close()

    body = http_support.client().get("/auth/me", headers=http_support.auth_headers(referrer)).json()

    # Before the shared filter this reported 1.25 and hid the Stars bonus.
    assert body["referral_earnings"] == pytest.approx(2.0)


# ─────────────────────── idempotency of the Stars rail ───────────────────────

def test_replaying_a_stars_charge_id_changes_nothing(referrer):
    charge = f"charge-{http_support.unique('replay')}"
    db = SessionLocal()
    try:
        first = fulfill_stars_payment(db, user_id=referrer.id, product="single_check",
                                      stars_amount=50, telegram_charge_id=charge)
        second = fulfill_stars_payment(db, user_id=referrer.id, product="single_check",
                                       stars_amount=50, telegram_charge_id=charge)
    finally:
        db.close()

    assert first["status"] == "completed"
    assert second["status"] == "already_processed"
    assert http_support.load_user(referrer.id).check_credits == 1


def test_stars_fulfillment_refuses_an_unknown_user():
    db = SessionLocal()
    try:
        with pytest.raises(ValueError):
            fulfill_stars_payment(db, user_id=987654321, product="single_check",
                                  stars_amount=50,
                                  telegram_charge_id=f"charge-{http_support.unique('ghost')}")
    finally:
        db.close()
