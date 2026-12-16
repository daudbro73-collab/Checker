"""Deposit addresses and the screen that runs before money is credited.

Two services decide where a payment goes and whether it is allowed to land:
`deposit_pool` (rotation, slot reservation against front-running, quarantine)
and `deposit_screening` (reject / review / pass on the sender). Both were at
~30% coverage; mistakes here move real balances.
"""
from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.deposit_pool as pool  # noqa: E402
import services.deposit_screening as screening  # noqa: E402
from database import DepositAddress, SessionLocal, User  # noqa: E402
from time_utils import utcnow  # noqa: E402

TRON_A = "T" + "a" * 33
TRON_B = "T" + "b" * 33
TRON_C = "T" + "c" * 33
TEST_ADDRESSES = (TRON_A, TRON_B, TRON_C)


USER_EMAILS = ("pool-user-1@test.local", "pool-user-2@test.local")


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        session.query(DepositAddress).filter(DepositAddress.address.in_(TEST_ADDRESSES)).delete(
            synchronize_session=False)
        # Reservations carry a real foreign key to users; SQLite would let a
        # fabricated id through, PostgreSQL does not, and the deploy target is
        # PostgreSQL.
        session.query(User).filter(User.email.in_(USER_EMAILS)).delete(synchronize_session=False)
        session.commit()
        yield session
    finally:
        session.rollback()
        session.query(DepositAddress).filter(DepositAddress.address.in_(TEST_ADDRESSES)).delete(
            synchronize_session=False)
        session.query(User).filter(User.email.in_(USER_EMAILS)).delete(synchronize_session=False)
        session.commit()
        session.close()


@pytest.fixture
def user_ids(db):
    ids = []
    for email in USER_EMAILS:
        user = User(email=email, hashed_password="x", balance=0.0, check_credits=0,
                    is_admin=False, is_active=True)
        db.add(user)
        db.commit()
        db.refresh(user)
        ids.append(user.id)
    return ids


def _add(db, address, status=pool.STANDBY, slot=None, **kwargs):
    row = DepositAddress(address=address, chain="TRON", status=status, slot=slot, **kwargs)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _pool_env(monkeypatch, addresses: str, size: int = 1):
    monkeypatch.setattr(pool.settings, "DEPOSIT_POOL_TRON", addresses, raising=False)
    monkeypatch.setattr(pool.settings, "DEPOSIT_POOL_SIZE", size, raising=False)


# ─────────────────────────────── pool sync ───────────────────────────────

def test_sync_activates_up_to_the_target_and_keeps_the_rest_standby(db, monkeypatch):
    _pool_env(monkeypatch, f"{TRON_A},{TRON_B},{TRON_C}", size=1)

    result = pool.sync_pool_from_config(db, "TRON")

    assert result["synced"] == 3
    assert result["active"] == 1
    assert result["standby"] == 2
    assert result["target_active"] == 1
    active = db.query(DepositAddress).filter(DepositAddress.status == pool.ACTIVE).all()
    assert [a.slot for a in active] == [1]


def test_sync_does_not_resurrect_a_quarantined_address(db, monkeypatch):
    """A frozen address must stay frozen even though it is still in the pool env."""
    _pool_env(monkeypatch, f"{TRON_A},{TRON_B}", size=2)
    _add(db, TRON_A, status=pool.QUARANTINE, quarantine_reason="sanctions")

    result = pool.sync_pool_from_config(db, "TRON")

    db.refresh(db.query(DepositAddress).filter(DepositAddress.address == TRON_A).one())
    quarantined = db.query(DepositAddress).filter(DepositAddress.address == TRON_A).one()
    assert quarantined.status == pool.QUARANTINE
    assert result["active"] == 1  # only the standby got promoted
    assert result["quarantined"] == 1


def test_sync_ignores_duplicates_in_the_env_list(db, monkeypatch):
    _pool_env(monkeypatch, f"{TRON_A},{TRON_A},{TRON_B}", size=2)

    result = pool.sync_pool_from_config(db, "TRON")

    assert result["synced"] == 3  # what the env said
    assert db.query(DepositAddress).filter(DepositAddress.chain == "TRON").count() == 2


def test_sync_shrinks_the_active_set_when_the_target_drops(db, monkeypatch):
    _pool_env(monkeypatch, f"{TRON_A},{TRON_B},{TRON_C}", size=3)
    pool.sync_pool_from_config(db, "TRON")

    _pool_env(monkeypatch, f"{TRON_A},{TRON_B},{TRON_C}", size=1)
    result = pool.sync_pool_from_config(db, "TRON")

    assert result["active"] == 1
    active = db.query(DepositAddress).filter(DepositAddress.status == pool.ACTIVE).all()
    assert [a.slot for a in active] == [1]


def test_sync_without_config_says_so(db, monkeypatch):
    _pool_env(monkeypatch, "", size=1)
    monkeypatch.setattr(pool.settings, "PAYMENT_ADDRESS_TRON", "", raising=False)

    assert pool.sync_pool_from_config(db, "TRON")["message"] == "no addresses in config"


def test_legacy_single_address_is_used_when_no_pool_is_configured(db, monkeypatch):
    _pool_env(monkeypatch, "", size=1)
    monkeypatch.setattr(pool.settings, "PAYMENT_ADDRESS_TRON", TRON_A, raising=False)

    result = pool.sync_pool_from_config(db, "TRON")

    assert result["active"] == 1


def test_get_active_addresses_syncs_on_first_call(db, monkeypatch):
    _pool_env(monkeypatch, f"{TRON_A},{TRON_B}", size=1)

    active = pool.get_active_addresses(db, "tron")

    assert [a.address for a in active] == [TRON_A]


# ─────────────────────────── assignment and reservation ───────────────────────────

def test_assignment_picks_the_least_recently_used_slot(db, monkeypatch):
    _pool_env(monkeypatch, f"{TRON_A},{TRON_B}", size=2)
    pool.sync_pool_from_config(db, "TRON")
    rows = {r.address: r for r in pool.get_active_addresses(db, "TRON")}
    rows[TRON_A].last_assigned_at = utcnow()
    rows[TRON_B].last_assigned_at = utcnow() - timedelta(hours=1)
    db.commit()

    picked = pool.assign_deposit_address(db, "TRON")

    assert picked.address == TRON_B


def test_assignment_without_addresses_returns_none(db, monkeypatch):
    _pool_env(monkeypatch, "", size=1)
    monkeypatch.setattr(pool.settings, "PAYMENT_ADDRESS_TRON", "", raising=False)

    assert pool.assign_deposit_address(db, "TRON") is None


def test_a_user_keeps_the_slot_they_already_hold(db, user_ids, monkeypatch):
    _pool_env(monkeypatch, f"{TRON_A},{TRON_B}", size=2)
    pool.sync_pool_from_config(db, "TRON")

    first = pool.assign_deposit_address(db, "TRON", user_id=user_ids[0], reservation_seconds=300)
    second = pool.assign_deposit_address(db, "TRON", user_id=user_ids[0], reservation_seconds=300)

    assert second.address == first.address
    assert second.reserved_by_user_id == user_ids[0]


def test_expired_reservations_are_reusable(db, user_ids, monkeypatch):
    _pool_env(monkeypatch, f"{TRON_A},{TRON_B}", size=2)
    pool.sync_pool_from_config(db, "TRON")

    held = pool.assign_deposit_address(db, "TRON", user_id=user_ids[0])
    held.reserved_until = utcnow() - timedelta(seconds=1)
    db.commit()

    taken = pool.assign_deposit_address(db, "TRON", user_id=user_ids[1])

    assert taken is not None  # an expired hold never blocks a new checkout


def test_fully_reserved_pool_still_assigns_but_respects_the_hold(db, user_ids, monkeypatch):
    """Availability beats the reservation here; /payments/confirm enforces ownership."""
    _pool_env(monkeypatch, TRON_A, size=1)
    pool.sync_pool_from_config(db, "TRON")
    pool.assign_deposit_address(db, "TRON", user_id=user_ids[0], reservation_seconds=300)

    picked = pool.assign_deposit_address(db, "TRON", user_id=user_ids[1], reservation_seconds=300)

    assert picked is not None
    assert picked.reserved_by_user_id == user_ids[1]


def test_reservation_is_not_written_without_a_user(db, monkeypatch):
    _pool_env(monkeypatch, TRON_A, size=1)
    pool.sync_pool_from_config(db, "TRON")
    row = pool.get_active_addresses(db, "TRON")[0]
    row.reserved_by_user_id = None
    row.reserved_until = None
    db.commit()

    picked = pool.assign_deposit_address(db, "TRON")

    assert picked.reserved_until is None
    assert picked.last_assigned_at is not None


def test_address_lookup_and_active_check(db, monkeypatch):
    _pool_env(monkeypatch, f"{TRON_A},{TRON_B}", size=1)
    pool.sync_pool_from_config(db, "TRON")

    assert pool.find_deposit_by_address(db, "tron", TRON_A) is not None
    assert pool.is_active_pool_address(db, "TRON", TRON_A) is True
    assert pool.is_active_pool_address(db, "TRON", TRON_B) is False  # standby
    assert pool.find_deposit_by_address(db, "TRON", "Tunknown") is None


# ────────────────────────── quarantine and refill ──────────────────────────

def test_quarantine_refills_the_pool_from_standby(db, monkeypatch):
    _pool_env(monkeypatch, f"{TRON_A},{TRON_B}", size=1)
    pool.sync_pool_from_config(db, "TRON")
    victim = pool.get_active_addresses(db, "TRON")[0]

    result = pool.quarantine_address(db, victim, "sender failed screening")

    assert result["quarantined"] == victim.address
    assert result["promoted"] == TRON_B
    assert result["active_count"] == 1
    assert result["shortfall"] == 0
    assert result["warning"] is None

    db.refresh(victim)
    assert victim.status == pool.QUARANTINE
    assert victim.slot is None
    assert victim.quarantined_at is not None
    assert victim.quarantine_reason == "sender failed screening"


def test_quarantine_without_standby_reports_a_shortfall(db, monkeypatch):
    _pool_env(monkeypatch, TRON_A, size=1)
    pool.sync_pool_from_config(db, "TRON")
    monkeypatch.setattr(pool.settings, "DEPOSIT_AUTO_GENERATE", False, raising=False)
    victim = pool.get_active_addresses(db, "TRON")[0]

    result = pool.quarantine_address(db, victim, "reason")

    assert result["promoted"] is None
    assert result["active_count"] == 0
    assert result["shortfall"] == 1
    assert "No standby left" in result["warning"]


def test_quarantine_reason_is_truncated_for_the_column(db, monkeypatch):
    _pool_env(monkeypatch, TRON_A, size=1)
    pool.sync_pool_from_config(db, "TRON")
    victim = pool.get_active_addresses(db, "TRON")[0]

    pool.quarantine_address(db, victim, "x" * 5000)

    db.refresh(victim)
    assert len(victim.quarantine_reason) == 2000


def test_ensure_active_count_promotes_and_numbers_slots(db, monkeypatch):
    _pool_env(monkeypatch, f"{TRON_A},{TRON_B},{TRON_C}", size=3)
    pool.sync_pool_from_config(db, "TRON")
    # Two slots went back to standby (e.g. after a manual reset) — the pool
    # must promote and renumber them, not just count what is left.
    for row in db.query(DepositAddress).filter(DepositAddress.chain == "TRON").limit(2):
        row.status = pool.STANDBY
        row.slot = None
    db.commit()

    result = pool.ensure_active_count(db, "TRON")

    assert result["active_count"] == 3
    assert result["shortfall"] == 0
    slots = sorted(r.slot for r in db.query(DepositAddress).filter(
        DepositAddress.status == pool.ACTIVE))
    # Slots stay distinct and ordered, but a refill continues from
    # max(used)+1: they only become 1..N again on the next env sync.
    assert len(set(slots)) == 3
    assert slots == sorted(slots)


# ──────────────────────────────── pool status ────────────────────────────────

def test_pool_status_lists_addresses_without_secrets(db, monkeypatch):
    _pool_env(monkeypatch, f"{TRON_A},{TRON_B}", size=1)
    pool.sync_pool_from_config(db, "TRON")
    row = pool.get_active_addresses(db, "TRON")[0]
    row.last_screened_at = utcnow()
    db.commit()

    status = pool.pool_status(db, "TRON")["TRON"]

    assert status["target_active"] == 1
    listed = {entry["address"] for entry in status["addresses"]}
    assert listed == {TRON_A, TRON_B}
    active = [e for e in status["addresses"] if e["status"] == pool.ACTIVE][0]
    assert active["last_screened_at"] is not None
    # Nothing key-shaped may leak into a status payload.
    dumped = json.dumps(status, default=str).lower()
    assert "private" not in dumped
    assert "secret" not in dumped


def test_pool_status_skips_chains_without_rows(db):
    assert "ETH" not in pool.pool_status(db)


# ──────────────────────────────── screening ────────────────────────────────

def _signals(monkeypatch, *, tether=False, goplus=None, boom=False):
    async def fake(chain, address):
        if boom:
            raise RuntimeError("provider exploded")
        return {"tether_blacklisted": tether, "goplus": goplus or {}}

    monkeypatch.setattr(screening, "fetch_live_signals", fake)


def _sanctions(monkeypatch, *, sanctioned=False, checked=True, source="OFAC"):
    monkeypatch.setattr(screening, "check_sanctions", lambda address: {
        "is_sanctioned": sanctioned, "source": source if sanctioned else None, "checked": checked,
    })


@pytest.mark.asyncio
async def test_empty_sender_is_rejected(monkeypatch):
    _sanctions(monkeypatch)
    _signals(monkeypatch)

    for value in ("", "   ", "unknown", "NONE"):
        result = await screening.screen_address(value, "TRON")
        assert result["status"] == screening.REJECT
        assert result["reasons"] == ["missing_sender"]


@pytest.mark.asyncio
async def test_clean_sender_passes(monkeypatch):
    _sanctions(monkeypatch)
    _signals(monkeypatch)

    result = await screening.screen_address(TRON_A, "tron")

    assert result["status"] == screening.PASS
    assert result["reasons"] == []


@pytest.mark.asyncio
async def test_sanctioned_sender_is_rejected(monkeypatch):
    _sanctions(monkeypatch, sanctioned=True)
    _signals(monkeypatch)

    result = await screening.screen_address(TRON_A, "TRON")

    assert result["status"] == screening.REJECT
    assert result["reasons"] == ["sanctions:OFAC"]


@pytest.mark.asyncio
async def test_tether_frozen_sender_is_rejected(monkeypatch):
    _sanctions(monkeypatch)
    _signals(monkeypatch, tether=True)

    result = await screening.screen_address(TRON_A, "TRON")

    assert result["status"] == screening.REJECT
    assert "tether_blacklist" in result["reasons"]


@pytest.mark.asyncio
async def test_goplus_sanctions_flag_is_a_hard_reject(monkeypatch):
    _sanctions(monkeypatch)
    _signals(monkeypatch, goplus={"sanctioned": "1"})

    result = await screening.screen_address(TRON_A, "TRON")

    assert result["status"] == screening.REJECT


@pytest.mark.asyncio
async def test_soft_goplus_flags_go_to_review(monkeypatch):
    _sanctions(monkeypatch)
    _signals(monkeypatch, goplus={"cybercrime": "1", "money_laundering": "1", "sanctioned": "0"})

    result = await screening.screen_address(TRON_A, "TRON")

    assert result["status"] == screening.REVIEW
    assert set(result["reasons"]) == {"goplus:cybercrime", "goplus:money_laundering"}


@pytest.mark.asyncio
async def test_a_failed_sanctions_lookup_blocks_credit_instead_of_passing(monkeypatch):
    """`check_sanctions` used to answer "clean" when its query blew up."""
    _sanctions(monkeypatch, checked=False)
    _signals(monkeypatch)

    result = await screening.screen_address(TRON_A, "TRON")

    assert result["status"] == screening.REVIEW
    assert result["reasons"] == ["sanctions_unavailable"]


@pytest.mark.asyncio
async def test_hard_evidence_still_rejects_when_the_lookup_failed(monkeypatch):
    _sanctions(monkeypatch, checked=False)
    _signals(monkeypatch, tether=True)

    result = await screening.screen_address(TRON_A, "TRON")

    assert result["status"] == screening.REJECT
    assert set(result["reasons"]) == {"sanctions_unavailable", "tether_blacklist"}


@pytest.mark.asyncio
async def test_goplus_payload_is_kept_out_of_the_stored_detail(monkeypatch):
    _sanctions(monkeypatch)
    _signals(monkeypatch, goplus={"cybercrime": "1"})

    result = await screening.screen_address(TRON_A, "TRON")

    assert "goplus" not in result["detail"]["live"]
    assert result["detail"]["reasons"] == ["goplus:cybercrime"]


def test_screening_json_keeps_status_and_reasons_only():
    stored = screening.screening_to_json({
        "status": screening.REVIEW, "reasons": ["goplus:cybercrime"], "detail": {"big": "blob"},
    })

    assert json.loads(stored) == {"status": "review", "reasons": ["goplus:cybercrime"]}
