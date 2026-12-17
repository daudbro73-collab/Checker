"""Redis client and its memory fallback.

Two properties matter operationally:

* when Redis is up, quotas and caches must go through it (otherwise every
  worker keeps its own counters and the limits stop meaning anything);
* when Redis is down, nothing may fail — and the client must reconnect once it
  is back, instead of staying in fallback mode for the life of the process.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.redis_client as rc  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_state():
    rc.reset_redis_state()
    rc._cache.clear()
    rc._memory_store.clear()
    yield
    rc.reset_redis_state()
    rc._cache.clear()
    rc._memory_store.clear()


class FakeRedis:
    """Just enough of the redis client for the module under test."""

    def __init__(self):
        self.data: dict[str, str] = {}
        self.expires: dict[str, int] = {}
        self.eval_calls = []
        self.ping_ok = True
        self.closed = False
        self.fail = None  # an exception to raise from every command

    def _maybe_fail(self):
        if self.fail:
            raise self.fail

    def ping(self):
        self._maybe_fail()
        return self.ping_ok

    def get(self, key):
        self._maybe_fail()
        return self.data.get(key)

    def setex(self, key, ttl, value):
        self._maybe_fail()
        self.data[key] = value
        self.expires[key] = ttl

    def delete(self, key):
        self._maybe_fail()
        self.data.pop(key, None)

    def scan_iter(self, match="*", count=100):
        self._maybe_fail()
        prefix = match.rstrip("*")
        for key in list(self.data):
            if key.startswith(prefix):
                yield key

    def eval(self, script, numkeys, key, limit):
        self._maybe_fail()
        self.eval_calls.append((key, limit))
        current = int(self.data.get(key, 0))
        if current >= limit:
            return [0, 0]
        self.data[key] = str(current + 1)
        return [1, limit - (current + 1)]

    def close(self):
        self.closed = True


@pytest.fixture
def fake_redis(monkeypatch):
    client = FakeRedis()
    monkeypatch.setattr(rc, "_redis", client)
    return client


@pytest.fixture
def no_redis(monkeypatch):
    """Make the factory fail, as if the server were unreachable."""
    def refuse(*args, **kwargs):
        raise ConnectionError("connection refused")

    import redis as redis_lib

    monkeypatch.setattr(redis_lib, "from_url", refuse)
    rc.reset_redis_state()
    return refuse


# ───────────────────────────── connection handling ─────────────────────────────

def test_client_is_created_once_and_reused(monkeypatch):
    created = []

    class Stub(FakeRedis):
        def __init__(self):
            super().__init__()
            created.append(self)

    import redis as redis_lib

    monkeypatch.setattr(redis_lib, "from_url", lambda *a, **k: Stub())

    first = rc.get_redis()
    second = rc.get_redis()

    assert first is second
    assert len(created) == 1


def test_a_dead_redis_is_retried_after_the_cooldown(no_redis, monkeypatch):
    """Regression: one failure used to disable Redis for the whole process."""
    assert rc.get_redis() is None
    assert rc.get_redis() is None  # inside the cooldown: no new attempt

    # Cooldown passes and Redis comes back.
    stub = FakeRedis()
    import redis as redis_lib

    monkeypatch.setattr(redis_lib, "from_url", lambda *a, **k: stub)
    rc._redis_retry_at = time.time() - 1

    assert rc.get_redis() is stub


def test_a_failed_command_drops_the_client_so_the_next_call_reconnects(fake_redis):
    fake_redis.fail = ConnectionError("server went away")

    rc.cache_set("k", "v")  # falls back to memory, must not raise
    assert rc._cache["k"][0] == "v"
    assert rc._redis is None  # the dead handle was released
    assert rc._redis_retry_at > time.time()

    fake_redis.fail = None
    rc._redis_retry_at = 0
    rc._redis = fake_redis  # reconnected
    rc.cache_set("k2", "v2")
    assert fake_redis.data["k2"] == "v2"
    assert rc.cache_get("k2") == "v2"


def test_redis_ping_reports_the_server_not_the_handle(fake_redis):
    assert rc.redis_ping() is True

    fake_redis.fail = ConnectionError("gone")
    assert rc.redis_ping() is False
    assert rc._redis is None


def test_redis_ping_without_a_server(no_redis):
    assert rc.redis_ping() is False


# ───────────────────────────── cache ─────────────────────────────

def test_cache_round_trip_through_redis(fake_redis):
    rc.cache_set("key", "value", ttl_seconds=120)

    assert fake_redis.data["key"] == "value"
    assert fake_redis.expires["key"] == 120
    assert rc.cache_get("key") == "value"

    rc.cache_delete("key")
    assert rc.cache_get("key") is None


def test_cache_falls_back_to_memory_without_redis(no_redis):
    rc.cache_set("memo", "yes", ttl_seconds=60)

    assert rc.cache_get("memo") == "yes"
    assert rc._cache["memo"][0] == "yes"


def test_memory_cache_honours_expiry(no_redis, monkeypatch):
    rc.cache_set("short", "v", ttl_seconds=1)
    real_time = time.time
    monkeypatch.setattr(rc.time, "time", lambda: real_time() + 5)

    assert rc.cache_get("short") is None
    assert "short" not in rc._cache  # the stale entry is dropped, not kept


def test_delete_prefix_covers_redis_and_memory(fake_redis):
    fake_redis.data["rpc:1"] = "a"
    fake_redis.data["rpc:2"] = "b"
    fake_redis.data["other"] = "c"
    rc._cache["rpc:3"] = ("d", 0)

    removed = rc.cache_delete_prefix("rpc:")

    assert removed == 3
    assert set(fake_redis.data) == {"other"}
    assert rc._cache == {}


def test_json_helpers_round_trip(no_redis):
    rc.cache_json_set("j", {"a": [1, 2], "b": "x"}, ttl_seconds=30)

    assert rc.cache_json_get("j") == {"a": [1, 2], "b": "x"}


def test_json_helpers_survive_corruption_and_unserialisable_values(no_redis):
    rc.cache_set("broken", "{not json")
    assert rc.cache_json_get("broken") is None

    class Opaque:
        def __str__(self):
            return "opaque"

    rc.cache_json_set("odd", {"o": Opaque()})  # default=str
    assert rc.cache_json_get("odd") == {"o": "opaque"}


def test_cached_or_compute_only_computes_once(no_redis):
    calls = []

    def compute():
        calls.append(1)
        return {"v": 42}

    assert rc.get_cached_or_compute("c", compute, ttl_seconds=10) == {"v": 42}
    assert rc.get_cached_or_compute("c", compute, ttl_seconds=10) == {"v": 42}
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_cached_or_compute_async(no_redis):
    calls = []

    async def compute():
        calls.append(1)
        return [1, 2, 3]

    result = await rc.get_cached_or_compute("ca", compute, ttl_seconds=10, is_async=True)
    again = await rc.get_cached_or_compute("ca", compute, ttl_seconds=10, is_async=True)

    assert result == again == [1, 2, 3]
    assert len(calls) == 1


def test_none_results_are_not_cached(no_redis):
    calls = []

    def compute():
        calls.append(1)
        return None

    rc.get_cached_or_compute("n", compute)
    rc.get_cached_or_compute("n", compute)

    assert len(calls) == 2


# ───────────────────────────── daily quotas ─────────────────────────────

def test_daily_quota_goes_through_redis_lua(fake_redis):
    allowed, remaining = rc.count_and_incr_daily("free:1.2.3.4", 3)
    assert (allowed, remaining) == (True, 2)
    assert fake_redis.eval_calls  # the atomic script, not GET+INCR

    rc.count_and_incr_daily("free:1.2.3.4", 3)
    allowed, remaining = rc.count_and_incr_daily("free:1.2.3.4", 3)
    assert (allowed, remaining) == (True, 0)

    allowed, remaining = rc.count_and_incr_daily("free:1.2.3.4", 3)
    assert (allowed, remaining) == (False, 0)  # over the limit: not incremented


def test_peek_does_not_consume_quota(fake_redis):
    for _ in range(2):
        rc.count_and_incr_daily("api:key", 5)

    assert rc.peek_daily("api:key", 5) == 3
    assert rc.peek_daily("api:key", 5) == 3  # still 3


def test_daily_quota_falls_back_to_memory(no_redis):
    for _ in range(2):
        assert rc.count_and_incr_daily("mem", 2)[0] is True

    assert rc.count_and_incr_daily("mem", 2) == (False, 0)
    assert rc.peek_daily("mem", 2) == 0
    assert rc.incr_daily("mem", 2) == (False, 0)


def test_memory_quota_window_expires(no_redis, monkeypatch):
    rc.count_and_incr_daily("win", 1)
    assert rc.count_and_incr_daily("win", 1)[0] is False

    later = time.time() + 86400 + 1
    monkeypatch.setattr(rc.time, "time", lambda: later)


    assert rc.count_and_incr_daily("win", 1)[0] is True  # yesterday's entries fell out


# ───────────── every command path survives a dead connection ─────────────

@pytest.mark.parametrize("command", ["get", "delete", "scan", "eval", "peek"])
def test_a_dead_connection_never_propagates(fake_redis, command):
    """Redis dying mid-request must degrade to memory, not surface as a 500."""
    fake_redis.data["rl:free:testclient"] = "0"
    fake_redis.fail = ConnectionError("server closed the connection")

    if command == "get":
        rc.cache_get("k")
    elif command == "delete":
        rc.cache_delete("k")
    elif command == "scan":
        rc.cache_delete_prefix("k")
    elif command == "eval":
        allowed, remaining = rc.count_and_incr_daily("free:testclient", 3)
        assert allowed is True and remaining >= 0
    else:
        assert rc.peek_daily("free:testclient", 3) >= 0

    assert rc._redis is None
    assert rc._redis_retry_at > 0


def test_a_close_error_while_marking_redis_down_is_swallowed(fake_redis):
    class BadClose:
        def close(self):
            raise RuntimeError("socket already closed")

    rc._redis = BadClose()

    rc._mark_redis_down()  # must not raise

    assert rc._redis is None


def test_unserialisable_json_is_skipped_not_raised():
    """A payload that cannot even be repr()d must not break the response it
    was supposed to be cached for: the write is dropped, the request lives."""
    class Opaque:
        def __repr__(self):
            raise RuntimeError("cannot represent this")

    rc.cache_json_set("k", {"obj": Opaque()})  # must not raise

    assert rc.cache_json_get("k") is None  # nothing was cached, and that is fine
