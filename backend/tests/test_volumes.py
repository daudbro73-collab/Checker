"""Inflow / outflow in USD — the two KPIs the PDF printed as "—".

The report has always had the labels. What it never had was a number under
them, because nothing produced `chain_data["inflow_usd"]`. These tests pin the
three judgement calls that make the number honest: mixed assets are summed in
dollars, missing timestamps count, unpriced assets are excluded and reported.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.prices import REFERENCE_PRICES  # noqa: E402
from services.volumes import compute_flow_usd  # noqa: E402

ADDR = "0xabc0000000000000000000000000000000000001"
OTHER = "0xdef0000000000000000000000000000000000002"


def tx(direction="in", value="100 USDT", age_seconds=3600, ts=None, sender=None, receiver=None):
    when = ts if ts is not None else time.time() - age_seconds
    return {
        "from": sender if sender is not None else (OTHER if direction == "in" else ADDR),
        "to": receiver if receiver is not None else (ADDR if direction == "in" else OTHER),
        "value": value,
        "timestamp": when,
    }


def test_inflow_and_outflow_are_summed_in_dollars():
    flow = compute_flow_usd(
        [tx("in", "100 USDT"), tx("in", "50 USDC"), tx("out", "20 USDT")],
        ADDR,
    )

    assert flow["inflow_usd"] == pytest.approx(150.0)
    assert flow["outflow_usd"] == pytest.approx(20.0)
    assert flow["priced"] == 3


def test_a_native_asset_is_converted_not_added_raw():
    rate = REFERENCE_PRICES["ETH"]

    flow = compute_flow_usd([tx("in", "2 ETH"), tx("in", "1000 USDT")], ADDR)

    assert flow["inflow_usd"] == pytest.approx(2 * rate + 1000)


def test_unpriced_assets_are_excluded_and_counted():
    flow = compute_flow_usd([tx("in", "100 USDT"), tx("in", "5000 SCRAP")], ADDR)

    assert flow["inflow_usd"] == pytest.approx(100.0)
    assert flow["unpriced"] == 1
    assert flow["priced"] == 1


def test_a_direction_with_nothing_priced_is_none_not_zero():
    # "$0" is a claim; a dash is a fact.
    flow = compute_flow_usd([tx("out", "5000 SCRAP")], ADDR)

    assert flow["outflow_usd"] is None
    assert flow["unpriced"] == 1


def test_transactions_older_than_the_window_are_left_out():
    flow = compute_flow_usd(
        [tx("in", "100 USDT", age_seconds=10), tx("in", "999 USDT", age_seconds=181 * 86400)],
        ADDR,
        window_days=90,
    )

    assert flow["inflow_usd"] == pytest.approx(100.0)
    assert flow["skipped"] == 1


def test_a_missing_timestamp_counts_because_it_is_missing_not_old():
    # Blockscout token transfers come back with timestamp 0 — that is where the
    # stablecoin flow lives, so dropping them would delete the money.
    flow = compute_flow_usd([tx("in", "2500 USDT", ts=0)], ADDR)

    assert flow["inflow_usd"] == pytest.approx(2500.0)


def test_transactions_that_are_not_ours_are_skipped():
    flow = compute_flow_usd(
        [tx("in", "100 USDT", sender=OTHER, receiver=OTHER)], ADDR
    )

    assert flow["inflow_usd"] is None
    assert flow["skipped"] == 1


def test_junk_rows_do_not_crash_the_report():
    flow = compute_flow_usd([None, "abc", 42, {"from": "", "to": ""}, tx("in", "10 USDT")], ADDR)

    assert flow["inflow_usd"] == pytest.approx(10.0)
    assert flow["skipped"] == 4


def test_an_empty_history_produces_dashes():
    flow = compute_flow_usd([], ADDR)

    assert flow == {"inflow_usd": None, "outflow_usd": None, "priced": 0,
                    "unpriced": 0, "skipped": 0, "window_days": 90}


def test_the_window_is_reported_so_the_report_can_say_which_one():
    assert compute_flow_usd([], ADDR, window_days=30)["window_days"] == 30


def test_a_broken_timestamp_is_treated_as_missing_not_as_old():
    flow = compute_flow_usd([tx("in", "100 USDT", ts=None) | {"timestamp": "yesterday"}], ADDR)

    assert flow["inflow_usd"] == pytest.approx(100.0)
