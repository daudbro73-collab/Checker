"""Shared helpers for the HTTP-level router tests.

Every test gets its own e-mail/telegram id so the session-wide database reset
does not have to be re-run, and rate-limit buckets are cleared between tests:
`/auth/register` allows 5 attempts per hour per IP, which a test file would
otherwise burn in its first three cases.
"""
from __future__ import annotations

import uuid

from fastapi.testclient import TestClient


def client() -> TestClient:
    """TestClient that returns 500 instead of re-raising, like production."""
    import main

    return TestClient(main.app, raise_server_exceptions=False)


def unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def reset_limits() -> None:
    from rate_limit import limiter

    limiter.reset()


def make_user(*, email: str | None = None, password: str = "password123",
              is_admin: bool = False, balance: float = 0.0, **fields):
    from database import SessionLocal, User
    from services.auth import get_password_hash

    db = SessionLocal()
    try:
        user = User(
            email=email or f"{unique('http')}@example.com",
            hashed_password=get_password_hash(password),
            balance=balance,
            check_credits=0,
            is_admin=is_admin,
            is_active=True,
            **fields,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user
    finally:
        db.close()


def auth_headers(user) -> dict:
    from services.auth import create_access_token

    return {"Authorization": f"Bearer {create_access_token({'sub': str(user.id)})}"}


def load_user(user_id: int):
    from database import SessionLocal, User

    db = SessionLocal()
    try:
        return db.query(User).filter(User.id == user_id).first()
    finally:
        db.close()
