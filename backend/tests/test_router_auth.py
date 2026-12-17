"""HTTP contract of /auth: what a client actually sees.

Register, login, profile and the Telegram WebApp handshake were at 52%. The
interesting parts are not the happy path but what a bad password, a duplicate
e-mail and a forged init_data get back.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import random
import sys
import time
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import http_support  # noqa: E402

API = http_support.client()

# Freshness matters: init_data older than 48h is refused, so the signature
# tests build "now" instead of a fixed timestamp.
NOW = lambda: int(time.time())  # noqa: E731


def tg_id() -> int:
    return random.randint(100_000_000, 999_999_999)


@pytest.fixture(autouse=True)
def _limits():
    http_support.reset_limits()


def _register(email: str, password: str = "password123", **extra):
    return API.post("/auth/register", json={"email": email, "password": password, **extra})


def _login(email: str, password: str):
    return API.post("/auth/token", json={"email": email, "password": password})


# ─────────────────────────────── register ───────────────────────────────

def test_register_returns_a_working_token_and_the_signup_bonus():
    email = f"{http_support.unique('reg')}@example.com"

    resp = _register(email)

    assert resp.status_code == 200
    assert resp.json()["token_type"] == "bearer"
    me = API.get("/auth/me", headers={"Authorization": f"Bearer {resp.json()['access_token']}"})
    assert me.status_code == 200
    body = me.json()
    assert body["email"] == email
    assert body["balance"] == pytest.approx(1.0)  # SIGNUP_BONUS
    assert body["referral_code"]
    assert body["check_credits"] == 0


def test_register_normalises_the_email_before_the_uniqueness_check():
    email = f"{http_support.unique('Case')}@Example.com"
    assert _register(email).status_code == 200

    duplicate = _register(f"  {email.lower()}  ")
    assert duplicate.status_code == 400
    assert "already registered" in duplicate.json()["detail"]

    # ...and the same normalised form is what login must be given.
    assert _login(email.upper(), "password123").status_code == 200


@pytest.mark.parametrize("password,reason", [
    ("short", "at least 8"),
    ("x" * 73, "72 bytes"),
    ("пароль-очень-длинный-" * 10, "72 bytes"),  # 240 bytes in UTF-8
])
def test_register_rejects_impossible_passwords_with_422_not_500(password, reason):
    """bcrypt refuses >72 bytes; the endpoint used to answer 500 for that."""
    resp = _register(f"{http_support.unique('pw')}@example.com", password)

    assert resp.status_code == 422
    assert reason in resp.text


def test_register_rejects_a_malformed_email():
    resp = _register("not-an-email")

    assert resp.status_code == 422


def test_register_accepts_a_seventy_two_byte_password():
    """The boundary itself must keep working — bcrypt hashes exactly 72 bytes."""
    resp = _register(f"{http_support.unique('edge')}@example.com", "x" * 72)

    assert resp.status_code == 200


def test_referral_code_links_the_new_user_to_its_owner():
    referrer = http_support.make_user(email=f"{http_support.unique('ref')}@example.com",
                                      referral_code=http_support.unique("code")[:8])

    resp = _register(f"{http_support.unique('invited')}@example.com",
                     referral_code=referrer.referral_code)

    assert resp.status_code == 200
    invited_id = int(_token_subject(resp.json()["access_token"]))
    invited = http_support.load_user(invited_id)
    assert invited.referrer_id == referrer.id


def test_unknown_referral_code_does_not_block_signup():
    resp = _register(f"{http_support.unique('orphan')}@example.com", referral_code="nosuchcode")

    assert resp.status_code == 200


def _token_subject(token: str) -> str:
    import jwt

    from services.auth import ALGORITHM, SECRET_KEY

    return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])["sub"]


# ─────────────────────────────── login ───────────────────────────────

def test_login_rejects_wrong_password_and_unknown_email_alike():
    user = http_support.make_user(email=f"{http_support.unique('login')}@example.com")

    wrong = _login(user.email, "wrong-password")
    unknown = _login(f"{http_support.unique('ghost')}@example.com", "password123")

    assert wrong.status_code == unknown.status_code == 401
    # Identical wording: the response must not tell an attacker which e-mails exist.
    assert wrong.json()["detail"] == unknown.json()["detail"]


def test_login_with_an_over_long_password_is_401_not_500():
    """Regression: bcrypt raised on >72 bytes and the endpoint answered 500."""
    user = http_support.make_user(email=f"{http_support.unique('long')}@example.com")

    resp = _login(user.email, "x" * 200)

    assert resp.status_code == 401


def test_login_with_a_user_that_has_no_password_hash_is_401():
    """Telegram-only accounts have no hash; they must not crash the comparison."""
    user = http_support.make_user(email=f"{http_support.unique('tg')}@example.com",
                                  telegram_id=tg_id())
    from database import SessionLocal, User

    db = SessionLocal()
    try:
        db.query(User).filter(User.id == user.id).update({"hashed_password": None})
        db.commit()
    finally:
        db.close()

    assert _login(user.email, "password123").status_code == 401


# ─────────────────────────────── profile ───────────────────────────────

def test_me_requires_a_token_and_rejects_a_forged_one():
    assert API.get("/auth/me").status_code == 401
    assert API.get("/auth/me", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_me_rounds_the_balance_and_counts_referrals():
    user = http_support.make_user(email=f"{http_support.unique('me')}@example.com",
                                  balance=0.30000000000000004)
    from database import Payment, SessionLocal

    invited = http_support.make_user(email=f"{http_support.unique('child')}@example.com",
                                     referrer_id=user.id)
    db = SessionLocal()
    db.add_all([
        Payment(user_id=user.id, amount=0.5, status="completed",
                tx_hash=f"ref_bonus_{http_support.unique('h')}", currency="USDT"),
        Payment(user_id=user.id, amount=9.0, status="pending",
                tx_hash=http_support.unique("pending"), currency="USDT"),
    ])
    db.commit()
    db.close()

    body = API.get("/auth/me", headers=http_support.auth_headers(user)).json()

    assert body["balance"] == pytest.approx(0.3)
    assert str(body["balance"]) == "0.3"
    assert body["referral_count"] == 1
    assert body["referral_earnings"] == pytest.approx(0.5)  # pending does not count
    assert body["is_admin"] is False
    assert invited.referrer_id == user.id


def test_me_marks_admins():
    admin = http_support.make_user(email=f"{http_support.unique('adm')}@example.com", is_admin=True)

    assert API.get("/auth/me", headers=http_support.auth_headers(admin)).json()["is_admin"] is True


def test_me_of_a_deleted_user_is_401():
    from database import SessionLocal, User

    user = http_support.make_user(email=f"{http_support.unique('gone')}@example.com")
    headers = http_support.auth_headers(user)
    db = SessionLocal()
    db.query(User).filter(User.id == user.id).delete()
    db.commit()
    db.close()

    assert API.get("/auth/me", headers=headers).status_code == 401


# ─────────────────────────────── telegram ───────────────────────────────

def _init_data(fields: dict, bot_token: str) -> str:
    """Sign a WebApp payload the way Telegram does."""
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    signature = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode({**fields, "hash": signature})


@pytest.fixture
def bot_token(monkeypatch):
    import routers.auth as auth_mod

    token = "123456:TEST-TOKEN-FOR-SIGNATURES"
    monkeypatch.setattr(auth_mod.settings, "BOT_TOKEN", token, raising=False)
    return token


def test_telegram_signature_creates_then_reuses_the_account(bot_token):
    account_id = tg_id()
    payload = _init_data(
        {"auth_date": str(NOW()), "user": json.dumps({"id": account_id, "username": "webuser"})},
        bot_token,
    )

    first = API.post("/auth/telegram", params={"init_data": payload})
    second = API.post("/auth/telegram", params={"init_data": payload})

    assert first.status_code == second.status_code == 200
    assert first.json()["access_token"]
    from database import SessionLocal, User

    db = SessionLocal()
    try:
        rows = db.query(User).filter(User.telegram_id == account_id).all()
        assert len(rows) == 1
        assert rows[0].username == "webuser"
        assert rows[0].referral_code
    finally:
        db.close()


def test_telegram_rejects_a_forged_signature(bot_token):
    account_id = tg_id()
    payload = _init_data({"auth_date": str(NOW()), "user": json.dumps({"id": account_id})}, bot_token)
    tampered = payload.replace(str(account_id), str(account_id + 1))

    resp = API.post("/auth/telegram", params={"init_data": tampered})

    assert resp.status_code == 403


def test_telegram_rejects_an_expired_auth_date(bot_token):
    payload = _init_data({"auth_date": "1600000000", "user": json.dumps({"id": 424242})}, bot_token)

    resp = API.post("/auth/telegram", params={"init_data": payload})

    assert resp.status_code == 403
    assert "expired" in resp.json()["detail"]


def test_telegram_payload_without_user_is_400(bot_token):
    payload = _init_data({"auth_date": str(NOW())}, bot_token)

    resp = API.post("/auth/telegram", params={"init_data": payload})

    assert resp.status_code == 400


def test_dev_bypass_is_closed_when_the_flag_is_off(monkeypatch):
    import routers.auth as auth_mod

    monkeypatch.setattr(auth_mod.settings, "ALLOW_DEV_TELEGRAM_AUTH", False, raising=False)

    resp = API.post("/auth/telegram", params={"init_data": "user=%7B%22id%22%3A+1%7D"})

    assert resp.status_code == 403


def test_dev_bypass_only_works_for_listed_telegram_ids(monkeypatch):
    import routers.auth as auth_mod

    monkeypatch.setattr(auth_mod.settings, "ALLOW_DEV_TELEGRAM_AUTH", True, raising=False)
    monkeypatch.setattr(auth_mod.settings, "BOT_TOKEN", "", raising=False)
    monkeypatch.setattr(auth_mod.settings, "ALLOWED_DEV_TELEGRAM_IDS", {"900001"}, raising=False)

    stranger = API.post("/auth/telegram", params={"init_data": 'user={"id": 555}'})
    allowed = API.post("/auth/telegram", params={"init_data": 'user={"id": 900001}'})

    assert stranger.status_code == 403
    assert allowed.status_code == 200
