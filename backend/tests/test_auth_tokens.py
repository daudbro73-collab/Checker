"""Access tokens after the move from python-jose to PyJWT.

The switch was made because python-jose 3.5.0 has an unfixed advisory and
drags in `ecdsa`, which has another one. HS256 tokens are byte-compatible
between the two libraries, so tokens already handed out must keep working —
these tests pin that, together with the rejections that must not regress.
"""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import jwt as pyjwt
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from database import SessionLocal, User  # noqa: E402
from services.auth import ALGORITHM, SECRET_KEY, create_access_token, get_password_hash  # noqa: E402
from time_utils import utcnow  # noqa: E402


def _make_user(db, email: str) -> User:
    user = User(
        email=email,
        hashed_password=get_password_hash("password123"),
        balance=0.0,
        check_credits=0,
        is_admin=False,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _user_id(email: str) -> int:
    db = SessionLocal()
    try:
        user = _make_user(db, email)
        return user.id
    finally:
        db.close()


def _me(token: str):
    return TestClient(main.app).get("/auth/me", headers={"Authorization": f"Bearer {token}"})


def test_token_minted_before_the_switch_still_authenticates():
    """A jose-style token is sub+exp with the same HMAC — it must still work."""
    user_id = _user_id("legacy-token@test.local")
    legacy = pyjwt.encode(
        {"sub": str(user_id), "exp": int((utcnow() + timedelta(minutes=30)).timestamp())},
        SECRET_KEY,
        algorithm=ALGORITHM,
    )

    assert _me(legacy).status_code == 200


def test_freshly_minted_token_authenticates():
    user_id = _user_id("fresh-token@test.local")
    assert _me(create_access_token({"sub": str(user_id)})).status_code == 200


def test_expired_token_is_rejected():
    user_id = _user_id("expired-token@test.local")
    expired = pyjwt.encode(
        {"sub": str(user_id), "exp": int((utcnow() - timedelta(minutes=5)).timestamp())},
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
    assert _me(expired).status_code == 401


def test_token_without_expiry_is_still_accepted():
    """No `exp` means no expiry to check: jose allowed this, so must PyJWT."""
    user_id = _user_id("no-expiry@test.local")
    no_exp = pyjwt.encode({"sub": str(user_id)}, SECRET_KEY, algorithm=ALGORITHM)
    assert _me(no_exp).status_code == 200


def test_token_signed_with_another_key_is_rejected():
    user_id = _user_id("wrong-key@test.local")
    forged = pyjwt.encode({"sub": str(user_id)}, "not-the-server-secret", algorithm=ALGORITHM)
    assert _me(forged).status_code == 401


def test_unsigned_token_is_rejected():
    """alg=none is the classic bypass; the decoder must insist on HS256."""
    user_id = _user_id("alg-none@test.local")
    unsigned = pyjwt.encode({"sub": str(user_id)}, key="", algorithm="none")
    assert _me(unsigned).status_code == 401


def test_garbage_token_is_rejected_not_a_500():
    assert _me("definitely.not.a.jwt").status_code == 401
