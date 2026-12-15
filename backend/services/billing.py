"""Billing helpers: charge after success, packages, subscriptions, referral caps."""
from datetime import timedelta
from typing import Optional
from time_utils import utcnow

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from config import get_settings
from money import add, subtract
from database import Payment, User

settings = get_settings()


def _subscription_active(user: User) -> bool:
    if not user.subscription_expires_at:
        return False
    return user.subscription_expires_at > utcnow() and (user.subscription_checks_left or 0) > 0


def can_afford_check(user: User) -> bool:
    if not getattr(user, "free_check_used", True):
        return True
    if (user.check_credits or 0) > 0:
        return True
    if _subscription_active(user):
        return True
    return (user.balance or 0) >= settings.PRICE_PER_CHECK


def charge_for_check(db: Session, user: User) -> str:
    """
    Deduct one check. Prefer free trial, package credits, then subscription, then balance.
    Returns billing method used.
    Must be called AFTER successful analysis.

    The deduction + commit happens atomically (row lock). If saving the check
    afterwards fails, call refund_check() with the returned method.

    ``populate_existing()`` is not optional. The caller passes the user that
    ``get_current_user`` already loaded into this session, so without it the
    identity map returns that same instance with its *original* attribute
    values: SELECT … FOR UPDATE blocks correctly, but the balance it acts on is
    the stale one read before the lock. Two requests that both saw a balance of
    1.00 then both deducted 1.00, both succeeded, and the user received two
    checks for one. Measured against PostgreSQL 16 before the fix: two charges
    from a balance of 1.00 left 0.000000 — the second debit was lost.
    """
    locked_user = (
        db.query(User)
        .filter(User.id == user.id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if not locked_user:
        raise HTTPException(status_code=404, detail="User not found")

    if not getattr(locked_user, "free_check_used", True):
        locked_user.free_check_used = True
        db.add(locked_user)
        db.commit()
        return "free_trial"

    if (locked_user.check_credits or 0) > 0:
        locked_user.check_credits -= 1
        db.add(locked_user)
        db.commit()
        return "credit"

    if _subscription_active(locked_user):
        locked_user.subscription_checks_left -= 1
        db.add(locked_user)
        db.commit()
        return "subscription"

    if (locked_user.balance or 0) < settings.PRICE_PER_CHECK:
        raise HTTPException(status_code=402, detail="Insufficient balance. Please top up.")

    locked_user.balance = subtract(locked_user.balance, settings.PRICE_PER_CHECK)
    db.add(locked_user)
    db.commit()
    return "balance"


def refund_check(db: Session, user: User, method: str) -> None:
    """Compensate a charge_for_check() that was not delivered to the user."""
    try:
        if method == "credit":
            user.check_credits = (user.check_credits or 0) + 1
        elif method == "subscription":
            user.subscription_checks_left = (user.subscription_checks_left or 0) + 1
        elif method == "balance":
            user.balance = add(user.balance, settings.PRICE_PER_CHECK)
        elif method == "free_trial":
            user.free_check_used = False
        else:
            return
        db.add(user)
        db.commit()
    except Exception:
        db.rollback()


def _referral_bonus_total(db: Session, referrer: User, days: int = 7) -> float:
    since = utcnow() - timedelta(days=days)
    try:
        total = db.query(func.coalesce(func.sum(Payment.amount), 0.0)).filter(
            Payment.user_id == referrer.id,
            Payment.status == "completed",
            Payment.tx_hash.like("ref_bonus_%"),
            Payment.created_at >= since,
        ).scalar()
        return float(total or 0.0)
    except Exception:
        return 0.0


def apply_package(db: Session, user: User, package_id: str):
    """Add a package's checks to a user.

    The increment is done in SQL (`SET check_credits = check_credits + N`) rather
    than read-modify-write in Python: two concurrent credits used to read the
    same starting value and the second write silently discarded the first.
    Reproduced: two parallel pack_10 credits left the user with 10 checks
    instead of 20.
    """
    pack = settings.PACKAGES.get(package_id)
    if not pack:
        raise HTTPException(status_code=400, detail="Unknown package")
    db.query(User).filter(User.id == user.id).update(
        {User.check_credits: func.coalesce(User.check_credits, 0) + pack["checks"]},
        synchronize_session=False,
    )
    db.commit()
    db.refresh(user)
    return pack


def apply_otc_subscription(db: Session, user: User):
    sub = settings.OTC_SUBSCRIPTION
    user.subscription_expires_at = utcnow() + timedelta(days=sub["days"])
    user.subscription_checks_left = sub["checks_per_month"]
    db.add(user)
    db.commit()
    return sub


def grant_referral_check_bonus(db: Session, user: User, referrer: Optional[User]):
    """
    Referral bonus for a *paid* first top-up only.

    Called from payment fulfillment (not from register) so throwaway signups
    cannot farm credits. Total bonus per referrer is capped per rolling week.
    """
    bonus = settings.REFERRAL_CHECK_BONUS
    if bonus <= 0 or not referrer:
        return 0.0

    cap = settings.REFERRAL_MAX_BONUS_TOTAL
    if cap > 0 and _referral_bonus_total(db, referrer) + bonus > cap:
        return 0.0

    user.balance = add(user.balance, bonus)
    referrer.balance = add(referrer.balance, bonus)
    db.add(referrer)
    db.add(user)
    db.commit()
    return bonus
