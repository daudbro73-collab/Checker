"""Fake-asset detection: an unknown issuer is not an impostor.

`evaluate_token_balances` decides whether a wallet holds a clone of USDT/USDC.
Two ways to get it wrong, both of them costing a real user:

* call a genuine token fake — the report turns CRITICAL on an honest wallet;
* let a hostile token switch the check off — a clone then passes as clean.

The regression that started this file: BUSD was missing from the ETH map, so a
real BUSD was reported as an impersonation.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import token_security as ts  # noqa: E402

USDT_ETH = "0xdac17f958d2ee523a2206206994597c13d831ec7"
USDC_ETH = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
BUSD_ETH = "0x4fabb145d64652a948d72533023f6e7a623c7c53"
USDT_BSC = "0x55d398326f99059ff775485246999027b3197955"
USDT_TRON = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"


def token(symbol, address, name="", decimals=18, value="1000000000000000000"):
    return {"token": {"symbol": symbol, "name": name, "address": address,
                      "decimals": decimals}, "value": value}


# ───────────────────────────── genuine assets ─────────────────────────────

@pytest.mark.parametrize("chain,symbol,address", [
    ("ETH", "USDT", USDT_ETH),
    ("ETH", "USDC", USDC_ETH),
    ("ETH", "BUSD", BUSD_ETH),
    ("BSC", "USDT", USDT_BSC),
    ("BSC", "BSC-USD", USDT_BSC),
    ("TRON", "USDT", USDT_TRON),
])
def test_a_genuine_stablecoin_is_verified(chain, symbol, address):
    """Including BUSD on Ethereum, which used to be called a fake asset."""
    result = ts.evaluate_token_balances(chain, [token(symbol, address)])

    assert result["has_fake_assets"] is False
    assert result["asset_status"] == "VERIFIED"
    assert [t["symbol"] for t in result["verified_tokens"]] == [symbol]


def test_address_matching_ignores_case():
    result = ts.evaluate_token_balances("ETH", [token("USDT", USDT_ETH.upper().replace("0X", "0x"))])

    assert result["asset_status"] == "VERIFIED"


def test_a_genuine_token_balance_is_converted_with_its_decimals():
    result = ts.evaluate_token_balances("ETH", [token("USDC", USDC_ETH, decimals=6, value="2500000")])

    assert result["verified_tokens"][0]["balance"] == pytest.approx(2.5)


# ───────────────────────────── impostors ─────────────────────────────

@pytest.mark.parametrize("chain,symbol,address,claim", [
    ("ETH", "USDT", "0x" + "1" * 40, "USDT"),
    ("ETH", "BUSD", "0x" + "2" * 40, "BUSD"),
    ("BSC", "USDC", "0x" + "3" * 40, "USDC"),
    ("TRON", "USDT", "T" + "9" * 33, "USDT"),
])
def test_a_clone_of_a_known_asset_is_critical(chain, symbol, address, claim):
    result = ts.evaluate_token_balances(chain, [token(symbol, address, name=symbol)])

    assert result["has_fake_assets"] is True
    assert result["asset_status"] == "COMPROMISED"
    assert result["fake_tokens"][0]["risk"] == "CRITICAL"
    assert result["fake_tokens"][0]["impersonating"] == claim
    assert "Поддельный токен" in result["fake_tokens"][0]["reason"]


def test_a_name_claiming_tether_is_checked_even_with_a_harmless_symbol():
    result = ts.evaluate_token_balances("ETH", [token("USDX", "0x" + "4" * 40, name="Tether USD")])

    assert result["has_fake_assets"] is True
    assert result["fake_tokens"][0]["impersonating"] == "USDT"


def test_a_clone_on_a_chain_without_a_reference_is_unverified_not_fake():
    """No official address for the chain = we cannot tell. Saying "fake" here is
    a false accusation; saying "verified" would be worse."""
    result = ts.evaluate_token_balances("DOGE", [token("USDT", "0x" + "5" * 40)])

    assert result["has_fake_assets"] is False
    assert result["asset_status"] == "STANDARD"
    assert result["unknown_tokens"][0]["status"] == "UNVERIFIED_NO_REFERENCE"
    assert result["unknown_tokens"][0]["claims"] == "USDT"


def test_an_unrelated_token_is_simply_unknown():
    result = ts.evaluate_token_balances("ETH", [token("PEPE", "0x" + "6" * 40)])

    assert result["asset_status"] == "STANDARD"
    assert result["unknown_tokens"][0]["symbol"] == "PEPE"
    assert "claims" not in result["unknown_tokens"][0]


# ───────────────────────────── hostile metadata ─────────────────────────────

@pytest.mark.parametrize("bad_decimals", ["abc", None, "", -5, 1000, {}, []])
def test_nonsense_decimals_do_not_break_the_wallet_check(bad_decimals):
    """A token contract controls this field. `int()` on it used to raise, and
    the caller swallows the exception — turning the check off silently."""
    result = ts.evaluate_token_balances("ETH", [token("PEPE", "0x" + "7" * 40,
                                                     decimals=bad_decimals)])

    assert result["asset_status"] == "STANDARD"
    assert result["unknown_tokens"][0]["balance"] >= 0


def test_a_garbage_balance_becomes_zero_not_an_exception():
    result = ts.evaluate_token_balances("ETH", [token("PEPE", "0x" + "8" * 40, value={"bad": 1})])

    assert result["unknown_tokens"][0]["balance"] == 0.0


def test_an_item_without_a_contract_is_skipped():
    result = ts.evaluate_token_balances("ETH", [token("USDT", "")])

    assert result["asset_status"] == "STANDARD"
    assert result["unknown_tokens"] == []


def test_a_malformed_item_is_skipped_not_fatal():
    items = [{"token": "not-a-dict"}, token("USDC", USDC_ETH), None]

    result = ts.evaluate_token_balances("ETH", items)

    assert result["has_fake_assets"] is False
    assert len(result["verified_tokens"]) == 1


def test_no_tokens_is_a_standard_wallet():
    result = ts.evaluate_token_balances("ETH", [])

    assert result == {
        "has_fake_assets": False,
        "fake_tokens": [],
        "verified_tokens": [],
        "unknown_tokens": [],
        "all_tokens_count": 0,
        "asset_status": "STANDARD",
        "headline": "Все ключевые стейблкоины оригинальны и проверены",
    }


# ───────────────────────────── the map itself ─────────────────────────────

def test_every_protected_symbol_has_a_reference_on_the_scanned_chains():
    """A protected symbol with no address on a chain is what caused the BUSD
    false positive. Scanned chains are the ones the Blockscout path uses."""
    for chain in ("ETH", "BSC"):
        for symbol in ts.PROTECTED_SYMBOLS:
            canonical = ts.CLAIM_ALIASES.get(symbol, symbol)
            if canonical in ("USDT", "USDC"):
                assert canonical in ts.GENUINE_TOKENS[chain], f"{chain}/{canonical} missing"


def test_the_reference_contracts_look_like_addresses():
    for chain, mapping in ts.GENUINE_TOKENS.items():
        for symbol, address in mapping.items():
            assert address == address.lower(), f"{chain}/{symbol} must be lowercase"
            if chain == "TRON":
                assert address.startswith("t") and len(address) == 34
            else:
                assert address.startswith("0x") and len(address) == 42


# ───────────────────────────── GoPlus enrichment ─────────────────────────────

class Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class Client:
    def __init__(self, resp):
        self.resp = resp

    async def get(self, *a, **kw):
        return self.resp


def _run(coro):
    import asyncio
    return asyncio.run(coro)


def test_goplus_flags_a_honeypot(monkeypatch):
    payload = {"result": {USDT_ETH: {"is_honeypot": "1", "is_mintable": "0",
                                     "buy_tax": "0", "sell_tax": "0.5",
                                     "cannot_sell_all": "1"}}}
    monkeypatch.setattr(ts, "get_http_client", lambda: Client(Resp(payload)))

    result = _run(ts.check_goplus_token_security("ETH", USDT_ETH))

    assert result["is_honeypot"] is True
    assert result["safe"] is False
    assert any("Honeypot" in r for r in result["risks"])
    assert any("Грабительская комиссия" in r for r in result["risks"])
    assert any("всего объема" in r for r in result["risks"])


def test_goplus_flags_an_open_mint(monkeypatch):
    payload = {"result": {USDT_ETH: {"is_honeypot": "0", "is_mintable": "1",
                                     "buy_tax": "0", "sell_tax": "0"}}}
    monkeypatch.setattr(ts, "get_http_client", lambda: Client(Resp(payload)))

    result = _run(ts.check_goplus_token_security("ETH", USDT_ETH))

    assert any("Открытый минт" in r for r in result["risks"])
    assert result["safe"] is False


def test_goplus_says_safe_for_a_clean_token(monkeypatch):
    payload = {"result": {USDT_ETH: {"is_honeypot": "0", "is_mintable": "0",
                                     "buy_tax": "0.01", "sell_tax": "0.02"}}}
    monkeypatch.setattr(ts, "get_http_client", lambda: Client(Resp(payload)))

    result = _run(ts.check_goplus_token_security("ETH", USDT_ETH))

    assert result["safe"] is True
    assert result["risks"] == []


@pytest.mark.parametrize("chain,address", [("TRON", USDT_TRON), ("ETH", ""), ("SOL", "x")])
def test_goplus_is_skipped_where_it_has_no_coverage(chain, address):
    assert _run(ts.check_goplus_token_security(chain, address)) is None


def test_goplus_http_error_returns_none(monkeypatch):
    monkeypatch.setattr(ts, "get_http_client", lambda: Client(Resp({}, status=500)))

    assert _run(ts.check_goplus_token_security("ETH", USDT_ETH)) is None


def test_goplus_unknown_contract_returns_none(monkeypatch):
    monkeypatch.setattr(ts, "get_http_client", lambda: Client(Resp({"result": {}})))

    assert _run(ts.check_goplus_token_security("ETH", USDT_ETH)) is None


def test_goplus_network_failure_is_not_an_exception(monkeypatch):
    class Boom:
        async def get(self, *a, **kw):
            raise RuntimeError("connection reset")

    monkeypatch.setattr(ts, "get_http_client", lambda: Boom())

    assert _run(ts.check_goplus_token_security("ETH", USDT_ETH)) is None
