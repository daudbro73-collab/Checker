"""The daily treasury screen: what it must never call "clean".

This job's only output that matters is the word `sweep_ready` — it is what tells
an operator that a deposit address may be swept into treasury. Three states used
to collapse into it:

* a sender the screener sends to manual review (GoPlus flags, sanctions or
  Tether lookups that did not answer);
* an explorer that failed to return the inbound transfer list, which arrived as
  an empty list;
* a balance read that failed, which arrived as 0.0.

Each has a test below, phrased as "must not be sweep_ready".
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from database import DepositAddress, DepositSweepLog, Payment, SessionLocal  # noqa: E402
from services import treasury_worker as tw  # noqa: E402

TRON = "T" + "q" * 33


@pytest.fixture(autouse=True)
def _clean_pool():
    """Deposit addresses leak between tests: the pool sits in one shared DB."""
    def wipe():
        db = SessionLocal()
        try:
            db.query(DepositSweepLog).delete()
            # Payments point at deposit addresses and PostgreSQL enforces that
            # FK (SQLite does not), so detach them before dropping the pool.
            db.query(Payment).filter(Payment.deposit_address_id.isnot(None)).update(
                {"deposit_address_id": None}, synchronize_session=False)
            db.query(DepositAddress).delete()
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    wipe()
    yield
    wipe()


def _deposit(status="active", balance=None, chain="TRON", address=TRON):
    db = SessionLocal()
    dep = DepositAddress(
        address=address,
        chain=chain,
        status=status,
        balance_usdt=balance,
    )
    db.add(dep)
    db.commit()
    db.refresh(dep)
    ident = dep.id
    db.close()
    return ident


def _wire(monkeypatch, *, balance=10.0, inbound=(), screens=None, treasury="TTREASURY"):
    """Point the worker at fake chain data and a scripted screener."""
    async def fake_balance(chain, address):
        return balance

    async def fake_inbound(chain, address, limit=30):
        return None if inbound is None else list(inbound)

    async def fake_screen(address, chain):
        if screens and address in screens:
            return screens[address]
        return {"status": "pass", "reasons": []}

    monkeypatch.setattr(tw.ChainService, "get_usdt_balance_optional", fake_balance)
    monkeypatch.setattr(tw.ChainService, "get_usdt_inbound_transfers_optional", fake_inbound)
    monkeypatch.setattr(tw, "screen_address", fake_screen)
    monkeypatch.setattr(tw.settings, "TREASURY_ADDRESS_TRON", treasury, raising=False)
    monkeypatch.setattr(tw.settings, "TREASURY_ADDRESS_ETH", treasury, raising=False)


class _Log:
    """A detached copy of the audit row, readable after the session closes."""

    def __init__(self, log):
        self.action = log.action
        self.screening_result = log.screening_result
        self.detail = log.detail
        self.balance_usdt = float(log.balance_usdt or 0)
        self.deposit_address_id = log.deposit_address_id


def _run(deposit_id):
    import asyncio

    db = SessionLocal()
    try:
        dep = db.get(DepositAddress, deposit_id)
        return _Log(asyncio.run(tw.screen_deposit_address(db, dep)))
    finally:
        db.close()


def _deposit_state(deposit_id):
    db = SessionLocal()
    try:
        dep = db.get(DepositAddress, deposit_id)
        return {
            "status": dep.status,
            "balance": float(dep.balance_usdt or 0),
            "last_sweep_at": dep.last_sweep_at,
            "last_screened_at": dep.last_screened_at,
        }
    finally:
        db.close()


# ───────────────────────────── clean path ─────────────────────────────

def test_a_clean_funded_address_is_ready_to_sweep(monkeypatch):
    _wire(monkeypatch, balance=42.5, inbound=[{"sender": "TCLEAN1", "amount": 42.5}])
    dep_id = _deposit()

    log = _run(dep_id)

    assert log.action == "sweep_ready"
    assert log.screening_result == "pass"
    assert "42.5" in log.detail and "TTREASURY" in log.detail
    assert _deposit_state(dep_id)["last_sweep_at"] is not None


def test_an_empty_wallet_has_nothing_to_sweep(monkeypatch):
    _wire(monkeypatch, balance=0.0)
    dep_id = _deposit()

    log = _run(dep_id)

    assert log.action == "no_balance"
    assert _deposit_state(dep_id)["last_sweep_at"] is None


def test_without_a_treasury_address_the_sweep_stays_manual(monkeypatch):
    _wire(monkeypatch, balance=5.0, treasury="")
    dep_id = _deposit()

    log = _run(dep_id)

    assert log.action == "manual_sweep"
    assert _deposit_state(dep_id)["last_sweep_at"] is None


def test_the_same_sender_is_screened_once(monkeypatch):
    calls = []

    async def counting_screen(address, chain):
        calls.append(address)
        return {"status": "pass", "reasons": []}

    _wire(monkeypatch, balance=1.0,
          inbound=[{"sender": "TSAME"}, {"sender": "TSAME"}, {"sender": "TOTHER"}])
    monkeypatch.setattr(tw, "screen_address", counting_screen)
    dep_id = _deposit()

    _run(dep_id)

    assert calls == ["TSAME", "TOTHER"]  # no double-charging an explorer call


# ───────────────────────────── hard stop ─────────────────────────────

def test_a_rejected_sender_quarantines_the_whole_address(monkeypatch):
    _wire(monkeypatch, balance=100.0,
          inbound=[{"sender": "TDIRTY"}],
          screens={"TDIRTY": {"status": "reject", "reasons": ["sanctions:OFAC"]}})
    dep_id = _deposit()

    log = _run(dep_id)

    assert log.action == "quarantined"
    assert log.screening_result == "quarantine"
    state = _deposit_state(dep_id)
    assert state["status"] == "quarantine"
    assert state["last_sweep_at"] is None
    detail = json.loads(log.detail)
    assert "sanctions:OFAC" in detail["reasons"]


def test_a_reject_anywhere_outranks_a_review_elsewhere(monkeypatch):
    _wire(monkeypatch, balance=100.0,
          inbound=[{"sender": "TREVIEW"}, {"sender": "TDIRTY"}],
          screens={
              "TREVIEW": {"status": "review", "reasons": ["goplus:money_laundering"]},
              "TDIRTY": {"status": "reject", "reasons": ["tether_blacklist"]},
          })
    dep_id = _deposit()

    assert _run(dep_id).action == "quarantined"


# ───────────────────────────── must not become "sweep_ready" ─────────────────────────

def test_a_review_sender_blocks_the_sweep(monkeypatch):
    """A GoPlus money-laundering flag is not a pass.

    The screener returns "review" for soft signals and for lookups that never
    answered; the treasury job only compared against "reject", so a flagged
    sender produced the word `sweep_ready` on a funded deposit address.
    """
    _wire(monkeypatch, balance=100.0,
          inbound=[{"sender": "TFLAGGED"}],
          screens={"TFLAGGED": {"status": "review", "reasons": ["goplus:money_laundering"]}})
    dep_id = _deposit()

    log = _run(dep_id)

    assert log.action == "review"
    assert log.screening_result == "review"
    assert "goplus:money_laundering" in log.detail
    state = _deposit_state(dep_id)
    assert state["last_sweep_at"] is None
    assert state["status"] == "active"  # review must not burn the slot


def test_an_unreadable_transfer_list_is_not_an_empty_one(monkeypatch):
    """The explorer failing must not read as "nobody sent funds here"."""
    _wire(monkeypatch, balance=100.0, inbound=None)
    dep_id = _deposit()

    log = _run(dep_id)

    assert log.action == "screening_unavailable"
    assert log.screening_result == "unknown"
    assert _deposit_state(dep_id)["last_sweep_at"] is None


def test_an_unreadable_balance_is_not_a_zero_balance(monkeypatch):
    _wire(monkeypatch, balance=None, inbound=[{"sender": "TCLEAN"}])
    dep_id = _deposit(balance=7.5)

    log = _run(dep_id)

    assert log.action == "balance_unknown"
    assert _deposit_state(dep_id)["last_sweep_at"] is None
    assert _deposit_state(dep_id)["balance"] == 7.5  # not overwritten with 0


# ───────────────────────────── the whole pass ─────────────────────────────

def _wire_pass(monkeypatch, results_by_address):
    monkeypatch.setattr(tw, "sync_all_pools", lambda db: {"TRON": {"active": 1}})

    async def fake_balance(chain, address):
        return results_by_address[address]["balance"]

    async def fake_inbound(chain, address, limit=30):
        return results_by_address[address]["inbound"]

    async def fake_screen(address, chain):
        return {"status": "pass", "reasons": []}

    monkeypatch.setattr(tw.ChainService, "get_usdt_balance_optional", fake_balance)
    monkeypatch.setattr(tw.ChainService, "get_usdt_inbound_transfers_optional", fake_inbound)
    monkeypatch.setattr(tw, "screen_address", fake_screen)
    monkeypatch.setattr(tw.settings, "TREASURY_ADDRESS_TRON", "TTREASURY", raising=False)


def test_a_pass_counts_clean_review_and_blocked_separately(monkeypatch):
    clean = "T" + "a" * 33
    flagged = "T" + "b" * 33
    broken = "T" + "c" * 33
    _deposit(address=clean)
    _deposit(address=flagged)
    _deposit(address=broken)

    monkeypatch.setattr(tw, "sync_all_pools", lambda db: {"TRON": {"active": 3}})

    async def fake_balance(chain, address):
        return 10.0

    async def fake_inbound(chain, address, limit=30):
        if address == broken:
            return None
        return [{"sender": "T" + address[1:7] + "f" * 20}]

    async def fake_screen(address, chain):
        if address.startswith("T" + "b" * 6):
            return {"status": "review", "reasons": ["sanctions_unavailable"]}
        return {"status": "pass", "reasons": []}

    monkeypatch.setattr(tw.ChainService, "get_usdt_balance_optional", fake_balance)
    monkeypatch.setattr(tw.ChainService, "get_usdt_inbound_transfers_optional", fake_inbound)
    monkeypatch.setattr(tw, "screen_address", fake_screen)
    monkeypatch.setattr(tw.settings, "TREASURY_ADDRESS_TRON", "TTREASURY", raising=False)

    import asyncio

    report = asyncio.run(tw.run_daily_treasury_screen())

    assert report["ok"] is True
    assert report["screened"] == 3
    assert report["sweep_ready"] == 1
    assert report["blocked"] == 2
    assert report["quarantined"] == 0
    assert report["sync"] == {"TRON": {"active": 3}}
    actions = {r["address"]: r["action"] for r in report["results"]}
    assert actions[clean] == "sweep_ready"
    assert actions[flagged] == "review"
    assert actions[broken] == "screening_unavailable"


def test_an_empty_quarantine_is_skipped_but_a_blank_balance_is_rescreened(monkeypatch):
    empty = "T" + "d" * 33
    unknown = "T" + "e" * 33
    _deposit(status="quarantine", balance=0, address=empty)
    _deposit(status="quarantine", balance=0, address=unknown)
    monkeypatch.setattr(tw, "sync_all_pools", lambda db: {})

    async def fake_balance(chain, address):
        return 0.0 if address == empty else None

    async def fake_inbound(chain, address, limit=30):
        return []

    monkeypatch.setattr(tw.ChainService, "get_usdt_balance_optional", fake_balance)
    monkeypatch.setattr(tw.ChainService, "get_usdt_inbound_transfers_optional", fake_inbound)
    monkeypatch.setattr(tw.settings, "TREASURY_ADDRESS_TRON", "TTREASURY", raising=False)

    import asyncio

    report = asyncio.run(tw.run_daily_treasury_screen())

    screened = [r["address"] for r in report["results"]]
    assert empty not in screened  # proven empty, nothing to re-screen
    assert unknown in screened  # could not prove it, so it gets screened
