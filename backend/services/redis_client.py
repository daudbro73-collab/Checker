"""Redis client with in-memory fallback for local/dev."""
import os
import time
from collections import defaultdict
from typing import Optional, Any

from config import get_settings

_memory_store: dict[str, list] = defaultdict(list)
_cache: dict[str, tuple] = {}  # key -> (value, expires_at)
_redis = None
#: When Redis is unreachable we retry after this many seconds instead of giving
#: up for the lifetime of the process. The old behaviour set a permanent flag:
#: a Redis that was down for one second at boot (or restarted at 3am) left the
#: API in per-process memory mode forever — rate limits stopped being shared
#: between workers, heartbeats became invisible to the healthcheck, and nothing
#: said so.
_redis_retry_at = 0.0
REDIS_RETRY_SECONDS = float(os.getenv("REDIS_RETRY_SECONDS", "30"))


def _mark_redis_down() -> None:
    """Forget the client after a failed operation so the next call reconnects."""
    global _redis, _redis_retry_at
    if _redis is not None:
        try:
            _redis.close()
        except Exception:
            pass
    _redis = None
    _redis_retry_at = time.time() + REDIS_RETRY_SECONDS


def reset_redis_state() -> None:
    """Drop the cached client (tests, and after a configuration change)."""
    global _redis, _redis_retry_at
    _redis = None
    _redis_retry_at = 0.0


def get_redis():
    global _redis, _redis_retry_at
    if _redis is not None:
        return _redis
    if time.time() < _redis_retry_at:
        return None
    try:
        import redis
        settings = get_settings()
        client = redis.from_url(settings.REDIS_URL, decode_responses=True, socket_connect_timeout=1)
        client.ping()
        _redis = client
        return _redis
    except Exception:
        _redis_retry_at = time.time() + REDIS_RETRY_SECONDS
        return None


def redis_ping() -> bool:
    """Is Redis actually answering right now?

    `get_redis()` alone is not enough for a health report: a client object can
    outlive the server it points at.
    """
    r = get_redis()
    if not r:
        return False
    try:
        return bool(r.ping())
    except Exception:
        _mark_redis_down()
        return False


def cache_get(key: str) -> Optional[str]:
    r = get_redis()
    if r:
        try:
            return r.get(key)
        except Exception:
            _mark_redis_down()
    entry = _cache.get(key)
    if not entry:
        return None
    value, expires = entry
    if expires and time.time() > expires:
        _cache.pop(key, None)
        return None
    return value


def cache_set(key: str, value: str, ttl_seconds: int = 86400):
    r = get_redis()
    if r:
        try:
            r.setex(key, ttl_seconds, value)
            return
        except Exception:
            _mark_redis_down()
    _cache[key] = (value, time.time() + ttl_seconds)


def cache_delete(key: str) -> None:
    r = get_redis()
    if r:
        try:
            r.delete(key)
        except Exception:
            _mark_redis_down()
    _cache.pop(key, None)


def cache_delete_prefix(prefix: str) -> int:
    """Best-effort delete for in-memory keys; Redis SCAN not required for local."""
    removed = 0
    for k in list(_cache.keys()):
        if k.startswith(prefix):
            _cache.pop(k, None)
            removed += 1
    r = get_redis()
    if r:
        try:
            for k in r.scan_iter(match=f"{prefix}*", count=200):
                r.delete(k)
                removed += 1
        except Exception:
            _mark_redis_down()
    return removed


#: Check-and-increment must be one atomic step. The previous version read the
#: counter, compared it in Python, and only then issued INCR. Two workers under
#: that window both saw "under the limit" and both incremented. Measured with 12
#: processes x 200 increments against a real Redis and a limit of 1000: the
#: counter reached 1008, i.e. the daily quota leaked by 8 checks. Lua runs on
#: the Redis server, so the read, the comparison and the increment cannot be
#: interleaved by another client.
_COUNT_AND_INCR_LUA = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local limit = tonumber(ARGV[1])
if current >= limit then
    return {0, 0}
end
local new = redis.call('INCR', KEYS[1])
if new == 1 then
    redis.call('EXPIRE', KEYS[1], 86400)
end
return {1, math.max(0, limit - new)}
"""


def count_and_incr_daily(bucket: str, limit: int) -> tuple[bool, int]:
    """
    Returns (allowed, remaining). Increments only if under limit.

    Atomic under concurrency: see _COUNT_AND_INCR_LUA.
    """
    key = f"rl:{bucket}:{time.strftime('%Y%m%d')}"
    r = get_redis()
    if r:
        try:
            allowed, remaining = r.eval(_COUNT_AND_INCR_LUA, 1, key, int(limit))
            return bool(int(allowed)), int(remaining)
        except Exception:
            _mark_redis_down()

    # Memory fallback (24h window)
    now = time.time()
    cutoff = now - 86400
    _memory_store[key] = [t for t in _memory_store[key] if t > cutoff]
    if len(_memory_store[key]) >= limit:
        return False, 0
    _memory_store[key].append(now)
    remaining = max(0, limit - len(_memory_store[key]))
    return True, remaining


def peek_daily(bucket: str, limit: int) -> int:
    key = f"rl:{bucket}:{time.strftime('%Y%m%d')}"
    r = get_redis()
    if r:
        try:
            current = int(r.get(key) or 0)
            return max(0, limit - current)
        except Exception:
            _mark_redis_down()
    now = time.time()
    cutoff = now - 86400
    entries = [t for t in _memory_store.get(key, []) if t > cutoff]
    return max(0, limit - len(entries))


def incr_daily(bucket: str, limit: int) -> tuple[bool, int]:
    """Increment only after success. Returns (ok, remaining)."""
    return count_and_incr_daily(bucket, limit)


def cache_json_get(key: str) -> Optional[Any]:
    """Retrieve and deserialize JSON from Redis or in-memory cache."""
    raw = cache_get(key)
    if not raw:
        return None
    try:
        import json
        return json.loads(raw)
    except Exception:
        return None


def cache_json_set(key: str, data: Any, ttl_seconds: int = 120) -> None:
    """Serialize and store JSON in Redis or in-memory cache."""
    try:
        import json
        serialized = json.dumps(data, default=str)
        cache_set(key, serialized, ttl_seconds=ttl_seconds)
    except Exception:
        pass


def get_cached_or_compute(key: str, compute_fn, ttl_seconds: int = 120, is_async: bool = False):
    """Fetch from cache or execute compute_fn and cache result.

    In async mode the return value is always awaitable. It used to be a
    coroutine on a miss and the raw cached value on a hit, so `await` worked the
    first time and raised TypeError on every call after that.
    """
    if is_async:
        async def _run():
            cached = cache_json_get(key)
            if cached is not None:
                return cached
            res = await compute_fn()
            if res is not None:
                cache_json_set(key, res, ttl_seconds)
            return res
        return _run()

    cached = cache_json_get(key)
    if cached is not None:
        return cached
    res = compute_fn()
    if res is not None:
        cache_json_set(key, res, ttl_seconds)
    return res

