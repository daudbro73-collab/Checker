"""The USD reference table: what it prices, and what it refuses to price.

The rule these tests protect: a number without a rate must never quietly become
a dollar figure. The old behaviour — treating every native amount as USD — is
what made "2 ETH" look like dust and made an inflow KPI nobody could reproduce.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import prices  # noqa: E402


def test_a_stablecoin_is_one_for_one():
    assert prices.to_usd("1500.0000 USDT") == pytest.approx(1500.0)
    assert prices.to_usd("12 USDC") == pytest.approx(12.0)


def test_a_native_amount_is_converted_at_its_rate():
    rate = prices.REFERENCE_PRICES["ETH"]

    assert prices.to_usd("2 ETH") == pytest.approx(2 * rate)


def test_a_bare_number_keeps_its_historical_meaning_as_dollars():
    # Payloads that fed this code used to carry plain numbers that were already
    # dollars; changing that would silently re-scale every legacy report.
    assert prices.to_usd(42) == pytest.approx(42.0)
    assert prices.to_usd("42") == pytest.approx(42.0)


def test_an_unknown_token_is_not_a_dollar():
    assert prices.to_usd("1500 SCRAP") is None
    assert prices.to_usd("12 100200300 (TRC-10)") is None


def test_garbage_is_unparseable_rather_than_zero():
    for value in (None, "", "   ", "abc", "ETH", True, [], {}):
        amount, symbol = prices.parse_value(value)
        assert amount is None


def test_symbol_is_normalised_and_trc10_noise_is_dropped():
    amount, symbol = prices.parse_value("1500 SCRAP (TRC-10)")

    assert amount == pytest.approx(1500.0)
    assert symbol == "SCRAP"


def test_thousands_separators_are_tolerated():
    assert prices.to_usd("1,234.5 USDT") == pytest.approx(1234.5)


def test_operator_overrides_win_over_the_table(monkeypatch):
    monkeypatch.setenv("AML_PRICE_OVERRIDES", '{"ETH": 3100}')

    assert prices.to_usd("1 ETH") == pytest.approx(3100.0)


def test_a_broken_override_file_does_not_take_the_report_down(monkeypatch):
    monkeypatch.setenv("AML_PRICE_OVERRIDES", "{not json")

    assert prices.to_usd("1 ETH") == pytest.approx(prices.REFERENCE_PRICES["ETH"])


def test_override_entries_that_are_not_positive_numbers_are_ignored(monkeypatch):
    monkeypatch.setenv("AML_PRICE_OVERRIDES", '{"ETH": 0, "SOL": "cheap", "TON": 5}')

    assert prices.to_usd("1 ETH") == pytest.approx(prices.REFERENCE_PRICES["ETH"])
    assert prices.to_usd("1 SOL") == pytest.approx(prices.REFERENCE_PRICES["SOL"])
    assert prices.to_usd("1 TON") == pytest.approx(5.0)


def test_a_non_object_override_is_ignored(monkeypatch):
    monkeypatch.setenv("AML_PRICE_OVERRIDES", "[1, 2, 3]")

    assert prices.to_usd("1 ETH") == pytest.approx(prices.REFERENCE_PRICES["ETH"])


# ───────────────────────────── formatting ─────────────────────────────

def test_dollars_are_formatted_with_separators():
    assert prices.format_usd(1234.4) == "$1,234"
    assert prices.format_usd(0) == "$0"


def test_nothing_is_formatted_for_nothing():
    assert prices.format_usd(None) is None
    assert prices.format_usd(float("nan")) is None
    assert prices.format_usd(float("inf")) is None
    assert prices.format_usd("n/a") is None


def test_the_table_and_its_date_are_dated_on_purpose():
    assert prices.PRICES_AS_OF
    assert "USDT" in prices.REFERENCE_PRICES
    assert all(rate > 0 for rate in prices.REFERENCE_PRICES.values())


def test_symbols_that_mean_nothing_are_treated_as_absent():
    for raw in ("—", "-", "?", "", None):
        assert prices.normalize_symbol(raw) is None


def test_stablecoins_are_recognised_case_insensitively():
    assert prices.is_stable("usdt") is True
    assert prices.is_stable("USDC") is True
    assert prices.is_stable("SCRAP") is False
    assert prices.is_stable(None) is False
