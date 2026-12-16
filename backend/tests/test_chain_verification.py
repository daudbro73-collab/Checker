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
async def test_verify_tx_multi_swallows_explorer_errors_into_a_no_match(monkeypatch):
    """Known rough edge, pinned so a change is visible.

    `_verify_evm_tx` and `_verify_tron_tx` catch every exception themselves and
    return `{"verified": False, "error": ...}`, so `gather` never sees an
    exception and the "Explorer unreachable" branch of `verify_tx_multi` is
    dead for these chains: an outage is reported to the user as "no matching
    transfer". Safe in direction (nothing is credited), misleading in wording.
    """
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    route(monkeypatch, handler)
    result = await ChainService.verify_tx_multi("ETH", TX_HASH, [DEST, "0x" + "4" * 40])

    assert result["verified"] is False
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


@pytest.mark.asyncio
async def test_verify_tx_multi_mixed_outcomes_is_not_an_error(monkeypatch):
    """One dead explorer must not mask a clean "no match" from the others."""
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
