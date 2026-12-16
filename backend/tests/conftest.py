"""Test bootstrap.

Schema is created the same way as in production — through Alembic — so the
tests exercise the real migration chain (and would catch drift between models
and migrations).
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]

if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


@pytest.fixture(scope="session", autouse=True)
def _schema():
    """Run `alembic upgrade head` once per test session."""
    db_url = os.getenv("DATABASE_URL", "sqlite:///./_test.db")
    env = {**os.environ, "DATABASE_URL": db_url}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(BACKEND),
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.exit(
            f"alembic upgrade head failed:\n{result.stdout}\n{result.stderr}",
            returncode=1,
        )

    # Alembic creates the schema but leaves the data alone, and several tests
    # create users with fixed e-mails. Without this, the second run against the
    # same database fails with "duplicate key value violates unique constraint
    # ix_users_email" — on SQLite and PostgreSQL alike. Truncating here keeps
    # the session fixture intact and makes repeated runs reproducible instead
    # of depending on which database file happens to be lying around.
    from sqlalchemy import inspect, text

    from database import engine

    with engine.begin() as conn:
        tables = [t for t in inspect(conn).get_table_names() if t != "alembic_version"]
        if tables:
            quoted = ", ".join(f'"{t}"' for t in tables)
            if db_url.startswith("sqlite"):
                # SQLite has no multi-table DELETE; PostgreSQL's TRUNCATE does,
                # which is why the two engines need different statements here.
                for table in tables:
                    conn.execute(text(f'DELETE FROM "{table}"'))
            else:
                conn.execute(text(f"TRUNCATE {quoted} RESTART IDENTITY CASCADE"))

    # Rate-limit counters live in Redis now, where they outlive the process and
    # the database reset. A second run — or a CI retry — would inherit the
    # previous run's buckets and start returning 429 on endpoints the suite
    # deliberately hammers. Clear them here for the same reason the tables are
    # cleared. Deliberately not FLUSHDB: quota counters, caches and heartbeats
    # share this database and other tests depend on them.
    try:
        from services.redis_client import get_redis

        client = get_redis()
        if client:
            for pattern in ("LIMITS:*", "LIMITER:*"):
                keys = list(client.scan_iter(match=pattern, count=500))
                if keys:
                    client.delete(*keys)
    except Exception:
        pass

    yield
