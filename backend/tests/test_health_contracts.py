"""What "healthy" means, and who is allowed to decide it.

Three things read these contracts: `docker-compose` healthchecks, the
`depends_on: service_healthy` conditions, and whatever monitoring sits on top.
/health returning 200 with a dead database once caused the bot and worker to
start against it, so the semantics are pinned here.
"""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import healthcheck_bot  # noqa: E402
import healthcheck_worker  # noqa: E402
import main  # noqa: E402
from database import ListSnapshot, SessionLocal  # noqa: E402
from time_utils import utcnow  # noqa: E402


def _snapshot(source: str, hours_ago: float) -> None:
    db = SessionLocal()
    try:
        db.add(ListSnapshot(source=source, version="v", synced_at=utcnow() - timedelta(hours=hours_ago)))
        db.commit()
    finally:
        db.close()


def _drop_snapshots(*sources: str) -> None:
    db = SessionLocal()
    try:
        db.query(ListSnapshot).filter(ListSnapshot.source.in_(list(sources))).delete(
            synchronize_session=False)
        db.commit()
    finally:
        db.close()


@pytest.fixture
def clean_lists():
    _drop_snapshots("health_fresh", "health_stale", "health_ancient")
    yield
    _drop_snapshots("health_fresh", "health_stale", "health_ancient")


def test_healthy_service_answers_200():
    response = TestClient(main.app).get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["checks"]["database"] == "ok"
    assert body["checks"]["redis"] in ("ok", "fallback_memory")
    assert body["chains"] == sorted(body["chains"])


def test_lists_synced_today_are_not_flagged(clean_lists):
    _snapshot("health_fresh", hours_ago=2)

    body = TestClient(main.app).get("/health").json()

    assert body["checks"]["lists_stale"] is False
    assert body["status"] == "ok"


def test_lists_older_than_two_days_are_flagged_but_serving(clean_lists):
    _snapshot("health_stale", hours_ago=72)

    response = TestClient(main.app).get("/health")

    assert response.status_code == 200
    assert response.json()["checks"]["lists_stale"] is True


def test_week_old_lists_mark_the_service_degraded(clean_lists):
    _snapshot("health_ancient", hours_ago=24 * 8)

    response = TestClient(main.app).get("/health")

    # Still 200: sanctions data being stale is a warning, not a dead service.
    assert response.status_code == 200
    assert response.json()["status"] == "degraded"


def test_never_synced_lists_are_reported_as_such():
    # "Never synced" means the table is empty, so every row has to go — other
    # files leave snapshots behind, and dropping only this file's own rows made
    # the test fail when these two files ran without the rest of the suite.
    db = SessionLocal()
    try:
        db.query(ListSnapshot).delete(synchronize_session=False)
        db.commit()
        assert db.query(ListSnapshot).count() == 0
    finally:
        db.close()

    body = TestClient(main.app).get("/health").json()

    assert body["checks"]["lists"] == "never_synced"


def test_a_dead_database_is_a_503_without_leaking_the_cause(monkeypatch):
    class Broken:
        def __init__(self):
            raise RuntimeError("unable to open database file: /var/lib/postgresql/secret.sock")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    import database

    monkeypatch.setattr(database, "SessionLocal", Broken)

    response = TestClient(main.app).get("/health")

    assert response.status_code == 503
    body = response.json()
    assert body["detail"]["checks"]["database"] == "error"
    assert "secret.sock" not in response.text
    assert "unable to open" not in response.text


def test_redis_fallback_is_reported_not_hidden(monkeypatch):
    """Redis is optional by design; the report must still say it is missing."""
    monkeypatch.setattr(main, "redis_ping", lambda: False)

    response = TestClient(main.app).get("/health")

    assert response.status_code == 200
    assert response.json()["checks"]["redis"] == "fallback_memory"


# ─────────────────────────── container healthcheck scripts ───────────────────────────

def _heartbeat(monkeypatch, module, value):
    monkeypatch.setattr(module, "cache_get", lambda key: value)


@pytest.mark.parametrize("module", [healthcheck_worker, healthcheck_bot])
class TestHeartbeatScripts:
    def test_fresh_heartbeat_exits_zero(self, module, monkeypatch, capsys):
        _heartbeat(monkeypatch, module, utcnow().isoformat())

        assert module.main() == 0
        assert "ok" in capsys.readouterr().out

    def test_silence_beyond_the_limit_fails(self, module, monkeypatch):
        stale = (utcnow() - timedelta(seconds=module.MAX_SILENCE_SECONDS + 30)).isoformat()
        _heartbeat(monkeypatch, module, stale)

        assert module.main() == 1

    def test_missing_heartbeat_fails(self, module, monkeypatch):
        _heartbeat(monkeypatch, module, None)
        assert module.main() == 1

    def test_unreadable_heartbeat_fails(self, module, monkeypatch):
        _heartbeat(monkeypatch, module, "not-a-timestamp")
        assert module.main() == 1

    def test_naive_timestamp_is_treated_as_utc(self, module, monkeypatch):
        naive = utcnow().replace(tzinfo=None).isoformat()
        _heartbeat(monkeypatch, module, naive)
        assert module.main() == 0

    def test_the_limit_matches_the_documented_five_minutes(self, module):
        assert module.MAX_SILENCE_SECONDS == 300
