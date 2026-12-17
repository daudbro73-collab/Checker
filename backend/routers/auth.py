"""
Authentication router — login, register, Telegram OAuth.
Prefix: /auth
"""
import hashlib
import hmac
import json
import secrets
import urllib.parse
from typing import Optional
from time_utils import utcnow

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, field_validator
try:
    from pydantic.networks import import_email_validator
    import_email_validator()
    from pydantic import EmailStr
except Exception:
    EmailStr = str  # type: ignore
from sqlalchemy.orm import Session

from config import get_settings
from database import User
from rate_limit import limiter
from dependencies import get_db, get_current_user
from services.auth import (
    BCRYPT_MAX_BYTES,
    create_access_token,
    get_password_hash,
    password_too_long,
    verify_password,
)
from sqlalchemy import func
from database import Payment

router = APIRouter(prefix="/auth", tags=["auth"])
settings = get_settings()


# ── Pydantic schemas ────────────────────────────────────────────────────────

class UserCreate(BaseModel):
    email: EmailStr
    password: str
    referral_code: Optional[str] = None

    @field_validator("password")
    @classmethod
    def password_length(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        if password_too_long(v):
            # bcrypt refuses >72 bytes; without this the hash call raised and
            # the endpoint answered 500 to a perfectly ordinary long password.
            raise ValueError(f"Password must be at most {BCRYPT_MAX_BYTES} bytes in UTF-8")
        return v


class UserLogin(BaseModel):
    email: str
    password: str


class Token(BaseModel):
    access_token: str
    token_type: str


class UserOut(BaseModel):
    id: int
    email: Optional[str]
    balance: float
    check_credits: int = 0
    subscription_checks_left: int = 0
    referral_code: Optional[str]
    referral_count: int
    referral_earnings: float
    is_admin: bool = False


# ── Helpers ─────────────────────────────────────────────────────────────────

def _new_ref_code(db: Session) -> str:
    code = secrets.token_hex(4)
    while db.query(User).filter(User.referral_code == code).first():
        code = secrets.token_hex(4)
    return code


def _telegram_id_from_init_data(parsed: dict) -> Optional[int]:
    raw = parsed.get("user")
    if not raw:
        return None
    try:
        return int((json.loads(raw) or {}).get("id"))
    except Exception:
        return None


def _validate_telegram_init_data(init_data: str) -> dict:
    """
    Verify Telegram WebApp initData via HMAC-SHA256.

    Dev bypass (ALLOW_DEV_TELEGRAM_AUTH) is honoured ONLY for Telegram IDs listed
    in DEV_TELEGRAM_ID — otherwise anyone could sign in as a dev account with an
    arbitrary init_data payload when the flag is left on by mistake.
    """
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data or "", keep_blank_values=True))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid init_data format")

    def _dev_bypass(reason: str) -> dict:
        if not settings.ALLOW_DEV_TELEGRAM_AUTH:
            raise HTTPException(status_code=403, detail=reason)
        tg_id = _telegram_id_from_init_data(parsed)
        allowed = settings.ALLOWED_DEV_TELEGRAM_IDS
        if not tg_id or str(tg_id) not in allowed:
            raise HTTPException(
                status_code=403,
                detail="Dev Telegram auth is restricted to DEV_TELEGRAM_ID accounts",
            )
        parsed.setdefault("user", json.dumps({"id": tg_id, "username": "dev_user"}))
        return parsed

    if "hash" not in parsed:
        return _dev_bypass("Missing hash")

    received_hash = parsed.pop("hash")
    bot_token = settings.BOT_TOKEN
    if not bot_token:
        return _dev_bypass("BOT_TOKEN not configured")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed_hash, received_hash):
        return _dev_bypass("Invalid Telegram signature")

    # auth_date freshness (48h tolerance for device clock skew)
    try:
        auth_date = int(parsed.get("auth_date") or 0)
        if auth_date and (utcnow().timestamp() - auth_date) > 172800:
            raise HTTPException(status_code=403, detail="Telegram auth_date expired")
    except HTTPException:
        raise
    except Exception:
        pass

    return parsed


# ── Endpoints ────────────────────────────────────────────────────────────────

@router.post("/register", response_model=Token)
@limiter.limit(settings.RATE_LIMIT_REGISTER)
async def register(request: Request, user: UserCreate, db: Session = Depends(get_db)):
    email = (user.email or "").strip().lower()
    if not email or not user.password:
        raise HTTPException(status_code=400, detail="Email and password required")
    db_user = db.query(User).filter(User.email == email).first()
    if db_user:
        raise HTTPException(status_code=400, detail="Email already registered")

    referrer = None
    if user.referral_code:
        referrer = db.query(User).filter(User.referral_code == user.referral_code).first()

    new_user = User(
        email=email,
        hashed_password=get_password_hash(user.password),
        balance=settings.SIGNUP_BONUS,
        referral_code=_new_ref_code(db),
        referrer_id=referrer.id if referrer else None,
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    # Referral bonus is granted on the referred user's FIRST PAID top-up
    # (see services.payment_fulfill), not on signup — prevents credit farming.

    return {"access_token": create_access_token(data={"sub": str(new_user.id)}), "token_type": "bearer"}


@router.post("/token", response_model=Token)
@limiter.limit(settings.RATE_LIMIT_AUTH)
async def login(request: Request, user: UserLogin, db: Session = Depends(get_db)):
    email = (user.email or "").strip().lower()
    password = user.password or ""
    db_user = db.query(User).filter(User.email == email).first()
    if not db_user or not db_user.hashed_password:
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if not verify_password(password, db_user.hashed_password):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    return {"access_token": create_access_token(data={"sub": str(db_user.id)}), "token_type": "bearer"}


@router.post("/telegram")
@limiter.limit(settings.RATE_LIMIT_AUTH)
async def telegram_auth(
    request: Request,
    init_data: str,
    db: Session = Depends(get_db),
):
    parsed = _validate_telegram_init_data(init_data)
    user_data_str = parsed.get("user")
    if not user_data_str:
        raise HTTPException(status_code=400, detail="Missing user data")

    telegram_user = json.loads(user_data_str)
    telegram_id = telegram_user.get("id")
    username = telegram_user.get("username")
    if not telegram_id:
        raise HTTPException(status_code=400, detail="Invalid user data")

    user = db.query(User).filter(User.telegram_id == telegram_id).first()
    if not user:
        user = User(
            telegram_id=telegram_id,
            username=username,
            balance=settings.SIGNUP_BONUS,
            referral_code=_new_ref_code(db),
        )
        db.add(user)
        db.commit()
        db.refresh(user)

    token = create_access_token(data={"sub": str(user.id), "type": "telegram"})
    return {"access_token": token, "token_type": "bearer", "balance": user.balance}


@router.get("/me", response_model=UserOut)
def read_users_me(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    count = db.query(User).filter(User.referrer_id == current_user.id).count()
    from services.billing import referral_bonus_filter

    referral_earnings = round(float(db.query(func.coalesce(func.sum(Payment.amount), 0.0)).filter(
        Payment.user_id == current_user.id,
        Payment.status == "completed",
        referral_bonus_filter(),
    ).scalar() or 0), 4)
    return {
        "id": current_user.id,
        "email": current_user.email,
        # Stored as Float; round so the profile never shows 0.30000000000000004.
        "balance": round(float(current_user.balance or 0), 4),
        "check_credits": current_user.check_credits or 0,
        "subscription_checks_left": current_user.subscription_checks_left or 0,
        "referral_code": current_user.referral_code,
        "referral_count": count,
        "referral_earnings": float(referral_earnings or 0.0),
        "is_admin": bool(getattr(current_user, "is_admin", False)),
    }
