"""
Admin router — operational endpoints that were missing for production.

Without these, two real-money flows had no exit path:
  * payments parked in `pending_review` (AML screening verdict REVIEW) were
    never credited or rejected — user funds stuck indefinitely;
  * disputes were written to the DB but nobody could ever read them.

All endpoints require an authenticated `is_admin` user.
"""
import logging
from datetime import datetime
from typing import Optional

from time_utils import iso_utc, utcnow

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from config import get_settings
from database import CheckHistory, Dispute, Payment, User
from dependencies import get_current_user, get_db
from rate_limit import limiter
from services.payment_fulfill import resolve_pending_review
from services.redis_client import get_redis

router = APIRouter(prefix="/admin", tags=["admin"])
settings = get_settings()
logger = logging.getLogger("admin")


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Admin only")
    return current_user


class ReviewDecision(BaseModel):
    approve: bool
    note: str = ""


class DisputeStatusUpdate(BaseModel):
    status: str  # open | reviewing | resolved
    note: Optional[str] = None  # why it was resolved; stored in the audit trail


# ── Overview ────────────────────────────────────────────────────────────────

@router.get("/stats")
def admin_stats(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """At-a-glance operational counters for the admin dashboard."""
    pending_reviews = db.query(Payment).filter(Payment.status == "pending_review").count()
    open_disputes = db.query(Dispute).filter(Dispute.status.in_(["open", "reviewing"])).count()
    completed_payments = db.query(Payment).filter(Payment.status == "completed").count()
    total_users = db.query(User).count()
    total_checks = db.query(CheckHistory).count()

    # Money is stored as Float, so a SQL SUM of real amounts comes back as
    # 0.37000000000000005. Round at the boundary where it becomes user-visible.
    #
    # Stars payments are stored with currency XTR and amount in stars; summing
    # them together with USD made the dashboard report 50x the real revenue
    # (500 stars showed up as $500 instead of $10).
    usd_revenue = round(float(db.query(func.coalesce(func.sum(Payment.amount), 0.0)).filter(
        Payment.status == "completed",
        Payment.currency != "XTR",
        ~Payment.tx_hash.like("ref_%"),
        ~Payment.tx_hash.like("api_key_%"),
    ).scalar() or 0), 4)
    stars_sold = round(float(db.query(func.coalesce(func.sum(Payment.amount), 0.0)).filter(
        Payment.status == "completed",
        Payment.currency == "XTR",
        ~Payment.tx_hash.like("ref_%"),
    ).scalar() or 0), 4)

    from services.payments.stars import stars_to_usd

    return {
        "users": total_users,
        "checks": total_checks,
        "completed_payments": completed_payments,
        "revenue_usd": round(float(usd_revenue), 2),
        "revenue_stars": round(float(stars_sold), 2),
        "revenue_stars_usd": stars_to_usd(stars_sold),
        "revenue_total_usd": round(float(usd_revenue) + stars_to_usd(stars_sold), 2),
        "pending_reviews": pending_reviews,
        "open_disputes": open_disputes,
        "redis": "ok" if get_redis() else "fallback_memory",
    }


@router.get("/health/worker")
def worker_health(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Is the background worker alive? Reads the heartbeat written by worker.py."""
    from services.redis_client import cache_get

    raw = cache_get("worker:heartbeat")
    if not raw:
        return {"alive": False, "reason": "no heartbeat recorded"}
    try:
        last = datetime.fromisoformat(raw)
        age = (utcnow() - last.replace(tzinfo=None)).total_seconds()
    except (TypeError, ValueError):
        return {"alive": False, "reason": f"unreadable heartbeat {raw!r}"}
    return {"alive": age <= 300, "last_heartbeat": raw, "age_seconds": int(age)}


# ── Pending payment review ──────────────────────────────────────────────────

@router.get("/payments/pending")
def list_pending_payments(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
    # Defaults to the review queue, but an audit trail is only useful if it can
    # be read back: pass status=completed|rejected to see decided payments with
    # who decided them, when and why.
    status: Optional[str] = Query("pending_review", pattern="^(pending_review|completed|rejected|pending)$"),
    limit: int = Query(50, ge=1, le=200),
):
    rows = (
        db.query(Payment)
        .filter(Payment.status == status)
        .order_by(Payment.created_at.asc())
        .limit(limit)
        .all()
    )
    return {
        "count": len(rows),
        "payments": [
            {
                "id": p.id,
                "user_id": p.user_id,
                "amount": p.amount,
                "currency": p.currency,
                "product": p.product,
                "chain_tx": p.tx_hash,
                "sender_address": p.sender_address,
                "screening_status": p.screening_status,
                "screening_detail": (p.screening_detail or "")[:2000],
                "reviewed_by": p.reviewed_by,
                "reviewed_at": iso_utc(p.reviewed_at),
                "review_note": p.review_note,
                "created_at": iso_utc(p.created_at),
            }
            for p in rows
        ],
    }


@router.post("/payments/{payment_id}/review")
@limiter.limit("60/minute")
async def review_payment(
    request: Request,
    payment_id: int,
    body: ReviewDecision,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Approve (credit the user) or reject a payment parked by AML screening."""
    payment = db.query(Payment).filter(Payment.id == payment_id).first()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")
    if payment.status != "pending_review":
        raise HTTPException(
            status_code=409,
            detail=f"Payment is '{payment.status}', only pending_review can be reviewed",
        )
    try:
        result = resolve_pending_review(
            db,
            payment=payment,
            approve=body.approve,
            admin_note=body.note[:500],
            admin_id=current_user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    result["reviewed_by"] = current_user.id
    logger.warning(
        "admin payment decision payment_id=%s approve=%s admin_id=%s user_id=%s amount=%s credits=%s",
        payment.id, body.approve, current_user.id, payment.user_id,
        payment.amount, result.get("credits_added"),
    )
    return result


# ── Disputes ────────────────────────────────────────────────────────────────

@router.get("/disputes")
def list_disputes(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
    status: Optional[str] = Query(None, pattern="^(open|reviewing|resolved)$"),
    limit: int = Query(50, ge=1, le=200),
):
    q = db.query(Dispute)
    if status:
        q = q.filter(Dispute.status == status)
    rows = q.order_by(Dispute.created_at.asc()).limit(limit).all()
    return {
        "count": len(rows),
        "disputes": [
            {
                "id": d.id,
                "user_id": d.user_id,
                "check_id": d.check_id,
                "address": d.address,
                "chain": d.chain,
                "message": d.message,
                "status": d.status,
                "resolved_by": d.resolved_by,
                "resolved_at": iso_utc(d.resolved_at),
                "resolution_note": d.resolution_note,
                "created_at": iso_utc(d.created_at),
            }
            for d in rows
        ],
    }


@router.patch("/disputes/{dispute_id}")
def update_dispute_status(
    dispute_id: int,
    body: DisputeStatusUpdate,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    d = db.query(Dispute).filter(Dispute.id == dispute_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Dispute not found")
    if body.status not in ("open", "reviewing", "resolved"):
        raise HTTPException(status_code=400, detail="Invalid status")
    d.status = body.status
    if body.status == "resolved":
        d.resolved_by = current_user.id
        d.resolved_at = utcnow()
    if body.note:
        d.resolution_note = body.note[:2000]
    db.add(d)
    db.commit()
    logger.warning(
        "admin dispute update dispute_id=%s status=%s admin_id=%s",
        d.id, d.status, current_user.id,
    )
    return {
        "id": d.id,
        "status": d.status,
        "resolved_by": d.resolved_by,
        "resolved_at": iso_utc(d.resolved_at),
        "resolution_note": d.resolution_note,
    }


# ── Users ───────────────────────────────────────────────────────────────────

@router.get("/users")
def list_users(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
    query: Optional[str] = Query(None, max_length=120),
    limit: int = Query(50, ge=1, le=200),
):
    q = db.query(User)
    if query:
        like = f"%{query.strip()}%"
        q = q.filter((User.email.ilike(like)) | (User.username.ilike(like)))
    rows = q.order_by(User.created_at.desc()).limit(limit).all()
    return {
        "count": len(rows),
        "users": [
            {
                "id": u.id,
                "email": u.email,
                "username": u.username,
                "telegram_id": u.telegram_id,
                "balance": u.balance,
                "check_credits": u.check_credits,
                "is_admin": bool(u.is_admin),
                "is_active": bool(u.is_active),
                "created_at": u.created_at.isoformat() if u.created_at else None,
            }
            for u in rows
        ],
    }
