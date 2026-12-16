"""
Shared rate limiter + real client IP resolution.

Kept in its own module (not main.py) so routers can import it without
creating a circular import with the FastAPI app.

Security note: X-Forwarded-For / CF-Connecting-IP are only trusted when the
direct TCP peer is a known reverse proxy (TRUSTED_PROXIES). Otherwise a client
can invent any IP and get a fresh rate-limit / free-check bucket per request.

Counters live in Redis, not in process memory. With memory storage every
uvicorn worker has its own bucket, so a "5/minute" limit on four workers is
really 20/minute, and a restart hands everyone a fresh allowance. That is
invisible with the single-process container we deploy today and wrong the
moment that changes, which is not a good moment to discover it.
"""
from __future__ import annotations

import ipaddress
import logging
import time
import urllib.parse

from limits.storage import MemoryStorage, Storage, storage_from_string
from slowapi import Limiter
from starlette.requests import Request

from config import get_settings

settings = get_settings()


def _ip_in_networks(ip: str, networks) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for net in networks:
        try:
            if addr in ipaddress.ip_network(net, strict=False):
                return True
        except ValueError:
            continue
    return False


def is_peer_trusted(peer: str) -> bool:
    """True when the TCP peer is a configured reverse proxy (or loopback)."""
    if not peer:
        return False
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    return _ip_in_networks(str(addr), settings.get_trusted_proxies())


def resolve_client_ip(request: Request) -> str:
    """
    Real client IP, safe behind Nginx/Cloudflare/Docker.

    Order (trusted proxy only):
      1. CF-Connecting-IP (Cloudflare)
      2. X-Forwarded-For — first (client) hop
      3. X-Real-IP
      4. TCP peer (request.client.host)
    """
    peer = request.client.host if request.client and request.client.host else "127.0.0.1"

    if is_peer_trusted(peer):
        cf_ip = request.headers.get("CF-Connecting-IP")
        if cf_ip:
            return cf_ip.strip()

        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first

        real_ip = request.headers.get("X-Real-IP")
        if real_ip:
            return real_ip.strip()

    return peer


def get_real_client_ip(request: Request) -> str:
    """Backward-compatible alias used as SlowAPI key_func."""
    return resolve_client_ip(request)


logger = logging.getLogger(__name__)

#: How long to keep using the in-process counter after Redis fails, before
#: trying Redis again. Without this the first request of every window pays the
#: connection timeout; without the retry the limiter would stay in fallback
#: mode for the life of the process even after Redis comes back.
_RETRY_COOLDOWN_SECONDS = 5.0


class ResilientStorage(Storage):
    """Redis counters with an in-process fallback.

    Redis is what makes a limit mean the same thing on every worker. But if
    Redis is down the choice is between failing every rate-limited request with
    a 500 and falling back to a per-process counter. The fallback is taken:
    the limit stays enforced, just per process, which is exactly the behaviour
    of the previous memory-only build — never worse, often better, and the
    service keeps answering. Degradation is logged once per transition rather
    than per request.
    """

    #: limits resolves storage by URI scheme; the metaclass registers this class
    #: against it, which avoids reaching into the library's private registry.
    STORAGE_SCHEME = ["resilient"]

    def __init__(self, primary_uri: str | None = None,
                 retry_after: float = _RETRY_COOLDOWN_SECONDS, **options):
        super().__init__(**options)
        # limits instantiates storages through their own URI scheme, so the
        # string handed here is "resilient://" rather than the Redis address.
        if not primary_uri or urllib.parse.urlparse(primary_uri).scheme == "resilient":
            primary_uri = settings.REDIS_URL
        self._primary_uri = primary_uri
        self._primary = None
        self._retry_after = retry_after
        self._retry_at = 0.0
        self._degraded = False
        self._fallback = MemoryStorage()
        if primary_uri:
            try:
                self._primary = storage_from_string(primary_uri, **options)
            except Exception as exc:  # unknown scheme, bad URL
                logger.warning("rate limiter: %s unusable (%s), using memory", primary_uri, exc)

    @property
    def base_exceptions(self):
        """Storage errors are handled inside _call, so nothing escapes."""
        return (Exception,)

    # -- internals ---------------------------------------------------------
    def _call(self, method: str, *args, **kwargs):
        if self._primary is not None and time.monotonic() >= self._retry_at:
            try:
                result = getattr(self._primary, method)(*args, **kwargs)
            except Exception as exc:
                self._retry_at = time.monotonic() + self._retry_after
                if not self._degraded:
                    self._degraded = True
                    logger.warning(
                        "rate limiter: Redis unavailable (%s) — counters are now "
                        "per-process until it returns", exc
                    )
            else:
                if self._degraded:
                    self._degraded = False
                    logger.info("rate limiter: Redis is back, counters are shared again")
                return result
        return getattr(self._fallback, method)(*args, **kwargs)

    # -- limits.storage.Storage -------------------------------------------
    def incr(self, key: str, expiry: int, amount: int = 1) -> int:
        return self._call("incr", key, expiry, amount=amount)

    def get(self, key: str) -> int:
        return self._call("get", key)

    def get_expiry(self, key: str) -> float:
        return self._call("get_expiry", key)

    def check(self) -> bool:
        return True

    def reset(self):
        self._retry_at = 0.0
        self._degraded = False
        for store in (self._primary, self._fallback):
            if store is not None:
                try:
                    store.reset()
                except Exception:
                    pass

    def clear(self, key: str) -> None:
        self._call("clear", key)

    @property
    def degraded(self) -> bool:
        """True while counters are coming from the in-process fallback."""
        return self._degraded or self._primary is None


limiter = Limiter(key_func=get_real_client_ip, storage_uri="resilient://")
