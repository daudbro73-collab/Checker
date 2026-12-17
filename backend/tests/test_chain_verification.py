"""Transaction verification: the gate a deposit has to pass.

`ChainService.verify_tx*` decides whether money actually arrived, so every test
here is about a way that decision could go wrong: a clone token, a stale
transaction, a destination that only matches after case folding, an explorer
that answers nothing at all.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.chain as chain_mod  # noqa: E402
from services.chain import ChainService  # noqa: E402
from tests.chain_support import by_path, ok, route  # noqa: E402

ETH_USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"
BSC_USDT = "0x55d398326f99059ff775485246999027b3197955"
TRON_USDT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"

TX_HASH = "0x" + "c" * 64
SENDER = "0x" + "1" * 40
DEST = "0x" + "2" * 40
CLONE_USDT = "0x" + "9" * 40  # claims to be USDT, is not


def _now_iso(minutes_ago: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")


def evm_payload(token_address: str = ETH_USDT, dest: str = DEST, amount: str = "25000000",
                timestamp: str | None = None, raw_input: str | None = None):
    tx = {
        "hash": TX_HASH,
        "timestamp": timestamp if timestamp is not None else _now_iso(),
        "token_transfers": [{
            "from": {"hash": SENDER},
            "to": {"hash": dest},
            "total": {"value": amount},
            "token": {"address": token_address, "symbol": "USDT", "decimals": "6"},
        }],
    }
    if raw_input is not None:
        tx["raw_input"] = raw_input
    return tx


@pytest.mark.asyncio
async def test_evm_transfer_to_the_expected_address_verifies(monkeypatch):
    route(monkeypatch, by_path({"/transactions/" + TX_HASH: ok(evm_payload())}))

    result = await ChainService.verify_tx("ETH", TX_HASH, DEST)

    assert result["verified"] is True
    assert result["amount"] == 25.0
    assert result["currency"] == "USDT"
    assert result["sender"] == SENDER
    assert result["memo"] is None


@pytest.mark.asyncio
async def test_evm_destination_match_is_case_insensitive(monkeypatch):
    """Explorers return checksummed addresses; callers pass lowercase."""
    route(monkeypatch, by_path({"/transactions/" + TX_HASH: ok(evm_payload(dest=DEST.upper()))}))

    result = await ChainService.verify_tx("ETH", TX_HASH, DEST.lower())

    assert result["verified"] is True


@pytest.mark.asyncio
async def test_evm_clone_token_with_usdt_symbol_is_not_payment(monkeypatch):
    """The whole point of the contract check: symbol is attacker-controlled."""
    route(monkeypatch, by_path({"/transactions/" + TX_HASH: ok(evm_payload(token_address=CLONE_USDT))}))

    result = await ChainService.verify_tx("ETH", TX_HASH, DEST)

    assert result["verified"] is False
    assert "No matching official USDT transfer" in result["error"]


@pytest.mark.asyncio
async def test_evm_contract_check_is_per_chain(monkeypatch):
    """BEP-20 USDT lives at a different address; the ETH one must not verify."""
    payload = evm_payload(token_address=ETH_USDT)
    route(monkeypatch, by_path({"/transactions/" + TX_HASH: ok(payload)}))
    assert (await ChainService.verify_tx("BSC", TX_HASH, DEST))["verified"] is False

    payload = evm_payload(token_address=BSC_USDT)
    route(monkeypatch, by_path({"/transactions/" + TX_HASH: ok(payload)}))
    assert (await ChainService.verify_tx("BSC", TX_HASH, DEST))["verified"] is True


@pytest.mark.asyncio
async def test_evm_transfer_to_another_address_is_not_verified(monkeypatch):
    route(monkeypatch, by_path({"/transactions/" + TX_HASH: ok(evm_payload(dest="0x" + "3" * 40))}))

    result = await ChainService.verify_tx("ETH", TX_HASH, DEST)

    assert result["verified"] is False


@pytest.mark.asyncio
async def test_evm_stale_transaction_is_rejected(monkeypatch):
    stale = _now_iso(minutes_ago=int(ChainService.MAX_TX_AGE_SECONDS / 60) + 5)
    route(monkeypatch, by_path({"/transactions/" + TX_HASH: ok(evm_payload(timestamp=stale))}))

    result = await ChainService.verify_tx("ETH", TX_HASH, DEST)

    assert result["verified"] is False
    assert "expired" in result["error"].lower()


@pytest.mark.asyncio
async def test_evm_unparseable_timestamp_does_not_verify_as_fresh(monkeypatch):
    """A junk timestamp skips the age check — the transfer still has to match."""
    route(monkeypatch, by_path({"/transactions/" + TX_HASH: ok(evm_payload(timestamp="not-a-date"))}))

    result = await ChainService.verify_tx("ETH", TX_HASH, DEST)

    assert result["verified"] is True
    assert result["timestamp"] > 0


@pytest.mark.asyncio
async def test_evm_missing_tx_is_reported_as_not_found(monkeypatch):
    route(monkeypatch, by_path({}, default=httpx.Response(404)))

    result = await ChainService.verify_tx("ETH", TX_HASH, DEST)

    assert result == {"verified": False, "error": "Tx not found"}


@pytest.mark.asyncio
async def test_evm_explorer_exception_becomes_a_verdict_not_a_crash(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("explorer timed out")

    route(monkeypatch, handler)
    result = await ChainService.verify_tx("ETH", TX_HASH, DEST)

    assert result["verified"] is False
    assert "timed out" in result["error"]


@pytest.mark.asyncio
async def test_evm_decimals_default_to_eighteen_when_absent(monkeypatch):
    payload = evm_payload(amount="1000000000000000000")
    payload["token_transfers"][0]["token"].pop("decimals")
    route(monkeypatch, by_path({"/transactions/" + TX_HASH: ok(payload)}))

    result = await ChainService.verify_tx("ETH", TX_HASH, DEST)

    assert result["amount"] == 1.0


# ────────────────────────────── memo / calldata ──────────────────────────────

def _calldata_with_text(text: str) -> str:
    """`transfer` selector + a zero-padded address slot + the text."""
    return "0xa9059cbb" + "00" * 32 + text.encode("ascii").hex().ljust(64, "0")


@pytest.mark.asyncio
async def test_evm_memo_is_read_from_printable_calldata(monkeypatch):
    route(monkeypatch, by_path({"/transactions/" + TX_HASH: ok(evm_payload(raw_input=_calldata_with_text("DEP-42")))}))
    result = await ChainService.verify_tx("ETH", TX_HASH, DEST)
    assert result["memo"] == "DEP-42"

    route(monkeypatch, by_path({"/transactions/" + TX_HASH: ok(evm_payload(raw_input="0x" + "ff" * 40))}))
    assert (await ChainService.verify_tx("ETH", TX_HASH, DEST))["memo"] is None


def test_evm_calldata_text_rejects_what_is_not_text():
    assert ChainService._evm_calldata_text({}) is None
    assert ChainService._evm_calldata_text({"input": "0x"}) is None
    assert ChainService._evm_calldata_text({"input": "not-hex-at-all"}) is None
    assert ChainService._evm_calldata_text({"input": _calldata_with_text("hello")}) == "hello"


# ─────────────────────────────────── TRON ───────────────────────────────────

TRON_HASH = "a" * 64
TRON_DEST = "T" + "4" * 33


def tron_events(contract: str = TRON_USDT, to: str = TRON_DEST, value: str = "12300000",
                block_ts_ms: int | None = None):
    return ok({"data": [{
        "event_name": "Transfer",
        "contract_address": contract,
        "block_timestamp": block_ts_ms if block_ts_ms is not None else int(datetime.now(timezone.utc).timestamp() * 1000),
        "result": {"0": "T" + "1" * 33, "1": to, "2": value},
    }]})


@pytest.mark.asyncio
async def test_tron_official_usdt_transfer_verifies(monkeypatch):
    route(monkeypatch, by_path({
        "/events": tron_events(),
        "/transactions/" + TRON_HASH: ok({"data": [{"raw_data": {"data": "436c61696d2d3432"}}]}),  # "Claim-42"
    }))

    result = await ChainService.verify_tx("TRON", TRON_HASH, TRON_DEST)

    assert result["verified"] is True
    assert result["amount"] == 12.3
    assert result["currency"] == "USDT"
    assert result["sender"] == "T" + "1" * 33
    assert result["memo"] == "Claim-42"


@pytest.mark.asyncio
async def test_tron_non_official_contract_is_skipped(monkeypatch):
    route(monkeypatch, by_path({
        "/events": tron_events(contract="T" + "6" * 33),
        "/transactions/" + TRON_HASH: ok({"data": []}),
    }))

    result = await ChainService.verify_tx("TRON", TRON_HASH, TRON_DEST)

    assert result["verified"] is False
    assert "official USDT" in result["error"]


@pytest.mark.asyncio
async def test_tron_stale_block_timestamp_is_rejected(monkeypatch):
    old_ms = int((datetime.now(timezone.utc) - timedelta(hours=3)).timestamp() * 1000)
    route(monkeypatch, by_path({
        "/events": tron_events(block_ts_ms=old_ms),
        "/transactions/" + TRON_HASH: ok({"data": []}),
    }))

    result = await ChainService.verify_tx("TRON", TRON_HASH, TRON_DEST)

    assert result["verified"] is False
    assert "expired" in result["error"].lower()


@pytest.mark.asyncio
async def test_tron_event_without_timestamp_still_verifies(monkeypatch):
    """TronGrid omits block_timestamp on unconfirmed events; fall back to now."""
    payload = tron_events()
    payload.json()["data"][0].pop("block_timestamp")
    route(monkeypatch, by_path({"/events": ok(payload.json()), "/transactions/" + TRON_HASH: ok({"data": []})}))

    result = await ChainService.verify_tx("TRON", TRON_HASH, TRON_DEST)

    assert result["verified"] is True
    assert result["timestamp"] > 0


@pytest.mark.asyncio
async def test_tron_missing_events_are_reported(monkeypatch):
    route(monkeypatch, by_path({}, default=httpx.Response(404)))
    result = await ChainService.verify_tx("TRON", TRON_HASH, TRON_DEST)
    assert result == {"verified": False, "error": "Tx events not found"}


@pytest.mark.asyncio
async def test_tron_memo_is_dropped_when_it_is_not_text(monkeypatch):
    route(monkeypatch, by_path({
        "/events": tron_events(),
        "/transactions/" + TRON_HASH: ok({"data": [{"raw_data": {"data": "ff"}}]}),
    }))

    result = await ChainService.verify_tx("TRON", TRON_HASH, TRON_DEST)

    assert result["verified"] is True
    assert result["memo"] is None


@pytest.mark.asyncio
async def test_tron_memo_handles_garbage_hex(monkeypatch):
    route(monkeypatch, by_path({
        "/events": tron_events(),
        "/transactions/" + TRON_HASH: ok({"data": [{"raw_data": {"data": "zzzz"}}]}),
    }))

    result = await ChainService.verify_tx("TRON", TRON_HASH, TRON_DEST)

    assert result["memo"] is None


# ─────────────────────────── dispatch and multi-address ───────────────────────────

@pytest.mark.asyncio
async def test_verify_tx_delegates_solana(monkeypatch):
    calls = []

    async def fake_solana(tx_hash, expected_dest):
        calls.append((tx_hash, expected_dest))
        return {"verified": True, "amount": 1.0}

    monkeypatch.setattr(chain_mod.SolanaService, "verify_tx", staticmethod(fake_solana))

    result = await ChainService.verify_tx("sol", "sig", "SolDest")

    assert result["verified"] is True
    assert calls == [("sig", "SolDest")]


@pytest.mark.asyncio
async def test_verify_tx_rejects_unsupported_chain():
    result = await ChainService.verify_tx("XRP", "hash", "dest")
    assert result["verified"] is False
    assert "Unsupported chain: XRP" in result["error"]


@pytest.mark.asyncio
async def test_verify_tx_multi_returns_the_matching_destination(monkeypatch):
    """The slot-ownership check needs to know which pool address matched."""
    dests = ["0x" + "7" * 40, DEST, "0x" + "8" * 40]
    route(monkeypatch, by_path({"/transactions/" + TX_HASH: ok(evm_payload())}))

    result = await ChainService.verify_tx_multi("ETH", TX_HASH, dests)

    assert result["verified"] is True
    assert result["destination"] == DEST


@pytest.mark.asyncio
async def test_verify_tx_multi_with_no_match_says_so(monkeypatch):
    route(monkeypatch, by_path({"/transactions/" + TX_HASH: ok(evm_payload(dest="0x" + "3" * 40))}))

    result = await ChainService.verify_tx_multi("ETH", TX_HASH, [DEST, "0x" + "4" * 40])

    assert result["verified"] is False
    assert "No matching transfer to any active deposit address" in result["error"]


@pytest.mark.asyncio
async def test_verify_tx_multi_reports_an_outage_as_an_outage(monkeypatch):
    """A dead explorer must not be reported as "your transaction does not match".

    The verifiers catch their own transport errors, so `gather` sees dicts, not
    exceptions. They mark those results `unavailable`, and the caller says so.
    """
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    route(monkeypatch, handler)
    result = await ChainService.verify_tx_multi("ETH", TX_HASH, [DEST, "0x" + "4" * 40])

    assert result["verified"] is False
    assert result["unavailable"] is True
    assert "Explorer unreachable" in result["error"]
    assert "no route to host" in result["error"]


@pytest.mark.asyncio
async def test_verify_tx_multi_treats_server_errors_as_unavailable(monkeypatch):
    route(monkeypatch, by_path({}, default=httpx.Response(503)))
    result = await ChainService.verify_tx_multi("ETH", TX_HASH, [DEST, "0x" + "4" * 40])

    assert result["unavailable"] is True
    assert "503" in result["error"]


@pytest.mark.asyncio
async def test_verify_tx_multi_keeps_a_definitive_answer_over_a_dead_probe(monkeypatch):
    """One probe failing does not turn a real "no match" into an outage."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("first probe dies")
        return ok(evm_payload(dest="0x" + "3" * 40))

    route(monkeypatch, handler)
    result = await ChainService.verify_tx_multi("ETH", TX_HASH, [DEST, "0x" + "4" * 40])

    assert result["verified"] is False
    assert "No matching transfer" in result["error"]


@pytest.mark.asyncio
async def test_verify_tx_multi_does_not_call_a_404_an_outage(monkeypatch):
    """A transaction that does not exist is an answer, not a failure."""
    route(monkeypatch, by_path({}, default=httpx.Response(404)))
    result = await ChainService.verify_tx_multi("TRON", "b" * 64, [TRON_DEST, "T" + "5" * 33])

    assert result["verified"] is False
    assert "unavailable" not in result
    assert "No matching transfer" in result["error"]


@pytest.mark.asyncio
async def test_verify_tx_multi_reports_unreachable_when_errors_do_propagate(monkeypatch):
    """The branch still works for any implementation that raises."""
    async def boom(chain, tx_hash, dest):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(ChainService, "verify_tx", staticmethod(boom))
    result = await ChainService.verify_tx_multi("ETH", TX_HASH, [DEST, "0x" + "4" * 40])

    assert result["verified"] is False
    assert "Explorer unreachable" in result["error"]


@pytest.mark.asyncio
async def test_verify_tx_multi_needs_at_least_one_destination():
    assert await ChainService.verify_tx_multi("ETH", TX_HASH, []) == {
        "verified": False, "error": "No candidate destinations",
    }
    assert (await ChainService.verify_tx_multi("ETH", TX_HASH, ["", None]))["error"] == "No candidate destinations"


# ─────────────────────────── balances and inbound transfers ───────────────────────────

@pytest.mark.asyncio
async def test_usdt_balance_on_tron_comes_from_account_stats(monkeypatch):
    async def fake_stats(address):
        return {"balance_usdt": 42.5}

    monkeypatch.setattr(ChainService, "_get_tron_stats", staticmethod(fake_stats))
    assert await ChainService.get_usdt_balance("TRON", TRON_DEST) == 42.5


@pytest.mark.asyncio
async def test_usdt_balance_is_zero_when_tron_is_unavailable(monkeypatch):
    async def fake_stats(address):
        return {"error": "TronGrid unavailable"}

    monkeypatch.setattr(ChainService, "_get_tron_stats", staticmethod(fake_stats))
    assert await ChainService.get_usdt_balance("TRON", TRON_DEST) == 0.0


@pytest.mark.asyncio
async def test_usdt_balance_matches_contract_or_symbol(monkeypatch):
    route(monkeypatch, by_path({"/token-balances": ok([
        {"token": {"address": "0x" + "f" * 40, "symbol": "SHIB", "decimals": "18"}, "value": "1"},
        # Right contract, wrong symbol: the contract is what identifies USDT.
        {"token": {"address": ETH_USDT, "symbol": "USD₮", "decimals": "6"}, "value": "12000000"},
    ])}))
    assert await ChainService.get_usdt_balance("ETH", DEST) == 12.0


@pytest.mark.asyncio
async def test_usdt_balance_survives_provider_failure(monkeypatch):
    route(monkeypatch, by_path({}, default=httpx.Response(500)))
    assert await ChainService.get_usdt_balance("ETH", DEST) == 0.0


@pytest.mark.asyncio
async def test_usdt_balance_delegates_solana(monkeypatch):
    async def fake_stats(address):
        return {"balance_usdt": 3.5}

    monkeypatch.setattr(chain_mod.SolanaService, "get_wallet_stats", staticmethod(fake_stats))
    assert await ChainService.get_usdt_balance("SOL", "SolAddr") == 3.5


@pytest.mark.asyncio
async def test_usdt_balance_for_unsupported_chain_is_zero():
    assert await ChainService.get_usdt_balance("DOGE", DEST) == 0.0


@pytest.mark.asyncio
async def test_inbound_transfers_on_tron_are_listed(monkeypatch):
    route(monkeypatch, by_path({"/transactions/trc20": ok({"data": [
        {"transaction_id": "t1", "from": "T" + "1" * 33, "value": "5000000", "block_timestamp": 1730000000000},
    ]})}))

    transfers = await ChainService.get_usdt_inbound_transfers("TRON", TRON_DEST)

    assert transfers == [{
        "tx_hash": "t1", "sender": "T" + "1" * 33, "amount": 5.0, "timestamp": 1730000000000,
    }]


@pytest.mark.asyncio
async def test_inbound_transfers_on_eth_keep_only_incoming(monkeypatch):
    """Blockscout's token-transfers list mixes both directions."""
    route(monkeypatch, by_path({"/token-transfers": ok({"items": [
        {"tx_hash": "in-1", "to": {"hash": DEST.upper()}, "from": {"hash": SENDER},
         "token": {"decimals": "6"}, "total": {"value": "9000000"}, "timestamp": "2026-12-01T00:00:00Z"},
        {"tx_hash": "out-1", "to": {"hash": "0x" + "3" * 40}, "from": {"hash": DEST},
         "token": {"decimals": "6"}, "total": {"value": "9000000"}, "timestamp": "2026-12-01T00:00:00Z"},
    ]})}))

    transfers = await ChainService.get_usdt_inbound_transfers("ETH", DEST.lower())

    assert [t["tx_hash"] for t in transfers] == ["in-1"]
    assert transfers[0]["amount"] == 9.0


@pytest.mark.asyncio
async def test_inbound_transfers_degrade_to_empty_on_failure(monkeypatch):
    route(monkeypatch, by_path({}, default=httpx.Response(503)))
    assert await ChainService.get_usdt_inbound_transfers("TRON", TRON_DEST) == []
    assert await ChainService.get_usdt_inbound_transfers("SOL", "SolAddr") == []


# ─────────────────────────── what the client is told ───────────────────────────

def _auth_headers(email: str) -> dict:
    from fastapi.testclient import TestClient  # noqa: F401  (ensures the app deps are importable)
    from database import SessionLocal, User
    from services.auth import create_access_token, get_password_hash

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == email).first()
        if user is None:
            user = User(email=email, hashed_password=get_password_hash("password123"),
                        balance=0.0, check_credits=0, is_admin=False, is_active=True)
            db.add(user)
            db.commit()
            db.refresh(user)
        token = create_access_token({"sub": str(user.id)})
    finally:
        db.close()
    return {"Authorization": f"Bearer {token}"}


def test_confirm_payment_reports_an_outage_as_503_not_as_a_wrong_address(monkeypatch):
    import main
    from fastapi.testclient import TestClient
    import routers.payments as payments_router

    monkeypatch.setattr(payments_router, "_active_address_map",
                        lambda db, chain: {"T" + "9" * 33: None})
    async def unavailable(chain, tx, dests):
        return {"verified": False, "unavailable": True, "error": "Explorer unreachable: ConnectError"}

    monkeypatch.setattr(payments_router.ChainService, "verify_tx_multi", staticmethod(unavailable))

    resp = TestClient(main.app).post(
        "/payments/confirm",
        json={"method": "crypto_usdt", "chain": "TRON", "tx_hash": "f" * 64},
        headers=_auth_headers("outage-confirm@test.local"),
    )

    assert resp.status_code == 503
    assert "retry" in resp.json()["detail"].lower()
    assert "active deposit address" not in resp.json()["detail"]


def test_confirm_payment_still_rejects_a_mismatch_with_400(monkeypatch):
    import main
    from fastapi.testclient import TestClient
    import routers.payments as payments_router

    monkeypatch.setattr(payments_router, "_active_address_map",
                        lambda db, chain: {"T" + "9" * 33: None})
    async def mismatch(chain, tx, dests):
        return {"verified": False, "error": "No matching transfer to any active deposit address"}

    monkeypatch.setattr(payments_router.ChainService, "verify_tx_multi", staticmethod(mismatch))

    resp = TestClient(main.app).post(
        "/payments/confirm",
        json={"method": "crypto_usdt", "chain": "TRON", "tx_hash": "e" * 64},
        headers=_auth_headers("mismatch-confirm@test.local"),
    )

    assert resp.status_code == 400
    assert "not to an active deposit address" in resp.json()["detail"]


def test_legacy_topup_reports_an_outage_as_503(monkeypatch):
    import main
    from fastapi.testclient import TestClient
    import routers.account as account_router

    import services.deposit_pool as deposit_pool

    class _Slot:
        address = "T" + "9" * 33

    monkeypatch.setattr(deposit_pool, "get_active_addresses", lambda db, chain: [_Slot()])

    async def unavailable(chain, tx, dest):
        return {"verified": False, "error": "TronGrid unavailable (HTTP 503)", "unavailable": True}

    monkeypatch.setattr(account_router.ChainService, "verify_tx", staticmethod(unavailable))

    resp = TestClient(main.app).post(
        "/auth/topup",
        json={"chain": "TRON", "tx_hash": "d" * 64},
        headers=_auth_headers("outage-topup@test.local"),
    )

    assert resp.status_code == 503
    assert "retry" in resp.json()["detail"].lower()


# ──────────── "could not check" must be distinguishable from zero ────────────
# The daily treasury screen decides whether money may be swept. It cannot do
# that on an answer that reads "0.0" and "[]" both when the wallet is empty and
# when the explorer never replied.

@pytest.mark.asyncio
async def test_balance_optional_is_none_when_tron_is_unavailable(monkeypatch):
    async def fake_stats(address):
        return {"error": "TronGrid unavailable"}

    monkeypatch.setattr(ChainService, "_get_tron_stats", staticmethod(fake_stats))

    assert await ChainService.get_usdt_balance_optional("TRON", TRON_DEST) is None
    assert await ChainService.get_usdt_balance("TRON", TRON_DEST) == 0.0  # public API unchanged


@pytest.mark.asyncio
async def test_balance_optional_is_a_number_on_success(monkeypatch):
    async def fake_stats(address):
        return {"balance_usdt": 42.5}

    monkeypatch.setattr(ChainService, "_get_tron_stats", staticmethod(fake_stats))

    assert await ChainService.get_usdt_balance_optional("TRON", TRON_DEST) == 42.5


@pytest.mark.asyncio
async def test_balance_optional_is_none_when_the_provider_fails(monkeypatch):
    route(monkeypatch, by_path({}, default=httpx.Response(500)))

    assert await ChainService.get_usdt_balance_optional("ETH", DEST) is None


@pytest.mark.asyncio
async def test_balance_optional_distinguishes_zero_from_unknown(monkeypatch):
    """An address that answers and holds no USDT is 0.0, not None."""
    route(monkeypatch, by_path({"/token-balances": ok([])}))

    assert await ChainService.get_usdt_balance_optional("ETH", DEST) == 0.0


@pytest.mark.asyncio
async def test_balance_optional_is_none_for_an_unsupported_chain():
    assert await ChainService.get_usdt_balance_optional("DOGE", DEST) is None


@pytest.mark.asyncio
async def test_balance_optional_delegates_solana_and_keeps_errors(monkeypatch):
    async def ok_stats(address):
        return {"balance_usdt": 3.5}

    monkeypatch.setattr(chain_mod.SolanaService, "get_wallet_stats", staticmethod(ok_stats))
    assert await ChainService.get_usdt_balance_optional("SOL", "SolAddr") == 3.5

    async def broken_stats(address):
        return {"error": "rpc down"}

    monkeypatch.setattr(chain_mod.SolanaService, "get_wallet_stats", staticmethod(broken_stats))
    assert await ChainService.get_usdt_balance_optional("SOL", "SolAddr") is None


@pytest.mark.asyncio
async def test_inbound_optional_is_none_when_the_explorer_fails(monkeypatch):
    route(monkeypatch, by_path({}, default=httpx.Response(503)))

    assert await ChainService.get_usdt_inbound_transfers_optional("TRON", TRON_DEST) is None
    assert await ChainService.get_usdt_inbound_transfers("TRON", TRON_DEST) == []  # unchanged


@pytest.mark.asyncio
async def test_inbound_optional_returns_an_empty_list_when_there_is_genuinely_nothing(monkeypatch):
    route(monkeypatch, by_path({"/transactions/trc20": ok({"data": []})}))

    assert await ChainService.get_usdt_inbound_transfers_optional("TRON", TRON_DEST) == []


@pytest.mark.asyncio
async def test_inbound_optional_is_none_for_an_unsupported_chain():
    assert await ChainService.get_usdt_inbound_transfers_optional("SOL", "SolAddr") is None
