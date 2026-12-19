"""The shared HTTP client: one pool per loop, closed when the loop is done.

The client exists because per-call `httpx.AsyncClient()` meant a TCP + TLS
handshake per explorer request. That makes the cache and its teardown part of
the hot path of every wallet check:

* reuse the same object inside a loop (the whole point);
* a fresh one once the cached client was closed (otherwise every request after
  shutdown raises `RuntimeError: Cannot send a request, the client has been
  closed`);
* never raise during shutdown — an exception inside the lifespan teardown
  aborts the rest of shutdown.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import http_client as hc  # noqa: E402


@pytest.fixture(autouse=True)
def clean_registry():
    hc._clients.clear()
    yield
    hc._clients.clear()


# ───────────────────────────── reuse ─────────────────────────────

def test_the_same_loop_gets_the_same_client():
    async def run():
        first = hc.get_http_client()
        second = hc.get_http_client()
        await hc.close_http_client()
        return first, second

    first, second = asyncio.run(run())

    assert first is second


def test_the_client_is_configured_for_slow_explorers():
    async def run():
        client = hc.get_http_client()
        info = (client.timeout, client.follow_redirects, client.headers.get("user-agent"))
        await hc.close_http_client()
        return info

    timeout, follow_redirects, user_agent = asyncio.run(run())

    assert timeout.connect == 5.0
    assert timeout.read == 20.0  # httpx's default 5s truncated slow explorers
    assert follow_redirects is True  # Blockscout mirrors redirect
    assert "AMLGuard" in user_agent


def test_the_pool_is_bounded():
    assert hc.DEFAULT_LIMITS.max_connections == 40
    assert hc.DEFAULT_LIMITS.max_keepalive_connections <= hc.DEFAULT_LIMITS.max_connections


def test_each_loop_gets_its_own_client():
    """httpx clients are bound to the loop that created them."""
    seen = []

    async def run():
        client = hc.get_http_client()
        seen.append(client)
        await hc.close_http_client()

    asyncio.run(run())
    asyncio.run(run())

    assert len(seen) == 2
    assert seen[0] is not seen[1]


def test_a_client_closed_behind_our_back_is_replaced():
    """Something else closed the cached client: reuse would raise on send."""
    async def run():
        first = hc.get_http_client()
        await first.aclose()
        second = hc.get_http_client()
        alive = not second.is_closed
        await hc.close_http_client()
        return first, second, alive

    first, second, alive = asyncio.run(run())

    assert first.is_closed
    assert second is not first
    assert alive


# ───────────────────────────── teardown ─────────────────────────────

def test_close_removes_the_client_and_a_new_one_is_built():
    async def run():
        first = hc.get_http_client()
        await hc.close_http_client()
        closed = first.is_closed
        second = hc.get_http_client()
        await hc.close_http_client()
        return first, closed, second

    first, closed, second = asyncio.run(run())

    assert closed is True
    assert second is not first


def test_close_from_a_plain_thread_returns_quietly():
    """`asyncio.run(close_http_client())` still has a running loop inside it;
    a plain thread does not. Drive the coroutine by hand to get that case."""
    coro = hc.close_http_client()

    with pytest.raises(StopIteration):  # returned, did not raise
        coro.send(None)

    assert len(hc._clients) == 0


def test_close_twice_is_harmless():
    async def run():
        hc.get_http_client()
        await hc.close_http_client()
        await hc.close_http_client()

    asyncio.run(run())
    assert len(hc._clients) == 0


def test_a_failing_close_does_not_escape_shutdown(monkeypatch):
    class Stubborn(httpx.AsyncClient):
        async def aclose(self):
            raise RuntimeError("transport already gone")

    async def run():
        hc._clients[asyncio.get_running_loop()] = Stubborn()
        await hc.close_http_client()

    asyncio.run(run())  # a raise here would abort the ASGI lifespan teardown
    assert len(hc._clients) == 0


def test_close_all_closes_every_registered_client():
    async def run():
        # A second loop's client, registered by hand — `close_all` is the
        # worker-shutdown path and must not care which loop owns a client.
        # The key is held in a local: the registry is a WeakKeyDictionary, so a
        # short-lived loop object would drop its entry (and its client) again.
        other_loop = type("Loop", (object,), {})()
        stray = httpx.AsyncClient()
        hc._clients[other_loop] = stray
        own = hc.get_http_client()
        await hc.close_all_http_clients()
        return stray.is_closed, own.is_closed

    stray_closed, own_closed = asyncio.run(run())

    assert stray_closed is True
    assert own_closed is True
    assert len(hc._clients) == 0


def test_close_all_tolerates_an_already_closed_client():
    async def run():
        client = hc.get_http_client()
        await client.aclose()
        await hc.close_all_http_clients()

    asyncio.run(run())
    assert len(hc._clients) == 0


# ───────────────────────────── diagnostics ─────────────────────────────

def test_stats_without_a_loop_reports_the_client_count():
    asyncio.run(hc.close_http_client())
    assert hc.get_stats() == {"open_clients": 0}


def test_stats_before_any_client_exists():
    async def run():
        return hc.get_stats()

    assert asyncio.run(run()) == {"open_clients": 0, "pool_connections": 0}


def test_stats_counts_a_client_for_the_running_loop():
    async def run():
        hc.get_http_client()
        stats = hc.get_stats()
        await hc.close_http_client()
        return stats

    stats = asyncio.run(run())

    assert stats["open_clients"] == 1
    assert stats["pool_connections"] == 0  # nothing requested yet


def test_stats_survives_a_closed_client():
    """Reading the pool of a closed client must not 500 /health."""
    async def run():
        client = hc.get_http_client()
        await client.aclose()
        return hc.get_stats()

    assert asyncio.run(run())["pool_connections"] == 0


def test_stats_survives_an_httpx_that_moved_its_private_fields():
    """`_transport._pool` is private; a rename must degrade, not explode."""

    class Opaque:
        is_closed = False

    async def run():
        hc._clients[asyncio.get_running_loop()] = Opaque()
        return hc.get_stats()

    assert asyncio.run(run()) == {"open_clients": 1, "pool_connections": 0}


def test_the_pool_diagnostic_reaches_health(monkeypatch):
    """/health is where the number is supposed to surface."""
    import main as main_mod

    monkeypatch.setattr(hc, "get_stats", lambda: {"open_clients": 3})

    body = main_mod.health()

    assert body["checks"]["http_open_clients"] == 3
