"""Shared payment verification + screening + balance credit."""
from __future__ import annotations

from typing import Optional

from sqlalchemy import Numeric, cast, func
from sqlalchemy.orm import Session

from config import get_settings
from database import Payment, User
from services.billing import apply_package
from services.deposit_pool import find_deposit_by_address, is_active_pool_address, quarantine_address
from services.deposit_screening import REJECT, REVIEW, screen_address, screening_to_json
from time_utils import utcnow

settings = get_settings()

# Columns that hold currency; kept at 4 decimal places (see _increment_user).
MONEY_COLUMNS = {"balance"}


def _increment_user(db: Session, user_id: int, column: str, delta: float) -> None:
    """Add `delta` to a user column in a single UPDATE.

    Doing this as read-modify-write in Python loses increments when two requests
    load the row before either commits (verified: two parallel pack_10 credits
    produced 10 checks instead of 20). The arithmetic stays in the database.

    Money columns are rounded to 4 decimals in the same statement. Stored as
    Float, three consecutive SQL credits of 0.1/0.2/0.07 leave
    0.37000000000000005 in the row; SQL rounding keeps the value clean without
    pulling it back into Python (which would reintroduce the race).

    The explicit cast is not cosmetic: ROUND(double precision, integer) does
    not exist in PostgreSQL, so `round(expr, 4)` on a Float column raises
    "function round(double precision, integer) does not exist". SQLite accepts
    it, which is why the SQLite-only test run never caught it. Casting to
    NUMERIC first makes the rounding exact and works on both engines.
    """
    col = getattr(User, column)
    expr = func.coalesce(col, 0) + delta
    if column in MONEY_COLUMNS:
        expr = func.round(cast(expr, Numeric(18, 6)), 4)
    db.query(User).filter(User.id == user_id).update(
        {col: expr}, synchronize_session=False
    )
    db.flush()


def _within_referral_cap(db: Session, referrer: User, candidate: float) -> bool:
    """Rolling 7-day cap on total referral bonuses paid to one referrer."""
    from datetime import timedelta
    from sqlalchemy import func

    cap = settings.REFERRAL_MAX_BONUS_TOTAL
    if cap <= 0:
        return False
    since = utcnow() - timedelta(days=7)
    try:
        total = db.query(func.coalesce(func.sum(Payment.amount), 0.0)).filter(
            Payment.user_id == referrer.id,
            Payment.status == "completed",
            Payment.tx_hash.like("ref_bonus_%"),
            Payment.created_at >= since,
        ).scalar()
    except Exception:
        total = 0.0
    return float(total or 0.0) + candidate <= cap


async def verify_and_fulfill_crypto_payment(
    db: Session,
    *,
    current_user: User,
    chain: str,
    tx_hash: str,
    expected_dest: str,
    product: str,
    verification: dict,
) -> dict:
    """
    1) Validate tx landed on an active pool address
    2) Screen sender (OFAC + Tether + GoPlus hard flags)
    3) Credit user or quarantine deposit address
    """
    amount = float(verification.get("amount") or 0)
    currency = verification.get("currency") or "USDT"
    sender = (verification.get("sender") or "").strip()

    deposit = find_deposit_by_address(db, chain, expected_dest)
    if deposit and deposit.status != "active":
        raise PaymentRejected(
            "Deposit address is not accepting payments",
            quarantine=False,
        )
    if not deposit and not is_active_pool_address(db, chain, expected_dest):
        # Legacy single address not in pool table yet
        pass

    screen = await screen_address(sender, chain)
    screening_status = screen["status"]

    if screening_status == REJECT:
        if deposit:
            quarantine_address(
                db,
                deposit,
                reason=f"payment_sender_reject:{','.join(screen.get('reasons', []))}",
            )
        raise PaymentRejected(
            "Payment rejected: sender failed AML screening. Support will review.",
            quarantine=bool(deposit),
            screening=screen,
        )

    if screening_status == REVIEW:
        db.add(Payment(
            user_id=current_user.id,
            amount=amount,
            currency=currency,
            status="pending_review",
            tx_hash=tx_hash,
            product=product,
            deposit_address_id=deposit.id if deposit else None,
            sender_address=sender,
            screening_status=REVIEW,
            screening_detail=screening_to_json(screen),
        ))
        db.commit()
        raise PaymentRejected(
            "Payment held for manual review. Balance not credited yet.",
            quarantine=False,
            screening=screen,
            pending_review=True,
        )

    previous_completed = db.query(Payment).filter(
        Payment.user_id == current_user.id,
        Payment.status == "completed",
        ~Payment.tx_hash.like("ref_%"),
    ).count()

    payment = Payment(
        user_id=current_user.id,
        amount=amount,
        currency=currency,
        status="completed",
        tx_hash=tx_hash,
        product=product,
        deposit_address_id=deposit.id if deposit else None,
        sender_address=sender,
        screening_status="pass",
        screening_detail=screening_to_json(screen),
    )
    db.add(payment)

    credits_added = 0
    if product in settings.PACKAGES:
        apply_package(db, current_user, product)
        credits_added = settings.PACKAGES[product]["checks"]
    elif product == "single_check":
        current_user.check_credits = (current_user.check_credits or 0) + 1
        credits_added = 1
        db.add(current_user)
    else:
        current_user.balance = round((current_user.balance or 0) + amount, 4)
        db.add(current_user)

    referrer_bonus = 0.0
    if current_user.referrer_id:
        referrer = db.query(User).filter(User.id == current_user.referrer_id).first()
        if referrer:
            # Revenue share on every top-up, but only for real (verified) payments
            # and capped per rolling week to stop referral farming.
            candidate = round(amount * settings.REFERRER_BONUS_RATE, 2)
            if candidate > 0 and _within_referral_cap(db, referrer, candidate):
                referrer_bonus = candidate
                referrer.balance = round((referrer.balance or 0) + referrer_bonus, 4)
                db.add(referrer)
                db.add(Payment(
                    user_id=referrer.id,
                    amount=referrer_bonus,
                    currency="USD",
                    status="completed",
                    tx_hash=f"ref_bonus_{tx_hash}",
                    product="referral",
                ))
        if previous_completed == 0 and settings.REFERRED_USER_FIRST_TOPUP_BONUS > 0:
            welcome = round(settings.REFERRED_USER_FIRST_TOPUP_BONUS, 2)
            current_user.balance = round((current_user.balance or 0) + welcome, 4)
            db.add(Payment(
                user_id=current_user.id,
                amount=welcome,
                currency="USD",
                status="completed",
                tx_hash=f"ref_welcome_{tx_hash}",
                product="referral",
            ))
            # One-time referral check bonus, granted at first paid top-up only
            if referrer and _within_referral_cap(db, referrer, settings.REFERRAL_CHECK_BONUS):
                from services.billing import grant_referral_check_bonus
                grant_referral_check_bonus(db, current_user, referrer)

    db.commit()
    return {
        "status": "completed",
        "amount": amount,
        "currency": currency,
        "product": product,
        "credits_added": credits_added,
        "new_balance": current_user.balance,
        "check_credits": current_user.check_credits or 0,
        "referrer_bonus": referrer_bonus,
        "screening": "pass",
        "deposit_address": expected_dest,
        "sender": sender,
    }


def resolve_pending_review(
    db: Session,
    *,
    payment: Payment,
    approve: bool,
    admin_note: str = "",
    admin_id: Optional[int] = None,
) -> dict:
    """
    Manual decision for a payment that screening parked in `pending_review`.

    Before this existed, a REVIEW verdict left the user's crypto payment with no
    way to be credited or rejected — the funds were stuck forever.

    approve=True  -> mark completed and credit the user exactly as auto-fulfill would
    approve=False -> mark rejected (funds stay in the deposit address for manual return)

    Idempotent: calling twice on an already-processed payment returns its state.
    """
    from services.billing import apply_package

    if payment.status not in ("pending_review", "completed", "rejected"):
        raise ValueError(f"Payment in unexpected state: {payment.status}")

    if payment.status == "pending_review":
        if approve:
            user = db.query(User).filter(User.id == payment.user_id).first()
            if not user:
                raise ValueError("Payment user no longer exists")

            product = payment.product or "balance"
            amount = float(payment.amount or 0)

            if product in settings.PACKAGES:
                apply_package(db, user, product)
                credits_added = settings.PACKAGES[product]["checks"]
            elif product == "single_check":
                # Atomic in SQL: read-modify-write lost concurrent increments.
                _increment_user(db, user.id, "check_credits", 1)
                credits_added = 1
            else:
                _increment_user(db, user.id, "balance", amount)
                credits_added = 0

            payment.status = "completed"
            payment.screening_status = "manual_approved"
            note = f"manual_approve_by_admin: {admin_note}".strip()
        else:
            payment.status = "rejected"
            payment.screening_status = "manual_rejected"
            credits_added = 0
            note = f"manual_reject_by_admin: {admin_note}".strip()

        detail = payment.screening_detail or ""
        payment.screening_detail = (detail + "\n" + note).strip()[:4000]
        # Durable audit trail: who decided, when, and the verbatim rationale.
        payment.reviewed_by = admin_id
        payment.reviewed_at = utcnow()
        payment.review_note = (admin_note or "")[:2000] or ("approved" if approve else "rejected")
        db.add(payment)
        db.commit()
    else:
        credits_added = 0

    return {
        "payment_id": payment.id,
        "status": payment.status,
        "credits_added": credits_added,
        "user_id": payment.user_id,
        "amount": payment.amount,
    }


class PaymentRejected(Exception):
    def __init__(self, message: str, *, quarantine: bool = False, screening=None, pending_review: bool = False):
        super().__init__(message)
        self.quarantine = quarantine
        self.screening = screening
        self.pending_review = pending_review
