"""Shared async HTTP client for outbound block-explorer / RPC calls.

Why
---
Every service call used to open its own `httpx.AsyncClient()`. A client owns a
connection pool, so creating one per call means a fresh TCP + TLS handshake for
every single request — even to a host we just talked to milliseconds ago. A
single wallet check fans out to several explorers, and the deposit-pool verify
path hits one host per pool address.

Measured effect of reusing a client to the same host: the second and later
requests skip the handshake entirely (see test_shared_http_client reuses).

Design notes
------------
* One client per event loop. httpx clients are bound to the loop they were
  created on, so the client is cached per running loop rather than globally —
  otherwise a client created in a worker thread's loop would break the app's.
* Explicit timeouts. httpx defaults to 5s for everything, which silently
  truncates slow explorer calls (a TronGrid index may legitimately take longer
  for a fresh address). Per-request `timeout=` arguments still win.
* Bounded pool. Without `limits`, a burst of checks can open hundreds of sockets
  and look like a SYN flood to the explorer's rate limiter.
* `follow_redirects=True`: several mirrors (Blockscout instances) redirect.
"""
from __future__ import annotations

import asyncio
import logging
import weakref
from typing import Dict, Optional

import httpx

logger = logging.getLogger(__name__)

#: Connect fast, read patiently: explorers are slow to answer but quick to accept.
DEFAULT_TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0)

#: Enough concurrency for the worker loops, few enough to stay under rate limits.
DEFAULT_LIMITS = httpx.Limits(max_connections=40, max_keepalive_connections=20, keepalive_expiry=30.0)

#: loop -> client. weakref so a completed loop's client can be collected.
_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = weakref.WeakKeyDictionary()


def get_http_client() -> httpx.AsyncClient:
    """Return the shared client for the running event loop, creating it once."""
    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT,
            limits=DEFAULT_LIMITS,
            follow_redirects=True,
            headers={"User-Agent": "AMLGuard/1.0 (+https://github.com/daudbro73-collab/Checker)"},
        )
        _clients[loop] = client
    return client


async def close_http_client() -> None:
    """Close the client bound to the running loop (called on app shutdown)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    client = _clients.pop(loop, None)
    if client is not None and not client.is_closed:
        try:
            await client.aclose()
        except Exception:  # pragma: no cover - shutdown must not raise
            # This runs inside the ASGI lifespan teardown: an exception here
            # aborts the rest of shutdown and shows up as a uvicorn error.
            logger.debug("failed to close http client", exc_info=True)


async def close_all_http_clients() -> None:
    """Close every live client — used by tests and the worker shutdown path."""
    for loop, client in list(_clients.items()):
        if not client.is_closed:
            try:
                await client.aclose()
            except Exception:  # pragma: no cover - best effort teardown
                logger.debug("failed to close http client", exc_info=True)
    _clients.clear()


def get_stats() -> Dict[str, Optional[int]]:
    """Pool statistics for the /health endpoint (helps spot connection leaks)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return {"open_clients": len(_clients)}
    client = _clients.get(loop)
    if client is None or client.is_closed:
        return {"open_clients": len(_clients), "pool_connections": 0}
    # httpx exposes no public accessor for the pool. Read the private chain
    # defensively: a version bump that renames a field must degrade the
    # diagnostic, never turn /health into a 500.
    pool = getattr(getattr(client, "_transport", None), "_pool", None)
    connections = getattr(pool, "connections", None) or []
    return {
        "open_clients": len(_clients),
        "pool_connections": len(connections),
    }
