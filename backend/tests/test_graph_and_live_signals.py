"""Graph building and the live signals that colour it.

`graph.build_graph_data` turns an explorer sample into the picture a client
looks at before sending money; `graph_expander` walks a second hop for the
criminal-tracing view; `live_signals` is the only source of the Tether freeze
flag and the GoPlus flags. All three were at 8-29%.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.graph as graph_mod  # noqa: E402
import services.graph_expander as expander_mod  # noqa: E402
import services.live_signals as live_mod  # noqa: E402
from services.graph import build_graph_data, parse_tx_value, tron_hex_to_base58  # noqa: E402
from services.graph_expander import GraphExpanderService  # noqa: E402

# 41 + 40 hex chars, the TronGrid form of a TRON address.
TRON_HEX_MAIN = "41" + "a1" * 20
TRON_HEX_PEER = "41" + "b2" * 20
TRON_MAIN = tron_hex_to_base58(TRON_HEX_MAIN)
TRON_PEER = tron_hex_to_base58(TRON_HEX_PEER)

ETH_MAIN = "0x" + "1" * 40
ETH_PEER = "0x" + "2" * 40
BINANCE = "0x3f5ce5fbfe3e9af3971dd833d26ba9b5c936f0be"


# ─────────────────────────────── primitives ───────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    (None, 0.0),
    (1.5, 1.5),
    (7, 7.0),
    ("12.5", 12.5),
    ("12.5 TRX", 12.5),
    ("0.0 SOL", 0.0),
    ("1,234.5 USDT", 1234.5),
    (" 3.25\u00a0ETH ", 3.25),
    ("", 0.0),
    ("   ", 0.0),
    ("not a number", 0.0),
])
def test_amounts_survive_whatever_the_explorer_sends(raw, expected):
    assert parse_tx_value(raw) == pytest.approx(expected)


def test_tron_hex_is_converted_to_base58_and_left_alone_when_it_is_not_hex():
    assert tron_hex_to_base58(TRON_HEX_MAIN) == TRON_MAIN
    assert tron_hex_to_base58(TRON_MAIN) == TRON_MAIN
    assert tron_hex_to_base58("0x" + TRON_HEX_MAIN) == TRON_MAIN
    # Neither a T-address nor a 41-prefixed hex string: returned untouched.
    assert tron_hex_to_base58("garbage") == "garbage"


def test_amount_and_label_formatting_branches():
    assert graph_mod._fmt_amount(1500.0, "USDT") == "1,500.00 USDT"
    assert graph_mod._fmt_amount(2.5, "ETH") == "2.5000 ETH"
    assert graph_mod._fmt_amount(0.0005, "BTC") == "0.000500 BTC"
    assert graph_mod._fmt_amount(1e-9, "BTC").startswith("1e-09")
    assert graph_mod._short("0x1234") == "0x1234"
    assert graph_mod._short("") == "?"
    assert graph_mod._short(ETH_MAIN) == f"{ETH_MAIN[:7]}…{ETH_MAIN[-5:]}"


# ────────────────────────────── build_graph_data ──────────────────────────────

def test_graph_of_an_empty_address_is_empty_not_a_crash():
    out = build_graph_data("", {})

    assert out == {"nodes": [], "edges": [], "meta": {"counterparties": 0, "flows": 0}}


def test_tron_hex_counterparties_become_base58_nodes():
    chain_data = {
        "type": "TRON",
        "graph_data": [
            {"source": TRON_HEX_MAIN, "target": TRON_HEX_PEER, "value": 5.0, "hash": "h1"},
        ],
    }

    out = build_graph_data(TRON_HEX_MAIN, chain_data)

    ids = {node["data"]["id"] for node in out["nodes"]}
    assert ids == {TRON_MAIN, TRON_PEER}
    assert all(node["data"]["id"].startswith("T") for node in out["nodes"])


def test_repeated_transfers_are_aggregated_into_one_edge():
    chain_data = {
        "type": "ETH",
        "graph_data": [
            {"source": ETH_MAIN, "target": ETH_PEER, "value": 1.0, "hash": "h1"},
            {"source": ETH_MAIN, "target": ETH_PEER, "value": 2.0, "hash": "h2"},
            {"source": ETH_MAIN, "target": ETH_PEER, "value": 2.0, "hash": "h2"},  # дубликат
        ],
    }

    out = build_graph_data(ETH_MAIN, chain_data)

    assert len(out["edges"]) == 1
    edge = out["edges"][0]["data"]
    assert edge["amount"] == pytest.approx(3.0)
    assert edge["count"] == 2
    assert edge["hashes"] == ["h1", "h2"]
    assert edge["label"] == "3.0000 ETH (2 tx)"


def test_zero_value_and_self_loops_never_reach_the_graph():
    chain_data = {
        "type": "ETH",
        "graph_data": [
            {"source": ETH_MAIN, "target": ETH_PEER, "value": 0.0, "hash": "zero"},
            {"source": ETH_MAIN, "target": ETH_MAIN, "value": 5.0, "hash": "self"},
        ],
    }

    out = build_graph_data(ETH_MAIN, chain_data)

    assert out["edges"] == []
    assert [n["data"]["type"] for n in out["nodes"]] == ["Target", "Empty"]


def test_a_sample_without_flows_gets_an_explanatory_node():
    out = build_graph_data(ETH_MAIN, {"type": "ETH", "graph_data": []})

    empty = out["nodes"][1]["data"]
    assert empty["type"] == "Empty"
    assert "no non-zero flows" in empty["full_label"]
    assert out["meta"]["counterparties"] == 0


def test_sanctioned_counterparty_is_red_hot_and_counted():
    peer = "0x8576acc5c05d6ce88f4e49bf65bdf0c62f91353c"  # Garantex, in the manual list
    chain_data = {
        "type": "ETH",
        "graph_data": [{"source": ETH_MAIN, "target": peer, "value": 9.0, "hash": "h1"}],
        "counterparty_sanctions": {
            "exposure_events": [{"address": peer, "source": "OFAC", "category": "Sanctions"}],
        },
    }

    out = build_graph_data(ETH_MAIN, chain_data)

    node = next(n["data"] for n in out["nodes"] if n["data"]["id"] == peer.lower())
    assert node["is_sanctioned"] is True
    assert node["type"] == "Sanctioned"
    assert node["color"] == "#ff2d2d"
    assert node["label"].endswith("· Sanctions")
    assert out["edges"][0]["data"]["hot"] is True
    assert out["edges"][0]["data"]["color"] == "#ff2d2d"
    assert out["meta"]["sanctioned_nodes"] == 1


def test_target_flag_marks_the_checked_address_as_sanctioned_too():
    chain_data = {
        "type": "ETH",
        "graph_data": [{"source": ETH_MAIN, "target": ETH_PEER, "value": 1.0, "hash": "h1"}],
        "target_sanctions": {"is_sanctioned": True, "source": "OFAC", "category": "Sanctions"},
    }

    out = build_graph_data(ETH_MAIN, chain_data)

    target = out["nodes"][0]["data"]
    assert target["is_you"] is True
    assert target["is_sanctioned"] is True
    assert target["label"].endswith("· YOU")


def test_known_cex_and_bridge_counterparties_get_their_own_colour():
    bridge = "0x0000000000000000000000000000000000001004"  # Binance TokenHub
    chain_data = {
        "type": "ETH",
        "graph_data": [
            {"source": ETH_MAIN, "target": BINANCE, "value": 2.0, "hash": "a"},
            {"source": ETH_MAIN, "target": bridge, "value": 3.0, "hash": "b"},
        ],
    }

    out = build_graph_data(ETH_MAIN, chain_data)

    by_id = {n["data"]["id"]: n["data"] for n in out["nodes"]}
    assert by_id[BINANCE]["type"] == "CEX"
    assert by_id[BINANCE]["color"] == "#3b82f6"
    assert "Binance" in by_id[BINANCE]["label"]
    assert by_id[bridge]["type"] == "Bridge"
    assert by_id[bridge]["color"] == "#06b6d4"


def test_two_way_counterparty_is_shown_as_in_out():
    chain_data = {
        "type": "ETH",
        "graph_data": [
            {"source": ETH_PEER, "target": ETH_MAIN, "value": 4.0, "hash": "in"},
            {"source": ETH_MAIN, "target": ETH_PEER, "value": 1.0, "hash": "out"},
        ],
    }

    out = build_graph_data(ETH_MAIN, chain_data)

    peer = next(n["data"] for n in out["nodes"] if n["data"]["id"] == ETH_PEER)
    assert peer["flow"] == "both"
    assert peer["type"] == "In/Out"
    assert out["meta"]["sample_in"] == pytest.approx(4.0)
    assert out["meta"]["sample_out"] == pytest.approx(1.0)


def test_counterparty_cap_keeps_the_biggest_and_says_it_truncated():
    edges = [
        {"source": ETH_MAIN, "target": f"0x{i:040x}", "value": float(i + 1), "hash": f"h{i}"}
        for i in range(graph_mod.MAX_COUNTERPARTIES + 5)
    ]

    out = build_graph_data(ETH_MAIN, {"type": "ETH", "graph_data": edges})

    assert out["meta"]["counterparties"] == graph_mod.MAX_COUNTERPARTIES
    assert out["meta"]["truncated"] is True
    assert out["meta"]["total_counterparties_in_sample"] == graph_mod.MAX_COUNTERPARTIES + 5
    kept = {n["data"]["id"] for n in out["nodes"]}
    # The smallest five volumes fell out, the largest survived.
    assert f"0x{0:040x}" not in kept
    assert f"0x{graph_mod.MAX_COUNTERPARTIES + 4:040x}" in kept


def test_tx_list_adds_flows_the_graph_sample_missed():
    chain_data = {
        "type": "ETH",
        "graph_data": [],
        "tx_list": [
            {"from": ETH_MAIN, "to": ETH_PEER, "value": "1.5 USDT", "hash": "t1"},
            {"from": ETH_MAIN, "to": ETH_PEER, "value": "1.5 USDT", "hash": "t1"},  # дубликат
            {"from": ETH_MAIN, "to": "TStub", "value": "10 TRC10", "hash": "spam"},
            {"from": "", "to": ETH_PEER, "value": "5", "hash": "no-sender"},
            {"from": ETH_MAIN, "to": ETH_MAIN, "value": "5", "hash": "self"},
        ],
    }

    out = build_graph_data(ETH_MAIN, chain_data)

    assert len(out["edges"]) == 1
    edge = out["edges"][0]["data"]
    assert edge["amount"] == pytest.approx(1.5)
    assert edge["currency"] == "USDT"
    assert edge["count"] == 1


def test_risk_labels_are_matched_case_insensitively():
    chain_data = {
        "type": "ETH",
        "graph_data": [{"source": ETH_MAIN, "target": ETH_PEER, "value": 1.0, "hash": "h"}],
        "risk_labels": {ETH_PEER.upper(): {"label": "Mixer", "category": "mixer"}},
    }

    out = build_graph_data(ETH_MAIN, chain_data)

    peer = next(n["data"] for n in out["nodes"] if n["data"]["id"] == ETH_PEER)
    assert peer["entity"] == "Mixer"
    assert peer["category"] == "mixer"


def test_malformed_edges_are_skipped_not_fatal():
    chain_data = {
        "type": "ETH",
        "graph_data": [
            "not a dict",
            {"source": "", "target": ETH_PEER, "value": 3},
            {"source": ETH_MAIN, "to": ETH_PEER, "value": "not-a-number"},
            {"from": ETH_MAIN, "to": ETH_PEER, "value": 2},
        ],
    }

    out = build_graph_data(ETH_MAIN, chain_data)

    assert len(out["edges"]) == 1
    assert out["edges"][0]["data"]["amount"] == pytest.approx(2.0)


# ────────────────────────────── graph expander ──────────────────────────────

TRON_MAIN_A = "T" + "a" * 33
TRON_PEER_A = "T" + "b" * 33
TRON_PEER_B = "T" + "c" * 33


def _fake_chain(monkeypatch, by_address):
    """ChainService.get_transactions lookalike, keyed by address."""
    calls = []

    async def fake(chain, address, limit=20):
        calls.append((chain, address, limit))
        value = by_address.get(address, [])
        if isinstance(value, Exception):
            raise value
        return [dict(tx) for tx in value]

    monkeypatch.setattr(expander_mod.ChainService, "get_transactions", staticmethod(fake))
    return calls


def _no_sanctions(monkeypatch):
    monkeypatch.setattr(expander_mod, "bulk_check_sanctions", lambda addrs: {})


@pytest.mark.asyncio
async def test_expansion_handles_explorers_that_put_units_in_the_value(monkeypatch):
    """SOL/TON/TRON return "0.0 SOL" — summing that raw used to 500 the endpoint."""
    _no_sanctions(monkeypatch)
    _fake_chain(monkeypatch, {
        TRON_MAIN_A: [
            {"source": TRON_PEER_A, "target": TRON_MAIN_A, "value": "12.5 SOL", "hash": "h1"},
            {"source": TRON_MAIN_A, "target": TRON_PEER_B, "value": "3.25 SOL", "hash": "h2"},
        ],
    })

    out = await GraphExpanderService.expand_graph("SOL", TRON_MAIN_A)

    labels = {e["data"]["source"]: e["data"]["label"] for e in out["edges"]}
    assert labels[TRON_PEER_A] == "12.5000"
    assert labels[TRON_MAIN_A] == "3.2500"
    assert out["expansion_stats"]["direct_neighbors"] == 2


@pytest.mark.asyncio
async def test_expansion_without_history_returns_an_empty_graph(monkeypatch):
    _no_sanctions(monkeypatch)
    _fake_chain(monkeypatch, {})

    assert await GraphExpanderService.expand_graph("ETH", ETH_MAIN) == {"nodes": [], "edges": []}


@pytest.mark.asyncio
async def test_second_hop_failures_do_not_kill_the_answer(monkeypatch):
    _no_sanctions(monkeypatch)
    calls = _fake_chain(monkeypatch, {
        ETH_MAIN: [{"source": ETH_PEER, "target": ETH_MAIN, "value": 2.0, "hash": "h1"}],
        ETH_PEER: RuntimeError("explorer fell over"),
    })

    out = await GraphExpanderService.expand_graph("ETH", ETH_MAIN)

    assert len(calls) == 2  # direct + one second hop
    assert out["edges"][-1]["data"]["source"] == ETH_PEER
    assert out["expansion_stats"]["total_edges"] == 1


@pytest.mark.asyncio
async def test_only_the_three_biggest_counterparties_per_direction_get_expanded(monkeypatch):
    _no_sanctions(monkeypatch)
    peers = [f"0x{i:040x}" for i in range(1, 6)]
    direct = [
        {"source": peer, "target": ETH_MAIN, "value": float(i), "hash": f"h{i}"}
        for i, peer in enumerate(peers, start=1)
    ]
    calls = _fake_chain(monkeypatch, {ETH_MAIN: direct})

    out = await GraphExpanderService.expand_graph("ETH", ETH_MAIN)

    expanded = {address for _, address, _ in calls if address != ETH_MAIN}
    assert len(expanded) == 3
    assert expanded == set(peers[-3:])  # 3.0, 4.0, 5.0
    assert len(out["nodes"]) == 6  # target + 5 counterparties


@pytest.mark.asyncio
async def test_sanctioned_neighbours_are_red_and_flag_the_edge(monkeypatch):
    risky = "0x8576acc5c05d6ce88f4e49bf65bdf0c62f91353c"
    monkeypatch.setattr(expander_mod, "bulk_check_sanctions",
                        lambda addrs: {risky: {"is_sanctioned": True, "source": "OFAC"}})
    _fake_chain(monkeypatch, {
        ETH_MAIN: [{"source": risky, "target": ETH_MAIN, "value": 5.0, "hash": "h1"}],
    })

    out = await GraphExpanderService.expand_graph("ETH", ETH_MAIN)

    node = next(n["data"] for n in out["nodes"] if n["data"]["id"] == risky)
    assert node["risk"] is True
    assert node["color"] == "#ef4444"
    assert "RISK" in node["label"]
    assert out["edges"][0]["data"]["color"] == "#ef4444"


@pytest.mark.asyncio
async def test_target_and_first_hop_have_distinct_weights(monkeypatch):
    _no_sanctions(monkeypatch)
    _fake_chain(monkeypatch, {
        ETH_MAIN: [{"source": ETH_PEER, "target": ETH_MAIN, "value": 2.0, "hash": "h1"}],
        ETH_PEER: [{"source": "0x" + "9" * 40, "target": ETH_PEER, "value": 1.0, "hash": "h2"}],
    })

    out = await GraphExpanderService.expand_graph("ETH", ETH_MAIN)

    hop1 = [e for e in out["edges"] if e["data"]["weight"] == 1]
    hop2 = [e for e in out["edges"] if e["data"]["weight"] == 0.5]
    assert len(hop1) == 1
    assert len(hop2) == 1
    target = next(n["data"] for n in out["nodes"] if n["data"]["id"] == ETH_MAIN)
    assert target["label"].endswith("Target")
    assert target["size"] == 60


@pytest.mark.asyncio
async def test_self_transfers_and_zero_values_are_not_edges(monkeypatch):
    _no_sanctions(monkeypatch)
    _fake_chain(monkeypatch, {
        ETH_MAIN: [
            {"source": ETH_MAIN.upper().replace("0X", "0x"), "target": ETH_MAIN, "value": 1.0, "hash": "self"},
            {"source": ETH_PEER, "target": ETH_MAIN, "value": "0.0 ETH", "hash": "zero"},
        ],
    })

    out = await GraphExpanderService.expand_graph("ETH", ETH_MAIN)

    assert out["edges"] == []
    assert out["nodes"] == []


# ────────────────────────────── live signals ──────────────────────────────

class _Resp:
    def __init__(self, status_code=200, payload=None, json_error=False):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


class _Client:
    def __init__(self, get_resp=None, post_resp=None, raises=None):
        self.get_resp = get_resp
        self.post_resp = post_resp
        self.raises = raises
        self.gets = []
        self.posts = []

    async def get(self, url, **kwargs):
        self.gets.append(url)
        if self.raises:
            raise self.raises
        return self.get_resp

    async def post(self, url, **kwargs):
        self.posts.append((url, kwargs.get("json")))
        if self.raises:
            raise self.raises
        return self.post_resp


@pytest.fixture
def cache(monkeypatch):
    """In-memory stand-in for Redis; records what would have been written."""
    store: dict[str, str] = {}
    monkeypatch.setattr(live_mod, "cache_get", lambda key: store.get(key))
    monkeypatch.setattr(live_mod, "cache_set", lambda key, value, ttl_seconds=0: store.__setitem__(key, value))
    return store


def _use_client(monkeypatch, client):
    monkeypatch.setattr(live_mod, "get_http_client", lambda: client)


@pytest.mark.asyncio
async def test_signals_are_fetched_once_and_then_served_from_cache(monkeypatch, cache):
    client = _Client(get_resp=_Resp(200, {"code": 1, "result": {"cybercrime": "0"}}),
                     post_resp=_Resp(200, {"result": "0x" + "0" * 63 + "0"}))
    _use_client(monkeypatch, client)

    first = await live_mod.fetch_live_signals("ETH", ETH_MAIN)
    cached_calls = len(client.gets) + len(client.posts)
    second = await live_mod.fetch_live_signals("ETH", ETH_MAIN.upper().replace("0X", "0x"))

    assert first == second
    assert len(client.gets) + len(client.posts) == cached_calls  # no second round trip
    assert cache


@pytest.mark.asyncio
async def test_corrupt_cache_is_ignored_instead_of_crashing(monkeypatch, cache):
    cache[f"live:ETH:{ETH_MAIN.lower()}"] = "{not json"
    _use_client(monkeypatch, _Client(
        get_resp=_Resp(200, {"result": {"sanctioned": "0"}}),
        post_resp=_Resp(200, {"result": "0x" + "0" * 63 + "0"}),
    ))

    out = await live_mod.fetch_live_signals("ETH", ETH_MAIN)

    assert out["goplus"] == {"sanctioned": "0"}
    assert json.loads(cache[f"live:ETH:{ETH_MAIN.lower()}"])["goplus"] == {"sanctioned": "0"}


@pytest.mark.asyncio
async def test_goplus_result_nested_by_address_is_unwrapped(monkeypatch, cache):
    nested = {ETH_MAIN: {"money_laundering": "1"}}
    _use_client(monkeypatch, _Client(get_resp=_Resp(200, {"result": nested}),
                                     post_resp=_Resp(200, {"result": "0x"})))

    out = await live_mod.fetch_live_signals("ETH", ETH_MAIN)

    assert out["goplus"] == {"money_laundering": "1"}


@pytest.mark.asyncio
async def test_goplus_failures_are_absence_not_an_error(monkeypatch, cache):
    for resp in (_Resp(500, {}), _Resp(200, None, json_error=True)):
        _use_client(monkeypatch, _Client(get_resp=resp, post_resp=_Resp(200, {"result": "0x"})))
        out = await live_mod.fetch_live_signals("ETH", ETH_MAIN)
        assert out["goplus"] is None
        cache.clear()

    _use_client(monkeypatch, _Client(raises=TimeoutError("slow"), post_resp=None))
    out = await live_mod.fetch_live_signals("ETH", ETH_MAIN)
    assert out["goplus"] is None
    assert out["tether_checked"] is False


@pytest.mark.asyncio
async def test_chains_goplus_does_not_cover_are_not_queried(monkeypatch, cache):
    client = _Client(get_resp=_Resp(200, {"result": {}}))
    _use_client(monkeypatch, client)

    out = await live_mod.fetch_live_signals("SOL", "So11111111111111111111111111111111111111112")

    assert out["goplus"] is None
    assert client.gets == [] and client.posts == []
    assert out["tether_checked"] is False  # no Tether contract on SOL


@pytest.mark.asyncio
async def test_eth_tether_call_reads_the_frozen_flag(monkeypatch, cache):
    cases = [
        ("0x" + "0" * 63 + "1", True),
        ("0x" + "0" * 64, False),
    ]
    for raw, expected in cases:
        _use_client(monkeypatch, _Client(get_resp=_Resp(200, {"result": {}}),
                                         post_resp=_Resp(200, {"result": raw})))
        out = await live_mod.fetch_live_signals("ETH", ETH_MAIN)
        assert out["tether_blacklisted"] is expected
        assert out["tether_checked"] is True
        assert {"name": "Tether isBlackListed", "freshness": "live"} in out["sources"]
        cache.clear()


@pytest.mark.asyncio
async def test_bsc_is_screened_against_its_own_usdt_contract(monkeypatch, cache):
    """The BSC branch existed but the gate above it only allowed ETH and TRON."""
    client = _Client(get_resp=_Resp(200, {"result": {}}),
                     post_resp=_Resp(200, {"result": "0x" + "0" * 63 + "1"}))
    _use_client(monkeypatch, client)

    out = await live_mod.fetch_live_signals("BSC", ETH_MAIN)

    assert out["tether_blacklisted"] is True
    url, payload = client.posts[0]
    assert "bsc" in url
    assert payload["params"][0]["to"] == live_mod.USDT_BSC


@pytest.mark.asyncio
async def test_an_unanswered_contract_call_is_marked_unverified_not_clean(monkeypatch, cache):
    for resp in (_Resp(503, {}), _Resp(200, {"result": "0x"}), _Resp(200, {"result": "0xzz"})):
        _use_client(monkeypatch, _Client(get_resp=_Resp(200, {"result": {}}), post_resp=resp))
        out = await live_mod.fetch_live_signals("ETH", ETH_MAIN)
        assert out["tether_blacklisted"] is False
        assert out["tether_checked"] is False
        assert {"name": "Tether isBlackListed", "freshness": "live"} not in out["sources"]
        cache.clear()


@pytest.mark.asyncio
async def test_tron_blacklist_uses_constant_result(monkeypatch, cache):
    _use_client(monkeypatch, _Client(get_resp=_Resp(200, {"result": {}}),
                                     post_resp=_Resp(200, {"constant_result": ["0x" + "0" * 63 + "1"]})))

    out = await live_mod.fetch_live_signals("TRON", TRON_MAIN)

    assert out["tether_blacklisted"] is True
    assert out["tether_checked"] is True


@pytest.mark.asyncio
async def test_tron_without_constant_result_is_unverified(monkeypatch, cache):
    _use_client(monkeypatch, _Client(get_resp=_Resp(200, {"result": {}}),
                                     post_resp=_Resp(200, {})))

    out = await live_mod.fetch_live_signals("TRON", TRON_MAIN)

    assert out["tether_checked"] is False


def test_tron_parameter_accepts_base58_and_hex_and_refuses_junk():
    assert live_mod._tron_address_param_placeholder(TRON_MAIN).endswith("a1" * 20)
    hex_param = live_mod._tron_address_param_placeholder(TRON_HEX_MAIN)
    assert len(hex_param) == 64 and hex_param.endswith("a1" * 20)  # ABI-padded word
    assert live_mod._tron_address_param_placeholder("") == ""
    assert live_mod._tron_address_param_placeholder("T" + "0" * 33) == ""  # 0 not base58
    assert live_mod._tron_address_param_placeholder("nonsense") == ""
