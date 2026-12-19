"""The background worker: heartbeat, graceful shutdown, and what it survives.

`worker.py` is the process that runs the daily treasury screen on its own. It is
supervised only by a container restart, so a crash at startup is a loop of
restarts rather than one failed job — hence the tests around the bootstrap.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import worker  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_event():
    """A module-level asyncio.Event binds to the first loop that touches it, and
    every test here runs its own asyncio.run(). Hand each test a fresh one."""
    original = worker._shutdown_event
    worker._shutdown_event = asyncio.Event()
    yield
    worker._shutdown_event = original


def _run(coro):
    return asyncio.run(coro)


# ───────────────────────────── heartbeat ─────────────────────────────

def test_the_beat_writes_a_timestamped_key(monkeypatch):
    written = []
    monkeypatch.setattr(worker, "cache_set",
                        lambda key, value, ttl_seconds=None: written.append((key, value, ttl_seconds)))

    worker._beat()

    key, value, ttl = written[0]
    assert key == "worker:heartbeat"
    assert ttl == worker.HEARTBEAT_TTL
    assert datetime.fromisoformat(value).tzinfo is not None  # timezone-aware


def test_a_failing_cache_never_kills_the_worker(monkeypatch):
    def boom(*a, **kw):
        raise ConnectionError("redis is gone")

    monkeypatch.setattr(worker, "cache_set", boom)

    worker._beat()  # must not raise


def test_the_heartbeat_outlives_the_healthcheck_window():
    """healthcheck_worker.py calls the worker dead after 5 minutes of silence."""
    import healthcheck_worker

    assert worker.HEARTBEAT_TTL > healthcheck_worker.MAX_SILENCE_SECONDS


def test_the_heartbeat_loop_beats_then_stops_on_shutdown(monkeypatch):
    beats = []
    monkeypatch.setattr(worker, "_beat", lambda: beats.append(1))
    monkeypatch.setenv("WORKER_HEARTBEAT_INTERVAL_SECONDS", "3600")

    async def run():
        task = asyncio.create_task(worker.heartbeat_loop())
        await asyncio.sleep(0.01)          # let it beat once
        worker._shutdown_event.set()
        await asyncio.wait_for(task, timeout=2)

    _run(run())

    assert len(beats) == 1  # one beat, then it noticed the shutdown


# ───────────────────────────── signals ─────────────────────────────

def test_a_signal_sets_the_shutdown_event():
    worker._handle_signal("SIGTERM")

    assert worker._shutdown_event.is_set()


# ───────────────────────────── treasury loop ─────────────────────────────

def test_the_treasury_loop_reports_and_keeps_going_after_an_error(monkeypatch):
    calls = []

    async def fake_screen():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("explorer down")
        return {"screened": 3, "quarantined": 1, "sweep_ready": 2}

    monkeypatch.setattr(worker, "run_daily_treasury_screen", fake_screen)
    monkeypatch.setattr(worker, "_beat", lambda: None)
    monkeypatch.setenv("TREASURY_SCREEN_INTERVAL_SECONDS", "0")

    async def run():
        task = asyncio.create_task(worker.treasury_loop())
        while len(calls) < 2:
            await asyncio.sleep(0.01)
        worker._shutdown_event.set()
        await asyncio.wait_for(task, timeout=2)

    _run(run())

    assert len(calls) >= 2  # the first pass failed, the loop survived it


# ───────────────────────────── boot sequence ─────────────────────────────

def _stub_loops(monkeypatch):
    """Make every long-running loop exit immediately, and record creation."""
    started = []

    async def forever(name):
        started.append(name)
        await worker._shutdown_event.wait()

    for name in ("worker_loop", "treasury_loop", "monitor_loop", "heartbeat_loop"):
        monkeypatch.setattr(worker, name,
                            (lambda n: (lambda *a, **kw: forever(n)))(name))
    return started


def test_main_runs_the_boot_jobs_then_shuts_down_cleanly(monkeypatch):
    order = []
    started = _stub_loops(monkeypatch)

    async def fake_sync():
        order.append("sync")

    async def fake_treasury():
        order.append("treasury")
        return {}

    async def fake_monitor(limit=20):
        order.append("monitor")
        return {"checked": 0}

    monkeypatch.setattr(worker, "run_sync_once", fake_sync)
    monkeypatch.setattr(worker, "run_daily_treasury_screen", fake_treasury)
    monkeypatch.setattr(worker, "run_monitor_pass", fake_monitor)
    monkeypatch.setattr(worker, "_beat", lambda: order.append("beat"))

    async def run():
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, worker._shutdown_event.set)
        await asyncio.wait_for(worker.main(), timeout=5)

    _run(run())

    # beat → sync → beat → treasury screen → monitor pass
    assert order[0] == "beat"
    assert order[1] == "sync"
    assert order[3] == "treasury"
    assert order[4] == "monitor"
    assert order.count("beat") == 2
    assert sorted(started) == ["heartbeat_loop", "monitor_loop", "treasury_loop", "worker_loop"]


def test_main_survives_a_failed_startup_sync(monkeypatch):
    """A sync failure at boot used to take the process down before any loop ran:
    no heartbeat, container restart, and the same failure again."""
    order = []
    _stub_loops(monkeypatch)

    async def broken_sync():
        raise RuntimeError("OFAC feed is down")

    async def fake_treasury():
        order.append("treasury")
        return {}

    async def fake_monitor(limit=20):
        order.append("monitor")
        return {"checked": 0}

    monkeypatch.setattr(worker, "run_sync_once", broken_sync)
    monkeypatch.setattr(worker, "run_daily_treasury_screen", fake_treasury)
    monkeypatch.setattr(worker, "run_monitor_pass", fake_monitor)
    monkeypatch.setattr(worker, "_beat", lambda: None)

    async def run():
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, worker._shutdown_event.set)
        await asyncio.wait_for(worker.main(), timeout=5)  # must not raise

    _run(run())

    assert [o for o in order if o != "beat"] == ["treasury", "monitor"]  # it carried on


def test_main_survives_failing_startup_jobs(monkeypatch):
    _stub_loops(monkeypatch)

    async def boom(*a, **kw):
        raise RuntimeError("everything is on fire")

    monkeypatch.setattr(worker, "run_sync_once", boom)
    monkeypatch.setattr(worker, "run_daily_treasury_screen", boom)
    monkeypatch.setattr(worker, "run_monitor_pass", boom)
    monkeypatch.setattr(worker, "_beat", lambda: None)

    async def run():
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, worker._shutdown_event.set)
        await asyncio.wait_for(worker.main(), timeout=5)

    _run(run())  # no exception escapes


def test_main_cancels_its_loops_on_shutdown(monkeypatch):
    cancelled = []

    async def stubborn(*a, **kw):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append(1)
            raise

    for name in ("worker_loop", "treasury_loop", "monitor_loop", "heartbeat_loop"):
        monkeypatch.setattr(worker, name, stubborn)
    monkeypatch.setattr(worker, "_beat", lambda: None)

    async def fake(*a, **kw):
        return {}

    monkeypatch.setattr(worker, "run_sync_once", fake)
    monkeypatch.setattr(worker, "run_daily_treasury_screen", fake)
    monkeypatch.setattr(worker, "run_monitor_pass", fake)

    async def run():
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, worker._shutdown_event.set)
        await asyncio.wait_for(worker.main(), timeout=5)

    _run(run())

    assert len(cancelled) == 4  # every loop was cancelled, none left dangling


def test_the_worker_module_parses():
    import ast

    ast.parse(Path(worker.__file__).read_text(encoding="utf-8"))


def test_main_closes_the_http_pool_on_shutdown(monkeypatch):
    """The worker never runs the API lifespan, so its pool used to stay open
    until the process died."""
    from services import http_client

    _stub_loops(monkeypatch)
    closed = []

    async def fake_close_all():
        closed.append(True)

    async def fake(*a, **kw):
        return {}

    monkeypatch.setattr(http_client, "close_all_http_clients", fake_close_all)
    monkeypatch.setattr(worker, "run_sync_once", fake)
    monkeypatch.setattr(worker, "run_daily_treasury_screen", fake)
    monkeypatch.setattr(worker, "run_monitor_pass", fake)
    monkeypatch.setattr(worker, "_beat", lambda: None)

    async def run():
        asyncio.get_running_loop().call_later(0.05, worker._shutdown_event.set)
        await asyncio.wait_for(worker.main(), timeout=5)

    _run(run())

    assert closed == [True]
