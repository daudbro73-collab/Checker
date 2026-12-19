"""Chain data parsing: what each explorer returns, and what we make of it.

`services/chain.py` turns four different explorer JSON shapes into one wallet
payload. Nothing here is mocked at the function level — a real (in-process)
httpx client answers with recorded-shape payloads, so the parsing, the
branching and the URL construction are all exercised together.
"""
from __future__ import annotations

import json
import sys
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
ALICE = "0x" + "a" * 40
BOB = "0x" + "b" * 40


# ────────────────────────────── EVM (Blockscout) ──────────────────────────────

EVM_INFO = ok({"coin_balance": "2500000000000000000", "is_contract": False})
EVM_TXS = ok({"items": [
    {
        "from": {"hash": ALICE}, "to": {"hash": BOB},
        "value": "1000000000000000000", "hash": "0x1", "method": "transfer",
        "timestamp": "2026-12-01T10:00:00Z",
    },
    {
        # Blockscout sometimes returns bare strings instead of {hash: ...},
        # and an epoch timestamp instead of ISO — both were seen in the wild.
        "from": "0x" + "c" * 40, "to": BOB,
        "value": "0", "hash": "0x2", "timestamp": 1700000000,
    },
    "not-a-dict",
]})
EVM_TOKEN_TRANSFERS = ok({"items": [
    {
        "from": {"hash": ALICE}, "to": {"hash": BOB},
        "total": {"value": "5000000"},
        "token": {"decimals": "6", "symbol": "USDT"},
        "tx_hash": "0x3",
    },
    {
        # Zero-value transfer: no money moved, must not become a graph edge.
        "from": {"hash": ALICE}, "to": {"hash": BOB},
        "total": {"value": "0"}, "token": {"decimals": "6", "symbol": "USDT"},
        "tx_hash": "0x4",
    },
]})
EVM_TOKEN_BALANCES = ok([
    {"token": {"address": ETH_USDT, "symbol": "USDT", "decimals": "6", "name": "Tether USD"},
     "value": "123000000"},
    {"token": {"address": "0x" + "d" * 40, "symbol": "USDT", "decimals": "18", "name": "Tether USD"},
     "value": "1000000000000000000"},
])


@pytest.mark.asyncio
async def test_evm_stats_merge_native_and_token_flows(monkeypatch):
    route(monkeypatch, by_path({
        "/token-transfers": EVM_TOKEN_TRANSFERS,
        "/token-balances": EVM_TOKEN_BALANCES,
        "/transactions": EVM_TXS,
        "/addresses/" + ALICE: EVM_INFO,
    }))

    stats = await ChainService._get_evm_stats("ETH", ALICE)

    assert stats["error"] if "error" in stats else True
    assert stats["balance"] == 2.5
    assert stats["balance_native_symbol"] == "ETH"
    assert stats["balance_display"] == "2.5000 ETH"
    # tx_count is len(items) on the sample, so a non-dict entry is counted here
    # even though the parsing loop skips it.
    assert stats["tx_count"] == 3
    # Native tx, string-address tx and the single non-zero token transfer.
    assert len(stats["graph_data"]) == 3
    token_edge = [g for g in stats["graph_data"] if g["method"] == "token_transfer"]
    assert len(token_edge) == 1
    assert token_edge[0]["value"] == 5.0
    assert token_edge[0]["currency"] == "USDT"
    # A zero-value transfer is not a flow.
    assert "0x4" not in {g["hash"] for g in stats["graph_data"]}
    # USDT balance comes from the official contract only, at its own decimals.
    assert stats["balance_usdt"] == 123.0
    # The clone token with a real USDT symbol is flagged, not counted as balance.
    assert stats["asset_validity"]["has_fake_assets"] is True
    assert stats["fake_tokens"][0]["contract"] == "0x" + "d" * 40


@pytest.mark.asyncio
async def test_a_clone_placed_first_does_not_become_the_usdt_balance(monkeypatch):
    """The clone is listed before the real token, and it claims symbol USDT with
    a billion units. Matching by symbol took the first hit — the clone — so the
    wallet looked funded to the deposit sweep."""
    clone_first = ok([
        {"token": {"address": "0x" + "d" * 40, "symbol": "USDT", "decimals": "18",
                   "name": "Tether USD"}, "value": str(10**27)},
        {"token": {"address": ETH_USDT, "symbol": "USDT", "decimals": "6",
                   "name": "Tether USD"}, "value": "123000000"},
    ])
    route(monkeypatch, by_path({
        "/token-transfers": ok({"items": []}),
        "/token-balances": clone_first,
        "/transactions": EVM_TXS,
        "/addresses/" + ALICE: EVM_INFO,
    }))

    stats = await ChainService._get_evm_stats("ETH", ALICE)

    assert stats["balance_usdt"] == 123.0
    assert stats["asset_validity"]["has_fake_assets"] is True


@pytest.mark.asyncio
async def test_evm_stats_dates_come_from_transaction_timestamps(monkeypatch):
    route(monkeypatch, by_path({
        "/token-transfers": ok({"items": []}),
        "/token-balances": ok([]),
        "/transactions": EVM_TXS,
        "/addresses/" + ALICE: EVM_INFO,
    }))

    stats = await ChainService._get_evm_stats("ETH", ALICE)

    # 2023-11-14 (epoch int) .. 2026-12-01 (ISO string)
    assert stats["first_seen"] == "2023-11-14"
    assert stats["last_active"] == "2026-12-01"


@pytest.mark.asyncio
async def test_evm_stats_reports_missing_and_unavailable_addresses(monkeypatch):
    route(monkeypatch, by_path({}, default=httpx.Response(404)))
    assert (await ChainService._get_evm_stats("ETH", ALICE))["error"] == "Address not found on explorer"

    route(monkeypatch, by_path({}, default=httpx.Response(503)))
    assert "503" in (await ChainService._get_evm_stats("ETH", ALICE))["error"]


@pytest.mark.asyncio
async def test_evm_stats_survives_optional_endpoints_failing(monkeypatch):
    """Token endpoints are best-effort: their failure must not lose the wallet."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/transactions"):
            return EVM_TXS
        if request.url.path.endswith("/addresses/" + ALICE):
            return EVM_INFO
        return httpx.Response(500)

    route(monkeypatch, handler)
    stats = await ChainService._get_evm_stats("ETH", ALICE)

    assert "error" not in stats
    assert stats["balance"] == 2.5
    assert stats["balance_usdt"] == 0.0
    assert stats["asset_validity"]["has_fake_assets"] is False


@pytest.mark.asyncio
async def test_evm_stats_without_provider_for_the_chain():
    assert "No real data provider" in (await ChainService._get_evm_stats("DOGE", ALICE))["error"]


@pytest.mark.asyncio
async def test_evm_transaction_list_links_every_tx(monkeypatch):
    route(monkeypatch, by_path({
        "/token-transfers": ok({"items": []}),
        "/token-balances": ok([]),
        "/transactions": EVM_TXS,
        "/addresses/" + ALICE: EVM_INFO,
    }))

    stats = await ChainService._get_evm_stats("ETH", ALICE)
    links = [tx["explorer_url"] for tx in stats["tx_list"]]

    assert links[0] == "https://eth.blockscout.com/tx/0x1"
    assert all(url.startswith("https://eth.blockscout.com/tx/") for url in links)


# ────────────────────────────── TRON (TronGrid) ──────────────────────────────

TRON_ADDR = "T" + "x" * 33
TRON_ACC = ok({"data": [{
    "balance": 5_000_000,
    "create_time": 1600000000000,
    "trc20": [{TRON_USDT: "2500000"}, {"TSPAMcontract0000000000000000000000": "1000000"}],
    "assetV2": [{"key": "1002000", "value": 1}],
}]})
TRON_TXS = ok({"data": [
    {
        "txID": "aa", "block_timestamp": 1700000000000,
        "raw_data": {"contract": [{"type": "TransferContract", "parameter": {"value": {
            "owner_address": "41" + "1" * 40, "to_address": "41" + "2" * 40, "amount": 1_500_000,
        }}}]},
    },
    {
        # TRC-10 airdrop spam: listed, but never a money edge.
        "txID": "bb", "block_timestamp": 1700000100000,
        "raw_data": {"contract": [{"type": "TransferAssetContract", "parameter": {"value": {
            "owner_address": "41" + "1" * 40, "to_address": "41" + "2" * 40,
            "amount": 42, "asset_name": "31303032303030",  # hex "1002000"
        }}}]},
    },
]})
TRON_TRC20 = ok({"data": [
    {
        "transaction_id": "cc", "block_timestamp": 1700000200000, "type": "Transfer",
        "token_info": {"symbol": "USDT", "decimals": 6},
        "value": "3000000", "from": "T" + "a" * 33, "to": "T" + "b" * 33,
    },
    {
        # Spam TRC-20: shows up in the list, stays out of the graph.
        "transaction_id": "dd", "block_timestamp": 1700000300000, "type": "Transfer",
        "token_info": {"symbol": "SHIB", "decimals": 18},
        "value": "1000000000000000000", "from": "T" + "a" * 33, "to": "T" + "b" * 33,
    },
    {
        "transaction_id": "ee", "block_timestamp": 1700000400000, "type": "Transfer",
        "token_info": {"symbol": "USDT", "decimals": 6}, "value": "0",
        "from": "T" + "a" * 33, "to": "T" + "b" * 33,
    },
]})


@pytest.mark.asyncio
async def test_tron_stats_split_money_from_spam(monkeypatch):
    route(monkeypatch, by_path({
        "/transactions/trc20": TRON_TRC20,
        "/transactions": TRON_TXS,
        "/accounts/" + TRON_ADDR: TRON_ACC,
    }))

    stats = await ChainService._get_tron_stats(TRON_ADDR)

    assert stats["balance"] == 5.0
    assert stats["balance_usdt"] == 2.5
    assert stats["balance_native_symbol"] == "TRX"
    assert stats["trc10_assets"] == 1
    assert stats["other_trc20_contracts"] == 1
    # TRX transfer + USDT transfer are money; TRC-10 and SHIB are not.
    assert {g["currency"] for g in stats["graph_data"]} == {"TRX", "USDT"}
    # Everything is listed, spam included, zero-value dropped.
    assert [tx["hash"] for tx in stats["tx_list"]] == ["dd", "cc", "bb", "aa"]
    assert "1 TRC-10 assets" in stats["tx_count_note"]
    assert "1 other TRC-20" in stats["tx_count_note"]


@pytest.mark.asyncio
async def test_tron_stats_first_seen_prefers_account_creation(monkeypatch):
    route(monkeypatch, by_path({
        "/transactions/trc20": ok({"data": []}),
        "/transactions": ok({"data": []}),
        "/accounts/" + TRON_ADDR: TRON_ACC,
    }))

    stats = await ChainService._get_tron_stats(TRON_ADDR)

    # create_time 1600000000000 ms = 2020-09-13
    assert stats["first_seen"] == "2020-09-13"
    assert stats["tx_count"] == 0


@pytest.mark.asyncio
async def test_tron_stats_maps_http_errors_to_readable_text(monkeypatch):
    route(monkeypatch, by_path({}, default=httpx.Response(400)))
    assert (await ChainService._get_tron_stats(TRON_ADDR))["error"] == "Invalid TRON address"

    route(monkeypatch, by_path({}, default=httpx.Response(502)))
    assert "502" in (await ChainService._get_tron_stats(TRON_ADDR))["error"]


@pytest.mark.asyncio
async def test_tron_stats_handles_empty_account(monkeypatch):
    """A never-used address has no `data` array at all."""
    route(monkeypatch, by_path({
        "/transactions/trc20": ok({"data": []}),
        "/transactions": ok({"data": []}),
        "/accounts/" + TRON_ADDR: ok({}),
    }))

    stats = await ChainService._get_tron_stats(TRON_ADDR)

    assert stats["balance"] == 0
    assert stats["balance_usdt"] == 0
    assert stats["tx_list"] == []


# ──────────────────────────────── BTC (Esplora) ────────────────────────────────

BTC_ADDR = "bc1q" + "q" * 38
BTC_ESPLORA_INFO = ok({
    "address": BTC_ADDR,
    "chain_stats": {"funded_txo_sum": 250_000_000, "spent_txo_sum": 100_000_000, "tx_count": 7},
})
BTC_ESPLORA_TXS = ok([
    {
        "txid": "tx-send",
        "status": {"block_time": 1730000000},
        "vin": [{"prevout": {"scriptpubkey_address": BTC_ADDR, "value": 150_000_000}}],
        "vout": [
            {"scriptpubkey_address": "bc1q" + "z" * 38, "value": 149_000_000},
            {"scriptpubkey_address": BTC_ADDR, "value": 999_000},  # change
        ],
    },
    {
        "txid": "tx-receive",
        "status": {"block_time": 1730100000},
        "vin": [{"prevout": {"scriptpubkey_address": "bc1q" + "y" * 38, "value": 60_000_000}}],
        "vout": [
            {"scriptpubkey_address": BTC_ADDR, "value": 59_000_000},
            {"scriptpubkey_address": "bc1q" + "x" * 38, "value": 999_000},
        ],
    },
])


@pytest.mark.asyncio
async def test_btc_stats_balance_and_direction(monkeypatch):
    route(monkeypatch, by_path({
        "/txs": BTC_ESPLORA_TXS,
        "/address/" + BTC_ADDR: BTC_ESPLORA_INFO,
    }))

    stats = await ChainService._get_btc_stats(BTC_ADDR)

    assert stats["balance"] == 1.5  # (250 - 100) sats / 1e8
    assert stats["tx_count"] == 7  # lifetime count from chain_stats, not the sample
    assert stats["provider"] == "https://mempool.space/api"
    directions = {tx["hash"]: tx["method"] for tx in stats["tx_list"]}
    assert directions == {"tx-send": "send", "tx-receive": "receive"}
    # Sending: the counterparty received exactly the outgoing output, change excluded.
    sent = [g for g in stats["graph_data"] if g["hash"] == "tx-send"][0]
    assert sent["target"] == "bc1q" + "z" * 38
    assert sent["value"] == 1.49


@pytest.mark.asyncio
async def test_btc_stats_falls_back_to_next_provider(monkeypatch):
    """mempool.space rate-limits aggressively; blockstream must take over."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "mempool.space":
            return httpx.Response(429)
        if request.url.path.endswith("/txs"):
            return BTC_ESPLORA_TXS
        return BTC_ESPLORA_INFO

    route(monkeypatch, handler)
    stats = await ChainService._get_btc_stats(BTC_ADDR)

    assert stats["provider"] == "https://blockstream.info/api"
    assert stats["balance"] == 1.5


@pytest.mark.asyncio
async def test_btc_stats_last_resort_is_blockchain_info(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "blockchain.info":
            return ok({
                "final_balance": 200_000_000, "n_tx": 3,
                "txs": [{
                    "hash": "bi-1", "time": 1730200000,
                    "inputs": [{"prev_out": {"addr": "1Pay" + "p" * 20, "value": 210_000_000}}],
                    "out": [{"addr": BTC_ADDR, "value": 200_000_000}],
                }],
            })
        return httpx.Response(500)

    route(monkeypatch, handler)
    stats = await ChainService._get_btc_stats(BTC_ADDR)

    assert stats["provider"] == "blockchain.info"
    assert stats["balance"] == 2.0
    assert stats["tx_list"][0]["method"] == "receive"


@pytest.mark.asyncio
async def test_btc_stats_unused_address_is_valid_not_an_error(monkeypatch):
    route(monkeypatch, by_path({}, default=httpx.Response(404)))
    stats = await ChainService._get_btc_stats(BTC_ADDR)

    assert "error" not in stats
    assert stats["balance"] == 0.0
    assert stats["tx_count"] == 0


@pytest.mark.asyncio
async def test_btc_stats_all_providers_down_reports_error(monkeypatch):
    route(monkeypatch, by_path({}, default=httpx.Response(503)))
    stats = await ChainService._get_btc_stats(BTC_ADDR)

    assert "error" in stats


def test_btc_counterparty_edges_drops_addressless_and_zero_value_outputs():
    vins = [{"prevout": {"scriptpubkey_address": BTC_ADDR, "value": 100_000_000}}]
    vouts = [
        {"scriptpubkey_address": "bc1q" + "z" * 38, "value": 50_000_000},
        {"scriptpubkey_address": None, "value": 10},           # OP_RETURN-ish
        {"scriptpubkey_address": "bc1q" + "w" * 38, "value": 0},  # nothing moved
    ]

    edges, rows = ChainService._btc_counterparty_edges(BTC_ADDR, vins, vouts, "tx", 1730000000)

    # Note: the filter is `val < 1e-8`, i.e. one satoshi, so a 1-sat output
    # still produces an edge. Only zero-value outputs are dropped.
    assert len(edges) == 1
    assert edges[0]["target"] == "bc1q" + "z" * 38
    assert edges[0]["value"] == 0.5
    assert rows[0]["value"] == "0.50000000 BTC"


# ────────────────────────────── BSC (JSON-RPC) ──────────────────────────────

def rpc_handler(results: dict[str, str]):
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        if method not in results:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"), "result": "0x0"})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"), "result": results[method]})
    return handler


@pytest.mark.asyncio
async def test_bsc_stats_read_balances_and_contract_flag_via_rpc(monkeypatch):
    route(monkeypatch, rpc_handler({
        "eth_getBalance": hex(3 * 10**18),
        "eth_getCode": "0x6080604052",  # non-empty: the address is a contract
        "eth_call": hex(7 * 10**18),
    }))

    stats = await ChainService._get_bsc_stats(BOB)

    assert stats["balance"] == 3.0
    assert stats["balance_usdt"] == 7.0
    assert stats["is_contract"] is True
    assert stats["balance_native_symbol"] == "BNB"
    assert stats["asset_validity"]["verified_tokens"][0]["status"] == "GENUINE"


@pytest.mark.asyncio
async def test_bsc_stats_without_explorer_key_has_no_transactions(monkeypatch):
    monkeypatch.delenv("BSCSCAN_API_KEY", raising=False)
    monkeypatch.delenv("ETHERSCAN_API_KEY", raising=False)
    route(monkeypatch, rpc_handler({"eth_getBalance": hex(10**18), "eth_getCode": "0x"}))

    stats = await ChainService._get_bsc_stats(BOB)

    assert stats["is_contract"] is False
    assert stats["tx_list"] == []
    assert stats["tx_count"] == 0


@pytest.mark.asyncio
async def test_bsc_stats_uses_explorer_when_key_is_configured(monkeypatch):
    monkeypatch.setenv("BSCSCAN_API_KEY", "test-key")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.etherscan.io":
            return ok({"status": "1", "result": [{
                "from": ALICE, "to": BOB, "value": str(2 * 10**18),
                "timeStamp": "1730000000", "hash": "0xfeed", "functionName": "transfer",
            }]})
        return rpc_handler({"eth_getBalance": hex(10**18), "eth_getCode": "0x"})(request)

    route(monkeypatch, handler)
    stats = await ChainService._get_bsc_stats(BOB)

    assert stats["tx_count"] == 1
    assert stats["tx_list"][0]["hash"] == "0xfeed"
    assert stats["graph_data"][0]["currency"] == "BNB"


# ─────────────────────────── balance refresh & dispatch ───────────────────────────

@pytest.mark.asyncio
async def test_evm_balances_read_native_and_usdt(monkeypatch):
    route(monkeypatch, by_path({
        "/token-balances": ok([{"token": {"symbol": "USDT", "decimals": "18",
                                          "address": BSC_USDT}, "value": "9000000000000000000"}]),
        "/addresses/" + BOB: ok({"coin_balance": "1000000000000000000"}),
    }))

    balances = await ChainService._fetch_evm_balances("BSC", BOB)

    assert balances == {"balance": 1.0, "balance_usdt": 9.0}


@pytest.mark.asyncio
async def test_evm_balances_ignore_a_usdt_clone(monkeypatch):
    """The symbol is chosen by the token contract. A clone holding a billion
    "USDT" used to become the wallet's USDT balance, and treasury decided
    `sweep_ready` from it."""
    route(monkeypatch, by_path({
        "/token-balances": ok([{"token": {"symbol": "USDT", "decimals": "18",
                                          "address": "0x" + "e" * 40},
                                   "value": str(10**27)}]),
        "/addresses/" + BOB: ok({"coin_balance": "0"}),
    }))

    balances = await ChainService._fetch_evm_balances("BSC", BOB)

    assert balances == {"balance": 0.0, "balance_usdt": 0.0}


@pytest.mark.asyncio
async def test_evm_balances_survive_nonsense_decimals_on_the_real_contract(monkeypatch):
    route(monkeypatch, by_path({
        "/token-balances": ok([{"token": {"symbol": "USDT", "decimals": "abc",
                                          "address": BSC_USDT}, "value": str(10**18)}]),
        "/addresses/" + BOB: ok({"coin_balance": "0"}),
    }))

    balances = await ChainService._fetch_evm_balances("BSC", BOB)

    assert balances["balance_usdt"] == 1.0  # defaulted to 18, not a silent zero


def test_usdt_balance_helper_edged_cases():
    from services.chain import _usdt_balance_from_token_list

    real = {"token": {"address": BSC_USDT, "symbol": "USDT", "decimals": "18"},
            "value": str(2 * 10**18)}

    # No known issuer for the chain: nothing to match against, so zero.
    assert _usdt_balance_from_token_list("DOGE", [real]) == 0.0
    # Junk in the list is skipped, the real token further down still counts.
    assert _usdt_balance_from_token_list("BSC", ["x", None, {"token": "nope"}, real]) == 2.0
    # A balance that is not a number reads as zero, not as an exception.
    assert _usdt_balance_from_token_list(
        "BSC", [{"token": {"address": BSC_USDT, "decimals": "18"}, "value": {"bad": 1}}]) == 0.0
    # Empty list.
    assert _usdt_balance_from_token_list("BSC", None) == 0.0


@pytest.mark.asyncio
async def test_evm_balances_return_none_when_explorer_fails(monkeypatch):
    route(monkeypatch, by_path({}, default=httpx.Response(500)))
    assert await ChainService._fetch_evm_balances("ETH", BOB) is None


@pytest.mark.asyncio
async def test_tron_balances_separate_usdt_from_other_tokens(monkeypatch):
    route(monkeypatch, by_path({"/accounts/" + TRON_ADDR: TRON_ACC}))

    balances = await ChainService._fetch_tron_balances(TRON_ADDR)

    assert balances == {"balance": 5.0, "balance_usdt": 2.5, "other_trc20_contracts": 1}


@pytest.mark.asyncio
async def test_tron_balances_on_empty_account_are_zero(monkeypatch):
    route(monkeypatch, by_path({"/accounts/" + TRON_ADDR: ok({"data": []})}))
    assert await ChainService._fetch_tron_balances(TRON_ADDR) == {
        "balance": 0, "balance_usdt": 0, "other_trc20_contracts": 0,
    }


@pytest.mark.asyncio
async def test_btc_balance_is_funded_minus_spent(monkeypatch):
    route(monkeypatch, by_path({}, default=ok({
        "chain_stats": {"funded_txo_sum": 300_000_000, "spent_txo_sum": 50_000_000},
    })))
    assert await ChainService._fetch_btc_balance(BTC_ADDR) == 2.5


@pytest.mark.asyncio
async def test_bsc_balance_treats_malformed_hex_as_provider_failure(monkeypatch):
    """`0x` is not a number; the call reports "no data" instead of zero.

    Returning None keeps the caller from overwriting a real balance with 0:
    `refresh_balances` keeps the previous value when a provider fails.
    """
    route(monkeypatch, rpc_handler({"eth_getBalance": "0x", "eth_call": "0x"}))
    assert await ChainService._fetch_bsc_balances(BOB) is None


@pytest.mark.asyncio
async def test_refresh_balances_updates_only_balances(monkeypatch):
    """A cache hit keeps the graph and refreshes the money fields."""
    cached = {"balance": 0, "balance_usdt": 0, "graph_data": [{"source": ALICE}], "tx_list": [{"hash": "0x1"}]}
    monkeypatch.setattr(ChainService, "_fetch_evm_balances",
                        staticmethod(lambda chain, address: _async({"balance": 4.0, "balance_usdt": 12.0})))

    refreshed = await ChainService.refresh_balances("ETH", BOB, dict(cached))

    assert refreshed["balance"] == 4.0
    assert refreshed["balance_usdt"] == 12.0
    assert refreshed["graph_data"] == cached["graph_data"]
    assert refreshed["tx_list"] == cached["tx_list"]


@pytest.mark.asyncio
async def test_refresh_balances_keeps_old_value_when_provider_is_down(monkeypatch):
    monkeypatch.setattr(ChainService, "_fetch_evm_balances", staticmethod(lambda chain, address: _async(None)))

    refreshed = await ChainService.refresh_balances("ETH", BOB, {"balance": 1.5, "balance_usdt": 2.0})

    assert refreshed == {"balance": 1.5, "balance_usdt": 2.0}


@pytest.mark.asyncio
async def test_refresh_balances_leaves_error_payloads_alone():
    payload = {"error": "Explorer unavailable"}
    assert await ChainService.refresh_balances("ETH", BOB, payload) is payload


@pytest.mark.asyncio
async def test_refresh_balances_swallows_provider_exceptions(monkeypatch):
    async def boom(chain, address):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(ChainService, "_fetch_evm_balances", staticmethod(boom))
    refreshed = await ChainService.refresh_balances("ETH", BOB, {"balance": 1.0})

    assert refreshed == {"balance": 1.0}


@pytest.mark.asyncio
async def test_refresh_balances_btc_sets_native_balance(monkeypatch):
    monkeypatch.setattr(ChainService, "_fetch_btc_balance", staticmethod(lambda address: _async(0.25)))
    refreshed = await ChainService.refresh_balances("BTC", BTC_ADDR, {"balance": 0})
    assert refreshed["balance"] == 0.25


@pytest.mark.asyncio
async def test_get_stats_dispatches_per_chain(monkeypatch):
    calls = []

    async def fake_btc(address):
        calls.append(("BTC", address))
        return {"chain": "BTC"}

    async def fake_tron(address):
        calls.append(("TRON", address))
        return {"chain": "TRON"}

    async def fake_evm(chain, address):
        calls.append((chain, address))
        return {"chain": chain}

    monkeypatch.setattr(ChainService, "_get_btc_stats", staticmethod(fake_btc))
    monkeypatch.setattr(ChainService, "_get_tron_stats", staticmethod(fake_tron))
    monkeypatch.setattr(ChainService, "_get_evm_stats", staticmethod(fake_evm))

    assert (await ChainService.get_stats("BTC", BTC_ADDR))["chain"] == "BTC"
    assert (await ChainService.get_stats("TRON", TRON_ADDR))["chain"] == "TRON"
    assert (await ChainService.get_stats("ETH", ALICE))["chain"] == "ETH"
    assert (await ChainService.get_stats("XRP", ALICE))["error"] == "Unsupported chain"
    assert calls == [("BTC", BTC_ADDR), ("TRON", TRON_ADDR), ("ETH", ALICE)]


# ─────────────────────────── get_transactions + cache ───────────────────────────

@pytest.mark.asyncio
async def test_get_transactions_caches_per_chain_and_address(monkeypatch):
    stored = {}

    monkeypatch.setattr(chain_mod, "cache_json_get", lambda key: stored.get(key))
    monkeypatch.setattr(chain_mod, "cache_json_set", lambda key, value, ttl_seconds=0: stored.__setitem__(key, value))

    route(monkeypatch, by_path({
        "/transactions": EVM_TXS,
    }))

    first = await ChainService.get_transactions("ETH", ALICE, limit=2)
    assert len(first) == 2
    assert first[0]["source"] == ALICE
    assert first[0]["timestamp"] == "2026-12-01T10:00:00Z"
    assert any(key == f"rpc:txs:ETH:{ALICE}:2" for key in stored)

    served_from_cache = await ChainService.get_transactions("ETH", ALICE.upper(), limit=2)
    assert served_from_cache == first  # same address after normalisation, no second call


@pytest.mark.asyncio
async def test_get_transactions_returns_empty_for_unknown_chain(monkeypatch):
    monkeypatch.setattr(chain_mod, "cache_json_get", lambda key: None)
    monkeypatch.setattr(chain_mod, "cache_json_set", lambda *a, **k: None)
    assert await ChainService.get_transactions("XRP", "rAddress", limit=5) == []


@pytest.mark.asyncio
async def test_get_transactions_swallows_explorer_errors(monkeypatch):
    """A graph expansion must degrade to 'no transactions', not a 500."""
    monkeypatch.setattr(chain_mod, "cache_json_get", lambda key: None)
    monkeypatch.setattr(chain_mod, "cache_json_set", lambda *a, **k: None)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("explorer is down")

    route(monkeypatch, handler)
    assert await ChainService.get_transactions("ETH", ALICE, limit=5) == []


def _async(value):
    async def coro():
        return value
    return coro()


# ─────────────────────── TON / SOL dispatch and TRON txs only ───────────────────────

@pytest.mark.asyncio
async def test_get_transactions_delegates_ton_and_sol(monkeypatch):
    monkeypatch.setattr(chain_mod, "cache_json_get", lambda key: None)
    monkeypatch.setattr(chain_mod, "cache_json_set", lambda *a, **k: None)
    monkeypatch.setattr(
        chain_mod.TonService, "get_stats",
        staticmethod(lambda address: _async({"graph_data": [{"source": "a"}, {"source": "b"}, {"source": "c"}]})),
    )
    monkeypatch.setattr(
        chain_mod.SolanaService, "get_wallet_stats",
        staticmethod(lambda address: _async({"tx_list": [{"hash": "s1"}, {"hash": "s2"}]})),
    )

    assert [g["source"] for g in await ChainService.get_transactions("TON", "EQaddr", limit=2)] == ["a", "b"]
    assert [t["hash"] for t in await ChainService.get_transactions("SOL", "SolAddr", limit=5)] == ["s1", "s2"]


@pytest.mark.asyncio
async def test_get_transactions_btc_uses_btc_stats(monkeypatch):
    monkeypatch.setattr(chain_mod, "cache_json_get", lambda key: None)
    monkeypatch.setattr(chain_mod, "cache_json_set", lambda *a, **k: None)
    monkeypatch.setattr(ChainService, "_get_btc_stats",
                        staticmethod(lambda address: _async({"graph_data": [{"hash": "btc-1"}]})))

    txs = await ChainService.get_transactions("BTC", BTC_ADDR, limit=1)

    assert txs == [{"hash": "btc-1"}]


@pytest.mark.asyncio
async def test_evm_txs_only_returns_nothing_for_a_chain_without_provider():
    assert await ChainService._get_evm_txs_only("DOGE", ALICE, limit=5) == []


@pytest.mark.asyncio
async def test_tron_txs_only_converts_hex_to_base58(monkeypatch):
    """Graph expansion must speak the same address format as the label tables.

    TronGrid returns `41...` hex; sanctions lists and RiskLabel rows hold
    base58. This path used to pass the hex through untouched, so counterparties
    found by graph expansion could never match a label.
    """
    route(monkeypatch, by_path({"/transactions": ok({"data": [{
        "txID": "aa",
        "block_timestamp": 1700000000000,
        "raw_data": {"contract": [{"type": "TransferContract", "parameter": {"value": {
            "owner_address": "41" + "1" * 40,
            "to_address": "41" + "2" * 40,
            "amount": 2_000_000,
        }}}]},
    }]})}))

    txs = await ChainService._get_tron_txs_only(TRON_ADDR, limit=10)

    assert txs == [{
        "source": "TBXSw8fM4jpQkGc6zZjsVABFpVN7UvXPdV",
        "target": "TD5gsCwxykWsLN9aPrq2TAfNjByuZKYp4E",
        "value": 2.0,
        "currency": "TRX",
        "hash": "aa",
        "timestamp": 1700000000000,
    }]


@pytest.mark.asyncio
async def test_refresh_balances_updates_ton_and_sol(monkeypatch):
    monkeypatch.setattr(chain_mod.TonService, "get_stats",
                        staticmethod(lambda address: _async({"balance": 7.0, "balance_usdt": 3.0})))
    ton = await ChainService.refresh_balances("TON", "EQaddr", {"balance": 1, "balance_usdt": 1})
    assert (ton["balance"], ton["balance_usdt"]) == (7.0, 3.0)

    monkeypatch.setattr(chain_mod.SolanaService, "get_wallet_stats", staticmethod(
        lambda address: _async({"balance": 2.0, "balance_usdt": 4.0, "balance_usdc": 6.0})))
    sol = await ChainService.refresh_balances("SOL", "SolAddr", {"balance": 0})
    assert (sol["balance"], sol["balance_usdt"], sol["balance_usdc"]) == (2.0, 4.0, 6.0)


@pytest.mark.asyncio
async def test_refresh_balances_keeps_ton_values_when_stats_error(monkeypatch):
    monkeypatch.setattr(chain_mod.TonService, "get_stats",
                        staticmethod(lambda address: _async({"error": "tonapi down"})))

    data = await ChainService.refresh_balances("TON", "EQaddr", {"balance": 5.0})

    assert data["balance"] == 5.0
