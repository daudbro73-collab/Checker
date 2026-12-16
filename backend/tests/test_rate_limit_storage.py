"""Rate-limit storage.

The limiter used in-process counters, so a limit was really per worker: four
uvicorn workers turned "5/minute" into 20/minute, and every restart handed
clients a fresh allowance. These tests pin the two properties that matter —
counters are shared, and a Redis failure degrades instead of 500-ing.
"""
from __future__ import annotations

import logging
import socket
import sys
from pathlib import Path

import pytest
from limits import parse
from limits.strategies import FixedWindowRateLimiter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rate_limit import ResilientStorage  # noqa: E402
from services.redis_client import get_redis  # noqa: E402


def _dead_redis_uri() -> str:
    """A local port nothing listens on, so connecting fails fast."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()  # closed again: connects to it are refused, not hanging
    return f"redis://127.0.0.1:{port}/0"


def _redis_uri() -> str:
    from config import get_settings

    return get_settings().REDIS_URL


requires_redis = pytest.mark.skipif(
    get_redis() is None, reason="needs a running Redis"
)


@requires_redis
def test_counters_are_shared_between_processes():
    """Two storages stand in for two workers: the limit must be joint.

    With per-process memory each worker allows the full limit, so the effective
    allowance is multiplied by the worker count — the bug this replaced.
    """
    limit = parse("3/minute")
    key = f"shared-{id(object())}"
    first = FixedWindowRateLimiter(ResilientStorage(_redis_uri()))
    second = FixedWindowRateLimiter(ResilientStorage(_redis_uri()))

    assert [first.hit(limit, key) for _ in range(3)] == [True, True, True]
    assert second.hit(limit, key) is False, "the fourth request must be refused across processes"


def test_falls_back_to_memory_when_redis_is_unreachable():
    """Redis down must not mean no limit and must not mean an exception."""
    storage = ResilientStorage(_dead_redis_uri())
    limiter = FixedWindowRateLimiter(storage)
    limit = parse("3/minute")

    results = [limiter.hit(limit, "fallback") for _ in range(5)]

    assert results == [True, True, True, False, False]
    assert storage.degraded is True


def test_degradation_is_logged_once_not_per_request(caplog):
    """A Redis outage must not fill the log with one line per request."""
    storage = ResilientStorage(_dead_redis_uri(), retry_after=60)
    limiter = FixedWindowRateLimiter(storage)
    limit = parse("10/minute")

    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            limiter.hit(limit, "logged")

    warnings = [r for r in caplog.records if "Redis unavailable" in r.getMessage()]
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]


def test_recovers_after_redis_returns_and_skips_it_while_degraded(monkeypatch):
    """Redis is retried after the cooldown, and used again once it answers."""

    class FlakyPrimary:
        def __init__(self):
            self.calls = 0
            self.healthy = False
            self.store = {}

        def _maybe_fail(self):
            self.calls += 1
            if not self.healthy:
                raise ConnectionError("redis is down")

        def incr(self, key, expiry, amount=1):
            self._maybe_fail()
            self.store[key] = self.store.get(key, 0) + amount
            return self.store[key]

        def get(self, key):
            self._maybe_fail()
            return self.store.get(key, 0)

        def get_expiry(self, key):
            self._maybe_fail()
            return 60.0

        def clear(self, key):
            self.store.pop(key, None)

        def reset(self):
            self.store.clear()

    storage = ResilientStorage("redis://unused/0", retry_after=0.0)
    primary = FlakyPrimary()
    storage._primary = primary
    limiter = FixedWindowRateLimiter(storage)
    limit = parse("10/minute")

    assert limiter.hit(limit, "recover") is True
    assert storage.degraded is True
    calls_while_degraded = primary.calls

    # retry_after=0 means the next hit tries Redis again and succeeds.
    primary.healthy = True
    assert limiter.hit(limit, "recover") is True
    assert primary.calls > calls_while_degraded, "Redis must be retried, not abandoned"
    assert storage.degraded is False, "recovery must be noticed"


def test_cooldown_skips_redis_entirely_while_degraded():
    """During the cooldown the dead Redis is not contacted on every request."""

    class CountingPrimary:
        def __init__(self):
            self.calls = 0

        def _fail(self):
            self.calls += 1
            raise ConnectionError("down")

        def incr(self, key, expiry, amount=1):
            self._fail()

        def get(self, key):
            self._fail()

        def get_expiry(self, key):
            self._fail()

        def clear(self, key):
            self._fail()

        def reset(self):
            pass

    storage = ResilientStorage("redis://unused/0", retry_after=60)
    primary = CountingPrimary()
    storage._primary = primary
    limiter = FixedWindowRateLimiter(storage)
    limit = parse("10/minute")

    for _ in range(5):
        limiter.hit(limit, "cooldown")

    assert primary.calls == 1, f"expected one attempt, got {primary.calls}"


def test_limiter_does_not_raise_when_redis_dies_mid_flight(monkeypatch):
    """The app-level promise: a dead Redis yields a verdict, not a 500."""
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    from slowapi import Limiter, _rate_limit_exceeded_handler
    from slowapi.errors import RateLimitExceeded

    import rate_limit as rl

    # Going through the real scheme means the test exercises the same wiring the
    # app uses, rather than a storage instance handed to the limiter directly.
    monkeypatch.setattr(rl.settings, "REDIS_URL", _dead_redis_uri())
    limiter = Limiter(key_func=lambda request: "client", storage_uri="resilient://")
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    @app.get("/thing")
    @limiter.limit("2/minute")
    def thing(request: Request):
        return {"ok": True}

    client = TestClient(app)
    statuses = [client.get("/thing").status_code for _ in range(4)]

    assert 500 not in statuses, statuses
    assert statuses[:2] == [200, 200], statuses
    assert statuses[-1] == 429, statuses
