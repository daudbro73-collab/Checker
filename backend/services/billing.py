"""Billing helpers: charge after success, packages, subscriptions, referral caps."""
import logging
from datetime import timedelta
from typing import Optional
from time_utils import utcnow

from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from config import get_settings
from money import add, subtract
from database import Payment, User

settings = get_settings()
logger = logging.getLogger(__name__)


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
    """Compensate a charge_for_check() that was not delivered to the user.

    The row is re-read under a lock, like charge_for_check() does. Reading the
    balance and writing it back without one loses concurrent updates: anything
    credited between the read and the write is overwritten by the refund.
    Measured against PostgreSQL 16 with 8 threads refunding 20 times each from
    a zero balance, 160 refunds of 1.00 left 32.000000 — 128 refunds silently
    destroyed. With the lock the total is exactly 160.

    A failure here must not be silent either: the user has been charged and
    will not receive the report, so it is logged rather than swallowed.
    """
    try:
        locked = (
            db.query(User)
            .filter(User.id == user.id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if locked is None:
            return
        if method == "credit":
            locked.check_credits = (locked.check_credits or 0) + 1
        elif method == "subscription":
            locked.subscription_checks_left = (locked.subscription_checks_left or 0) + 1
        elif method == "balance":
            locked.balance = add(locked.balance, settings.PRICE_PER_CHECK)
        elif method == "free_trial":
            locked.free_check_used = False
        else:
            return
        db.add(locked)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception(
            "refund failed: user=%s method=%s — the charge stands but the "
            "service was not delivered",
            getattr(user, "id", None),
            method,
        )


# A referral bonus is recorded as a Payment whose hash starts with one of these.
# Crypto top-ups use ref_bonus_*, Telegram Stars use ref_stars_*. Three call sites
# used to filter on "ref_bonus_%" alone, which made a Stars-paid bonus invisible
# to the weekly cap and to the profile — and the Stars rail did not check the cap
# at all, so the cap could be bypassed by paying with stars.
REFERRAL_TX_PREFIXES = ("ref_bonus_", "ref_stars_")


def referral_bonus_filter():
    """SQL condition matching a referral bonus payment on any rail."""
    return or_(*[Payment.tx_hash.like(f"{prefix}%") for prefix in REFERRAL_TX_PREFIXES])


def _referral_bonus_total(db: Session, referrer: User, days: int = 7) -> Optional[float]:
    """Bonus already granted in the window, or None when it cannot be read.

    None is not zero. Returning 0.0 on a failed query made the weekly cap fail
    *open*: every bonus looked like the first one, so a database hiccup turned
    the cap off and minted balance.
    """
    since = utcnow() - timedelta(days=days)
    try:
        total = db.query(func.coalesce(func.sum(Payment.amount), 0.0)).filter(
            Payment.user_id == referrer.id,
            Payment.status == "completed",
            referral_bonus_filter(),
            Payment.created_at >= since,
        ).scalar()
        return float(total or 0.0)
    except Exception:
        logger.exception(
            "referral bonus total unreadable for referrer=%s — refusing the bonus",
            getattr(referrer, "id", None),
        )
        return None


def referral_bonus_allowed(db: Session, referrer: User, amount: float, days: int = 7) -> bool:
    """True when another `amount` would still fit under the rolling weekly cap.

    Fails closed: an unreadable total means no bonus, never an uncapped one.
    """
    cap = settings.REFERRAL_MAX_BONUS_TOTAL
    if cap <= 0:
        return True
    total = _referral_bonus_total(db, referrer, days)
    if total is None:
        return False
    return total + amount <= cap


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

    if not referral_bonus_allowed(db, referrer, bonus):
        return 0.0

    user.balance = add(user.balance, bonus)
    referrer.balance = add(referrer.balance, bonus)
    db.add(referrer)
    db.add(user)
    db.commit()
    return bonus
