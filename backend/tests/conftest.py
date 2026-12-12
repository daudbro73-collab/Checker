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
    yield
