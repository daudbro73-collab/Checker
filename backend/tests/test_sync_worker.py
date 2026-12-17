"""Threat-intelligence sync: what it stores, and what it refuses to claim.

The lists this job writes decide whether a wallet is called sanctioned. Two
failure modes matter more than the parsing: a sync that failed must not leave a
"synced just now" marker behind (that is how a three-week-old list reports as
fresh), and a full refresh must drop addresses that left the list, or a cleared
wallet stays blocked forever.
"""
from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import (  # noqa: E402
    CheckHistory, ListSnapshot, RiskLabel, SanctionedAddress, SessionLocal, utcnow,
)
from services import sync_worker as sw  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_lists():
    def wipe():
        db = SessionLocal()
        try:
            db.query(SanctionedAddress).delete()
            db.query(RiskLabel).delete()
            db.query(ListSnapshot).delete()
            db.query(CheckHistory).delete()
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    wipe()
    yield
    wipe()


def _run(coro):
    import asyncio
    return asyncio.run(coro)


def _db():
    return SessionLocal()


def _snapshots(source):
    db = _db()
    try:
        return db.query(ListSnapshot).filter(ListSnapshot.source == source).count()
    finally:
        db.close()


class FakeResponse:
    def __init__(self, payload=None, status=200):
        self._payload = payload if payload is not None else []
        self.status_code = status

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeClient:
    """Routes GETs by URL substring; unmatched URLs answer 404."""

    def __init__(self, routes=None, boom=None):
        self.routes = routes or {}
        self.boom = boom
        self.seen = []

    async def get(self, url, **kwargs):
        self.seen.append(url)
        if self.boom:
            raise self.boom
        for needle, response in self.routes.items():
            if needle in url:
                return response if isinstance(response, Exception) is False else (_ for _ in ()).throw(response)
        return FakeResponse(status=404)


# ───────────────────────────── OFAC ─────────────────────────────

def _ofac_client(addresses_by_asset, fail=()):
    routes = {}
    for asset, addrs in addresses_by_asset.items():
        routes[f"_{asset}.json"] = FakeResponse(addrs)
    for asset in fail:
        routes[f"_{asset}.json"] = FakeResponse(status=500)
    return FakeClient(routes)


def test_ofac_adds_normalised_addresses(monkeypatch):
    client = _ofac_client({"ETH": ["0xABC", "0xabc"], "TRX": ["  Txyz  "]})
    monkeypatch.setattr(sw, "get_http_client", lambda: client)
    db = _db()
    try:
        added = _run(sw.sync_ofac(db))
        rows = db.query(SanctionedAddress).all()
    finally:
        db.close()

    assert added == 2  # the duplicate inside one feed is not stored twice
    assert {r.address for r in rows} == {"0xabc", "txyz"}
    assert all(r.source == "OFAC" and r.category == "Sanctions" for r in rows)
    assert _snapshots("OFAC") == 1


def test_ofac_does_not_re_add_what_is_already_stored(monkeypatch):
    db = _db()
    db.add(SanctionedAddress(address="0xabc", currency="ETH", source="OFAC"))
    db.commit()
    db.close()
    monkeypatch.setattr(sw, "get_http_client", lambda: _ofac_client({"ETH": ["0xabc"]}))

    db = _db()
    try:
        added = _run(sw.sync_ofac(db))
    finally:
        db.close()

    assert added == 0


def test_a_total_ofac_outage_writes_no_fresh_snapshot(monkeypatch):
    """No source answered: the old data stays and /health must see it as old."""
    client = FakeClient({})  # everything 404
    monkeypatch.setattr(sw, "get_http_client", lambda: client)

    db = _db()
    try:
        result = _run(sw.sync_ofac(db))
    finally:
        db.close()

    assert result is None
    assert _snapshots("OFAC") == 0


def test_a_partial_ofac_outage_still_records_what_it_read(monkeypatch):
    client = _ofac_client({"ETH": ["0xabc"]}, fail=("TRX", "XBT"))
    monkeypatch.setattr(sw, "get_http_client", lambda: client)

    db = _db()
    try:
        added = _run(sw.sync_ofac(db))
    finally:
        db.close()

    assert added == 1
    assert _snapshots("OFAC") == 1


def test_a_delisted_address_is_removed_on_a_complete_refresh(monkeypatch):
    """Sanctions lists shrink. Only adding means a cleared wallet stays blocked."""
    feed = [f"0x{i:040x}" for i in range(150)]
    db = _db()
    db.add(SanctionedAddress(address="0xdeadbeef", currency="ETH", source="OFAC"))
    for addr in feed[:10]:
        db.add(SanctionedAddress(address=addr, currency="ETH", source="OFAC"))
    db.commit()
    db.close()

    routes = {f"_{asset}.json": FakeResponse(feed) for asset in sw.OFAC_ASSETS}
    monkeypatch.setattr(sw, "get_http_client", lambda: FakeClient(routes))

    db = _db()
    try:
        _run(sw.sync_ofac(db))
        remaining = {r.address for r in db.query(SanctionedAddress).all()}
    finally:
        db.close()

    assert "0xdeadbeef" not in remaining
    assert len(remaining) == 150


def test_delisting_is_skipped_when_the_feed_looks_broken(monkeypatch):
    """A response that parses but is nearly empty must not wipe the list."""
    db = _db()
    db.add(SanctionedAddress(address="0xkeep", currency="ETH", source="OFAC"))
    db.commit()
    db.close()

    routes = {f"_{asset}.json": FakeResponse(["0xonly"]) for asset in sw.OFAC_ASSETS}
    monkeypatch.setattr(sw, "get_http_client", lambda: FakeClient(routes))

    db = _db()
    try:
        _run(sw.sync_ofac(db))
        remaining = {r.address for r in db.query(SanctionedAddress).all()}
    finally:
        db.close()

    assert "0xkeep" in remaining  # suspiciously small feed: nothing deleted


def test_delisting_is_skipped_when_one_asset_failed(monkeypatch):
    feed = [f"0x{i:040x}" for i in range(150)]
    db = _db()
    db.add(SanctionedAddress(address="0xkeep", currency="XBT", source="OFAC"))
    db.commit()
    db.close()

    routes = {f"_{asset}.json": FakeResponse(feed) for asset in sw.OFAC_ASSETS}
    routes["_XBT.json"] = FakeResponse(status=503)
    monkeypatch.setattr(sw, "get_http_client", lambda: FakeClient(routes))

    db = _db()
    try:
        _run(sw.sync_ofac(db))
        remaining = {r.address for r in db.query(SanctionedAddress).all()}
    finally:
        db.close()

    assert "0xkeep" in remaining  # partial refresh never prunes


def test_a_broken_json_payload_is_a_failed_asset_not_a_crash(monkeypatch):
    routes = {f"_{asset}.json": FakeResponse(ValueError("not json")) for asset in sw.OFAC_ASSETS}
    monkeypatch.setattr(sw, "get_http_client", lambda: FakeClient(routes))

    db = _db()
    try:
        assert _run(sw.sync_ofac(db)) is None
    finally:
        db.close()


# ───────────────────────────── ScamSniffer ─────────────────────────────

def test_scamsniffer_accepts_a_list_and_a_wrapped_object(monkeypatch):
    monkeypatch.setattr(sw, "get_http_client", lambda: FakeClient({"scam": FakeResponse(["0xA", "0xb"])}))
    db = _db()
    try:
        assert _run(sw.sync_scamsniffer(db)) == 2
    finally:
        db.close()

    monkeypatch.setattr(sw, "get_http_client",
                        lambda: FakeClient({"scam": FakeResponse({"addresses": ["0xc"]})}))
    db = _db()
    try:
        assert _run(sw.sync_scamsniffer(db)) == 1
        assert db.query(RiskLabel).filter(RiskLabel.source == "ScamSniffer").count() == 3
    finally:
        db.close()


def test_scamsniffer_http_error_writes_no_snapshot(monkeypatch):
    monkeypatch.setattr(sw, "get_http_client", lambda: FakeClient({"scam": FakeResponse(status=503)}))

    db = _db()
    try:
        assert _run(sw.sync_scamsniffer(db)) is None
    finally:
        db.close()

    assert _snapshots("ScamSniffer") == 0


def test_scamsniffer_exception_writes_no_snapshot(monkeypatch):
    monkeypatch.setattr(sw, "get_http_client", lambda: FakeClient(boom=RuntimeError("dns")))

    db = _db()
    try:
        assert _run(sw.sync_scamsniffer(db)) is None
    finally:
        db.close()

    assert _snapshots("ScamSniffer") == 0


# ───────────────────────────── DefiLlama ─────────────────────────────

def test_defillama_collects_addresses_from_every_shape_it_uses(monkeypatch):
    payload = [
        {"name": "Nomad", "hackerAddress": "0x" + "1" * 40,
         "addresses": ["0x" + "2" * 40],
         "returnedFunds": {"0x" + "3" * 40: "all"}},
        {"name": "Beanstalk", "addresses": ["0x" + "4" * 40],
         "returnedFunds": ["0x" + "5" * 40]},
        {"title": "No address here"},          # nothing to store
        "not-a-dict",                          # ignored
        {"name": "Dup", "addresses": ["0x" + "1" * 40]},  # already seen
    ]
    monkeypatch.setattr(sw, "get_http_client", lambda: FakeClient({"llama": FakeResponse(payload)}))

    db = _db()
    try:
        added = _run(sw.sync_defillama_hacks(db))
        labels = {r.label for r in db.query(RiskLabel).all()}
    finally:
        db.close()

    assert added == 5
    assert "Exploit: Nomad" in labels
    assert "Exploit: Beanstalk" in labels


def test_defillama_failure_writes_no_snapshot(monkeypatch):
    monkeypatch.setattr(sw, "get_http_client", lambda: FakeClient({"llama": FakeResponse(status=500)}))

    db = _db()
    try:
        assert _run(sw.sync_defillama_hacks(db)) is None
    finally:
        db.close()

    assert _snapshots("DefiLlama") == 0


# ───────────────────────────── Ransomwhere ─────────────────────────────

class _FakeUrlOpen:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return json.dumps(self.payload).encode()


def test_ransomwhere_stores_addresses_with_the_family(monkeypatch):
    payload = {"result": [
        {"address": "0x" + "a" * 40, "family": "LockBit"},
        {"address": "  "},                      # empty
        {"address": 42},                        # not a string
        {"address": "0x" + "b" * 40},           # family defaults
    ]}
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _FakeUrlOpen(payload))

    db = _db()
    try:
        added = _run(sw.sync_ransomwhere(db))
        labels = sorted(r.label for r in db.query(RiskLabel).all())
    finally:
        db.close()

    assert added == 2
    assert "Ransomware payout address (LockBit)" in labels
    assert "Ransomware payout address (Ransomware)" in labels


def test_ransomwhere_failure_writes_no_snapshot(monkeypatch):
    def boom(req, timeout=None):
        raise OSError("connection reset")

    monkeypatch.setattr("urllib.request.urlopen", boom)

    db = _db()
    try:
        assert _run(sw.sync_ransomwhere(db)) is None
    finally:
        db.close()

    assert _snapshots("Ransomwhere") == 0


# ───────────────────────────── housekeeping ─────────────────────────────

def test_the_slowmist_marker_is_written_on_purpose():
    db = _db()
    try:
        assert _run(sw.sync_slowmist_placeholder(db)) == 0
    finally:
        db.close()

    db = _db()
    try:
        snap = db.query(ListSnapshot).filter(ListSnapshot.source == "SlowMist").one()
        assert snap.record_count == 0
        assert "curated" in (snap.notes or "")
    finally:
        db.close()


def test_free_checks_older_than_the_window_are_deleted_and_paid_ones_kept():
    db = _db()
    old_free = CheckHistory(address="T" + "a" * 33, chain="TRON", risk_score=1, risk_level="SAFE",
                            is_free=True, created_at=utcnow() - timedelta(hours=30))
    fresh_free = CheckHistory(address="T" + "b" * 33, chain="TRON", risk_score=1, risk_level="SAFE",
                              is_free=True, created_at=utcnow())
    old_paid = CheckHistory(address="T" + "c" * 33, chain="TRON", risk_score=1, risk_level="SAFE",
                            is_free=False, created_at=utcnow() - timedelta(hours=30))
    db.add_all([old_free, fresh_free, old_paid])
    db.commit()
    try:
        purged = sw.purge_old_free_checks(db)
        left = {r.address for r in db.query(CheckHistory).all()}
    finally:
        db.close()

    assert purged == 1
    assert old_free.address not in left
    assert fresh_free.address in left and old_paid.address in left


# ───────────────────────────── the pass and the loop ─────────────────────────────

def test_a_pass_reports_which_sources_failed(monkeypatch):
    async def ok(db):
        return 3

    async def failed(db):
        return None

    async def placeholder(db):
        return 0

    monkeypatch.setattr(sw, "sync_ofac", ok)
    monkeypatch.setattr(sw, "sync_scamsniffer", failed)
    monkeypatch.setattr(sw, "sync_defillama_hacks", ok)
    monkeypatch.setattr(sw, "sync_ransomwhere", failed)
    monkeypatch.setattr(sw, "sync_slowmist_placeholder", placeholder)
    monkeypatch.setattr(sw, "purge_old_free_checks", lambda db, hours=24: 4)

    summary = _run(sw.run_sync_once())

    assert summary == {"OFAC": 3, "ScamSniffer": "failed", "DefiLlama": 3,
                       "Ransomwhere": "failed", "purged_free": 4}


def test_a_pass_closes_its_session_even_when_a_source_explodes(monkeypatch):
    closed = []

    class Session:
        def close(self):
            closed.append(1)

    monkeypatch.setattr(sw, "SessionLocal", lambda: Session())

    async def boom(db):
        raise RuntimeError("everything is down")

    monkeypatch.setattr(sw, "sync_ofac", boom)

    with pytest.raises(RuntimeError):
        _run(sw.run_sync_once())

    assert closed == [1]


def test_the_worker_loop_survives_a_failed_pass(monkeypatch):
    import asyncio

    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("feed is down")
        raise asyncio.CancelledError

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(sw, "run_sync_once", flaky)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    with pytest.raises(asyncio.CancelledError):
        _run(sw.worker_loop(interval_seconds=0))

    assert len(calls) == 2  # the first pass failed, the loop came back for more


def test_the_sync_module_no_longer_creates_schema():
    """Schema is Alembic's. create_all() here raced `alembic upgrade head`."""
    import database

    assert not hasattr(sw, "init_db")  # not even imported
    assert database.init_db is not None  # still available for scripts


def test_the_worker_waits_for_the_migrations_container():
    """compose: aml-worker must depend on the API container being healthy."""
    import yaml

    compose = Path(sw.__file__).resolve().parents[2] / "docker-compose.yml"
    data = yaml.safe_load(compose.read_text(encoding="utf-8"))
    worker = data["services"]["aml-worker"]

    assert worker["depends_on"]["aml-backend"]["condition"] == "service_healthy"
