import sys
from pathlib import Path
from unittest.mock import patch
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.deep_graph import DeepGraphService
from services.redis_client import cache_delete_prefix


@pytest.mark.asyncio
async def test_deep_graph_2hop_mixer_detection():
    target = "0x1111111111111111111111111111111111111111"
    relay = "0x2222222222222222222222222222222222222222"
    # Known Tornado Cash router from registry
    mixer = "0xd90e2f925da726b50c4ed8d0fb90ad053324f31b"

    cache_delete_prefix("deep_graph:")

    # Mock transactions:
    # Target -> Relay (Hop 1)
    # Relay -> Tornado Router (Hop 2)
    async def mock_get_txs(chain, address, limit=10):
        addr_l = address.lower()
        if addr_l == target.lower():
            return [{
                "source": target,
                "target": relay,
                "value": 5.0,
                "currency": "ETH",
                "hash": "0xaaa1",
                "timestamp": 1700000000,
            }]
        elif addr_l == relay.lower():
            return [{
                "source": relay,
                "target": mixer,
                "value": 4.8,
                "currency": "ETH",
                "hash": "0xbbb2",
                "timestamp": 1700000500,
            }]
        return []

    with patch("services.chain.ChainService.get_transactions", side_effect=mock_get_txs):
        result = await DeepGraphService.expand_deep_graph("ETH", target, depth=2)

    assert result["depth_explored"] == 2
    assert result["summary"]["has_mixer_taint"] is True
    assert result["summary"]["taint_paths_found"] >= 1

    taint = result["taint_paths"][0]
    assert taint["risk_type"] == "MIXER"
    assert taint["hop_distance"] == 2
    assert taint["decay_weight"] == 0.5  # Hop 2 decay weight
    assert taint["threat_node"].lower() == mixer.lower()

    # Ensure nodes contains Target, Relay, and Mixer
    node_ids = {n["id"].lower() for n in result["nodes"]}
    assert target.lower() in node_ids
    assert relay.lower() in node_ids
    assert mixer.lower() in node_ids


# ─────────────────────────── cache, decay, classification ───────────────────────────

TARGET = "0x1111111111111111111111111111111111111111"
RELAY = "0x2222222222222222222222222222222222222222"
MIXER = "0xd90e2f925da726b50c4ed8d0fb90ad053324f31b"
BINANCE_HOT = "0x28c6c06298d514db089934071355e5743bf21d60"
UNISWAP_ROUTER = "0x7a250d5630b4cf539739df2c5dacb4c659f2488d"
BRIDGE = "0x8731d54e9d02c286767d56ac03e8037c07e01e98"


def _tx(source, target, value=1.0, hash_="0x1", **extra):
    return {"source": source, "target": target, "value": value,
            "currency": "ETH", "hash": hash_, "timestamp": 1700000000, **extra}


@pytest.mark.asyncio
async def test_a_cached_result_is_returned_without_touching_the_chain():
    cache_delete_prefix("deep_graph:")
    first = await DeepGraphService.expand_deep_graph("ETH", TARGET, depth=1)
    calls = []

    async def boom(chain, address, limit=10):
        calls.append(address)
        raise AssertionError("should not be called on a cache hit")

    with patch("services.chain.ChainService.get_transactions", side_effect=boom):
        second = await DeepGraphService.expand_deep_graph("ETH", TARGET, depth=1)

    assert second == first
    assert calls == []


@pytest.mark.asyncio
async def test_a_sanctioned_counterparty_is_a_critical_taint_path():
    cache_delete_prefix("deep_graph:")

    async def txs(chain, address, limit=10):
        return [_tx(TARGET, RELAY)]

    with patch("services.chain.ChainService.get_transactions", side_effect=txs), \
         patch("services.deep_graph.bulk_check_sanctions", return_value={RELAY: {
             "is_sanctioned": True, "source": "OFAC SDN", "reason": "SDN list"}}):
        result = await DeepGraphService.expand_deep_graph("ETH", TARGET, depth=1)

    assert result["summary"]["has_sanctions_taint"] is True
    path = [p for p in result["taint_paths"] if p["risk_type"] == "SANCTIONS"][0]
    assert path["decay_weight"] == 1.0
    assert path["entity"] == "SDN list"  # the sanctions source's own reason
    node = [n for n in result["nodes"] if n["id"] == RELAY][0]
    assert node["risk"] == "CRITICAL" and node["category"] == "sanctions"


@pytest.mark.asyncio
async def test_known_entities_are_labelled_by_category():
    cache_delete_prefix("deep_graph:")

    async def txs(chain, address, limit=10):
        return [_tx(TARGET, BINANCE_HOT, 3.0), _tx(TARGET, UNISWAP_ROUTER, 2.0),
                _tx(TARGET, BRIDGE, 1.0)]

    with patch("services.chain.ChainService.get_transactions", side_effect=txs), \
         patch("services.deep_graph.bulk_check_sanctions", return_value={}):
        result = await DeepGraphService.expand_deep_graph("ETH", TARGET, depth=1)

    categories = {n["id"]: n["category"] for n in result["nodes"]}
    assert categories.get(BINANCE_HOT) == "cex"
    assert categories.get(UNISWAP_ROUTER) == "dex"
    assert categories.get(BRIDGE) == "bridge"
    assert result["summary"]["has_mixer_taint"] is False and result["summary"]["has_sanctions_taint"] is False


@pytest.mark.asyncio
async def test_dead_and_failed_branches_are_skipped():
    """`gather(return_exceptions=True)` keeps one broken counterparty from
    sinking the whole graph."""
    cache_delete_prefix("deep_graph:")

    async def txs(chain, address, limit=10):
        if address.lower() == TARGET:
            return [_tx(TARGET, RELAY)]
        raise RuntimeError("explorer down")

    with patch("services.chain.ChainService.get_transactions", side_effect=txs), \
         patch("services.deep_graph.bulk_check_sanctions", return_value={}):
        result = await DeepGraphService.expand_deep_graph("ETH", TARGET, depth=2)

    assert result["summary"]["total_edges"] == 1
    assert {n["id"] for n in result["nodes"]} == {TARGET, RELAY}


@pytest.mark.asyncio
async def test_junk_transactions_are_ignored():
    cache_delete_prefix("deep_graph:")

    async def txs(chain, address, limit=10):
        if address.lower() != TARGET:
            return []
        return [None, "nope", _tx("", RELAY), _tx(TARGET, TARGET),  # empty source, self loop
                {"source": TARGET, "target": RELAY, "value": "abc"},  # unparseable value
                _tx(TARGET, RELAY, hash_="0xreal")]

    with patch("services.chain.ChainService.get_transactions", side_effect=txs), \
         patch("services.deep_graph.bulk_check_sanctions", return_value={}):
        result = await DeepGraphService.expand_deep_graph("ETH", TARGET, depth=1)

    # Two edges survive: the real transfer, and the one whose value was
    # unreadable (kept at 0 — the transfer exists even if its size does not
    # parse). The `None` and string entries are skipped without an exception.
    assert result["summary"]["total_edges"] == 2
    values = sorted(e["value"] for e in result["edges"])
    assert values == [0.0, 1.0]
    assert {e["hash"] for e in result["edges"]} == {None, "0xreal"}


@pytest.mark.asyncio
async def test_depth_is_clamped_and_the_same_edge_is_not_added_twice():
    cache_delete_prefix("deep_graph:")

    async def txs(chain, address, limit=10):
        if address.lower() == TARGET:
            return [_tx(TARGET, RELAY, hash_="0xsame"), _tx(TARGET, RELAY, hash_="0xsame")]
        return []

    with patch("services.chain.ChainService.get_transactions", side_effect=txs), \
         patch("services.deep_graph.bulk_check_sanctions", return_value={}):
        result = await DeepGraphService.expand_deep_graph("ETH", TARGET, depth=99)

    assert result["depth_explored"] == 3
    assert result["summary"]["total_edges"] == 1


@pytest.mark.asyncio
async def test_a_non_evm_chain_keeps_the_case_of_its_addresses():
    cache_delete_prefix("deep_graph:")
    tron_target = "TXYZopYRdj2D9XRtbG411XZZ3kM5VkAeBf"
    tron_peer = "TQn9Y2khEsLJW1ChVWFMSMeRDow5KcbLSE"

    async def txs(chain, address, limit=10):
        if address == tron_target:
            return [_tx(tron_target, tron_peer)]
        return []

    with patch("services.chain.ChainService.get_transactions", side_effect=txs), \
         patch("services.deep_graph.bulk_check_sanctions", return_value={}):
        result = await DeepGraphService.expand_deep_graph("TRON", tron_target, depth=1)

    assert result["target"] == tron_target
    assert tron_peer in {n["id"] for n in result["nodes"]}


def test_known_entity_lookup_handles_empty_and_unknown_input():
    from services.known_entities import lookup_known_entity

    assert lookup_known_entity("") is None
    assert lookup_known_entity(None) is None
    assert lookup_known_entity("0x" + "9" * 40) is None
    assert lookup_known_entity(BINANCE_HOT.upper().replace("0X", "0x"))["category"] == "cex"
