"""Golden regression tests for risk engine."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.risk_engine import calculate_risk_score


def test_direct_sanction_is_critical():
    score, factors, level, meta = calculate_risk_score(
        {"is_sanctioned": True, "source": "OFAC", "category": "Sanctions", "reason": "SDN"},
        {"tx_list": [], "tx_count": 0, "balance": 0},
        address="0xabc",
    )
    assert score >= 95
    assert level == "CRITICAL"
    assert factors[0]["signal_type"] == "sanctions"


def test_tether_style_hit_critical():
    score, factors, level, meta = calculate_risk_score(
        {"is_sanctioned": True, "source": "Tether", "category": "Frozen", "reason": "blacklist"},
        {},
        address="Txxx",
    )
    assert score == 95
    assert level == "CRITICAL"


def test_clean_new_wallet_stays_safe_or_caution():
    score, factors, level, meta = calculate_risk_score(
        {"is_sanctioned": False},
        {"tx_count": 0, "balance": 0, "tx_list": []},
        address="0xclean",
    )
    assert level in ("SAFE", "CAUTION")
    assert score < 40
    assert meta.get("behavioural_cap_applied") is True


def test_behavioural_only_capped_at_caution():
    # High velocity + thin history + high volume patterns without external signals
    now = __import__("time").time()
    txs = [
        {"from": "0xa", "to": "0xclean", "value": "1000", "timestamp": now - i}
        for i in range(15)
    ]
    score, factors, level, meta = calculate_risk_score(
        {"is_sanctioned": False},
        {"tx_count": 3, "balance": 500, "tx_list": txs},
        address="0xclean",
    )
    assert level == "CAUTION" or level == "SAFE"
    assert level != "WARNING"
    assert level != "CRITICAL"
    assert score < 40


def test_dust_filtered_from_exposure():
    now = __import__("time").time()
    address = "0xvictim"
    txs = [
        {"from": "0xbad", "to": address, "value": "1", "timestamp": now - 100},  # dust
        {"from": "0xok", "to": address, "value": "5000", "timestamp": now - 200},
    ]
    chain = {
        "tx_count": 2,
        "balance": 100,
        "tx_list": txs,
        "counterparty_sanctions": {
            "direct_hits": 1,
            "distinct_sanctioned": 1,
            "categories": ["Sanctions"],
            "exposure_events": [
                {"address": "0xbad", "value": 1, "timestamp": now - 100, "direction": "in", "category": "Sanctions", "source": "OFAC"},
            ],
        },
    }
    score, factors, level, meta = calculate_risk_score(
        {"is_sanctioned": False}, chain, address=address
    )
    assert meta["dust_filtered"] >= 1
    assert meta["exposure_pct_in_90d"] == 0.0


def test_exposure_raises_with_meaningful_volume():
    now = __import__("time").time()
    address = "0xvictim"
    txs = [
        {"from": "0xbad", "to": address, "value": "400", "timestamp": now - 100},
        {"from": "0xok", "to": address, "value": "600", "timestamp": now - 200},
    ]
    chain = {
        "tx_count": 2,
        "balance": 100,
        "tx_list": txs,
        "counterparty_sanctions": {
            "direct_hits": 1,
            "distinct_sanctioned": 1,
            "categories": ["Sanctions"],
            "exposure_events": [
                {"address": "0xbad", "value": 400, "timestamp": now - 100, "direction": "in", "category": "Sanctions", "source": "OFAC"},
            ],
        },
    }
    score, factors, level, meta = calculate_risk_score(
        {"is_sanctioned": False}, chain, address=address
    )
    assert meta["exposure_pct_in_90d"] > 30
    assert meta["has_external_signal"] is True
    assert score >= 25


def test_address_validation():
    from services.address_validation import validate_address
    assert validate_address("ETH", "0x53b6936513e738f44fb50d2b9476730c0ab3bfc1")[0]
    assert not validate_address("ETH", "not-an-address")[0]
    assert validate_address("TRON", "TJ8c14Nj9j7xAB4dbGeiX9h8unkKHxuWwb")[0]
    assert validate_address("BTC", "bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq")[0]
    assert not validate_address("AVAX", "0x53b6936513e738f44fb50d2b9476730c0ab3bfc1")[0]


# ─────────────────── units: dollars, not native amounts ───────────────────
# The dust filter is documented as "< $10" and the exposure share as a share of
# inbound *volume*. Both used to compare native units against dollars, which is
# only correct for stablecoins: 2 ETH (~$5k) counted as dust, 0.0004 ETH (~$1)
# did not, and 5 ETH was added to 5 USDT as if they were the same unit.

def _incoming_chain(events, tx_values=None):
    import time as _time

    now = _time.time()
    values = tx_values or [ev["value"] for ev in events]
    txs = [
        {"from": "0xbad", "to": "0xvictim", "value": value, "timestamp": now - 100}
        for value in values
    ]
    return {
        "tx_count": len(txs),
        "balance": 0,
        "tx_list": txs,
        "counterparty_sanctions": {
            "direct_hits": len(events),
            "distinct_sanctioned": 1,
            "categories": ["Sanctions"],
            "exposure_events": [
                {"address": "0xbad", "direction": "in", "category": "Sanctions",
                 "source": "OFAC", "timestamp": now - 100, **ev}
                for ev in events
            ],
        },
    }


def test_two_eth_is_not_dust():
    chain = _incoming_chain(
        [{"value": "2 ETH", "usd": 5000.0}],
        tx_values=["2 ETH"],
    )

    _, _, level, meta = calculate_risk_score({"is_sanctioned": False}, chain, address="0xvictim")

    assert meta["dust_filtered"] == 0
    assert meta["exposure_pct_in_90d"] == 100.0
    assert level != "SAFE"
    assert level != "CAUTION"


def test_half_an_eth_is_not_dust_either():
    chain = _incoming_chain([{"value": "0.5 ETH", "usd": 1250.0}], tx_values=["0.5 ETH"])

    _, _, _, meta = calculate_risk_score({"is_sanctioned": False}, chain, address="0xvictim")

    assert meta["dust_filtered"] == 0


def test_one_usdt_stays_dust():
    chain = _incoming_chain([{"value": "1 USDT", "usd": 1.0}], tx_values=["1 USDT"])

    _, _, _, meta = calculate_risk_score({"is_sanctioned": False}, chain, address="0xvictim")

    assert meta["dust_filtered"] == 1
    assert meta["exposure_pct_in_90d"] == 0.0


def test_the_exposure_share_does_not_add_eth_to_usdt():
    # 1 ETH of sanctioned inflow against 1000 USDT of clean inflow: the share is
    # ~71%, not the 0.1% that summing 1 + 1000 native units produced.
    chain = _incoming_chain(
        [{"value": "1 ETH", "usd": 2500.0}],
        tx_values=["1 ETH", "1000 USDT"],
    )

    _, _, _, meta = calculate_risk_score({"is_sanctioned": False}, chain, address="0xvictim")

    assert meta["exposure_pct_in_90d"] > 60


def test_an_unpriced_token_does_not_dilute_the_exposure_share():
    chain = _incoming_chain(
        [{"value": "1000 USDT", "usd": 1000.0}],
        tx_values=["1000 USDT", "500000 SCRAP"],
    )

    _, _, _, meta = calculate_risk_score({"is_sanctioned": False}, chain, address="0xvictim")

    assert meta["exposure_pct_in_90d"] == 100.0


def test_a_token_transfer_without_a_timestamp_is_not_dropped():
    chain = {
        "tx_count": 1,
        "balance": 0,
        "tx_list": [{"from": "0xbad", "to": "0xvictim", "value": "5000 USDT", "timestamp": 0}],
        "counterparty_sanctions": {
            "direct_hits": 1,
            "distinct_sanctioned": 1,
            "categories": ["Sanctions"],
            "exposure_events": [
                {"address": "0xbad", "direction": "in", "category": "Sanctions",
                 "source": "OFAC", "value": "5000 USDT", "usd": 5000.0, "timestamp": 0},
            ],
        },
    }

    _, _, level, meta = calculate_risk_score({"is_sanctioned": False}, chain, address="0xvictim")

    assert meta["exposure_pct_in_90d"] == 100.0
    assert level != "SAFE"
    assert level != "CAUTION"
