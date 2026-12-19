"""TON wallet stats from TonAPI: what a verdict on a TON wallet is built from.

Three things in `get_stats` decide whether a report is true or merely
confident:

* which jetton is USD₮. The ticker is chosen by whoever deployed the jetton, so
  a copy of USD₮ used to be shown as a verified Tether balance;
* the numbers. `decimals` and `amount` come from the same untrusted JSON, and
  one non-numeric value used to abort the whole loop — the wallet then read as
  holding no jettons at all;
* address poisoning, which only works if dust transfers are actually parsed.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import ton_service as ts  # noqa: E402
from services.ton_service import (  # noqa: E402
    USDT_TON_MASTER_BOUNCEABLE,
    USDT_TON_MASTER_RAW,
    TonService,
)

WALLET = "0:b113a994b5024a16719f69139328eb759596c38a25f59028b146fecdc3621dfe"
WALLET_BOUNCEABLE = USDT_TON_MASTER_BOUNCEABLE  # any valid bounceable form works
CONTACT = "EQCD39VS5jcptHL8vMjEXrzGaRcCVYto7HUn4bpAOg8xqB2N"
CLONE = "EQB2yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy8888"
FAKE_MASTER = "0:" + "a" * 64


class Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class FakeClient:
    """Answers by URL suffix; records the calls so reuse can be asserted."""

    def __init__(self, routes=None, boom=None):
        self.routes = routes or {}
        self.boom = boom or {}
        self.calls = []

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        for suffix, boom in self.boom.items():
            if url.endswith(suffix):
                raise boom
        for suffix, resp in self.routes.items():
            if url.endswith(suffix):
                return resp
        return Resp({}, status=404)


def _run(coro):
    import asyncio
    return asyncio.run(coro)


@pytest.fixture
def client(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(ts, "get_http_client", lambda: fake)
    return fake


def account(balance=5 * 10**9, is_scam=False, status="active"):
    return Resp({"balance": balance, "is_scam": is_scam, "status": status})


def jettons(*items):
    return Resp({"balances": list(items)})


def jetton(master, symbol="USDT", balance=10**6, decimals=6, verification="whitelist", name=None):
    payload = {"symbol": symbol, "address": master, "decimals": decimals,
               "verification": verification, "name": name or symbol}
    return {"jetton": payload, "balance": str(balance)}


def events(*events):
    return Resp({"events": list(events)})


def ton_transfer(sender, recipient, amount, comment="", tx_hash="0x1"):
    return {"event_id": tx_hash, "timestamp": 1_700_000_000, "actions": [{
        "type": "TonTransfer",
        "TonTransfer": {"amount": amount, "comment": comment,
                        "sender": {"address": sender}, "recipient": {"address": recipient}},
    }]}


# ───────────────────────────── the address itself ─────────────────────────────

def test_an_invalid_address_is_rejected_before_any_request(client):
    result = _run(TonService.get_stats("EQTooShort"))

    assert "Invalid TON address" in result["error"]
    assert client.calls == []


# ───────────────────────────── balances ─────────────────────────────

def test_native_balance_and_status_are_read(client):
    client.routes["/accounts/" + WALLET] = account(balance=5 * 10**9, status="active")

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["balance"] == 5.0
    assert result["balance_display"] == "5.0000 TON"
    assert result["ton_status"] == "active"
    assert result["balance_native_symbol"] == "TON"
    assert result["raw_address"] == WALLET


def test_a_scam_label_from_the_network_is_carried_through(client):
    client.routes["/accounts/" + WALLET] = account(is_scam=True)

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["is_scam"] is True


def test_the_official_usdt_jetton_is_the_usdt_balance(client):
    client.routes["/accounts/" + WALLET + "/jettons"] = jettons(
        jetton(USDT_TON_MASTER_RAW, symbol="USD₮", balance=2_500_000))

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["balance_usdt"] == 2.5
    assert result["verified_jettons"][0]["verified"] is True
    assert result["lookalike_jettons"] == []


def test_a_usdt_lookalike_never_becomes_the_usdt_balance(client):
    """The ticker is picked by the deployer. "USD" in the symbol used to be
    enough to be reported as a verified Tether balance."""
    client.routes["/accounts/" + WALLET + "/jettons"] = jettons(
        jetton(FAKE_MASTER, symbol="USDT", balance=10**12, verification="none"))

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["balance_usdt"] == 0.0
    entry = result["verified_jettons"][0]
    assert entry["verified"] is False
    assert entry["lookalike_of"] == "USD₮"
    assert result["lookalike_jettons"][0]["contract"] == FAKE_MASTER


def test_the_real_usdt_wins_even_when_a_clone_comes_first(client):
    client.routes["/accounts/" + WALLET + "/jettons"] = jettons(
        jetton(FAKE_MASTER, symbol="USDT", balance=10**12),
        jetton(USDT_TON_MASTER_RAW, symbol="USD₮", balance=3_000_000),
    )

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["balance_usdt"] == 3.0
    assert len(result["lookalike_jettons"]) == 1


def test_an_unrelated_jetton_is_listed_without_being_called_tether(client):
    client.routes["/accounts/" + WALLET + "/jettons"] = jettons(
        jetton("0:" + "b" * 64, symbol="NOT", balance=7 * 10**9, decimals=9))

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["balance_usdt"] == 0.0
    assert result["verified_jettons"][0]["symbol"] == "NOT"
    assert result["verified_jettons"][0]["balance"] == 7.0
    assert result["lookalike_jettons"] == []


@pytest.mark.parametrize("bad_decimals", ["abc", None, "", -1, 10_000, {}])
def test_nonsense_jetton_decimals_do_not_wipe_the_jetton_list(client, bad_decimals):
    """One contract with a garbage `decimals` used to raise out of the loop and
    the wallet then reported zero jettons."""
    client.routes["/accounts/" + WALLET + "/jettons"] = jettons(
        jetton(USDT_TON_MASTER_RAW, balance=2_500_000, decimals=bad_decimals),
        jetton("0:" + "b" * 64, symbol="NOT", balance=10**6, decimals=6))

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert len(result["verified_jettons"]) == 2
    assert result["verified_jettons"][1]["balance"] == 1.0


def test_junk_entries_in_the_jetton_list_are_skipped(client):
    client.routes["/accounts/" + WALLET + "/jettons"] = jettons(
        "nope", {"jetton": "nope"}, {"jetton": {}, "balance": "x"},
        jetton(USDT_TON_MASTER_RAW, balance=1_000_000))

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert [j.get("contract") for j in result["verified_jettons"]][-1] == USDT_TON_MASTER_RAW
    assert result["balance_usdt"] == 1.0


# ───────────────────────────── transfers ─────────────────────────────

def test_transfers_become_transactions_and_graph_edges(client):
    client.routes["/accounts/" + WALLET + "/events?limit=30"] = events(
        ton_transfer(CONTACT, WALLET_BOUNCEABLE, 2 * 10**9, tx_hash="0xabc"))

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["tx_count"] == 1
    tx = result["tx_list"][0]
    assert tx["value"] == "2.0000 TON"
    assert tx["explorer_url"] == "https://tonviewer.com/transaction/0xabc"
    assert result["graph_data"][0]["value"] == 2.0
    assert result["graph_data"][0]["timestamp"] == 1_700_000_000_000


def test_a_jetton_transfer_uses_its_own_decimals(client):
    event = {"event_id": "0xj", "timestamp": 1, "actions": [{
        "type": "JettonTransfer",
        "JettonTransfer": {
            "amount": 2_500_000, "comment": "",
            "sender": {"address": CONTACT}, "recipient": {"address": WALLET_BOUNCEABLE},
            "jetton": {"symbol": "USD₮", "decimals": 6, "address": USDT_TON_MASTER_RAW},
        },
    }]}
    client.routes["/accounts/" + WALLET + "/events?limit=30"] = events(event)

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["tx_list"][0]["value"] == "2.5000 USD₮"
    assert result["tx_list"][0]["currency"] == "USD₮"


def test_a_garbage_jetton_amount_does_not_lose_the_rest_of_the_history(client):
    broken = ton_transfer(CONTACT, WALLET_BOUNCEABLE, "not-a-number", tx_hash="0xbad")
    good = ton_transfer(CONTACT, WALLET_BOUNCEABLE, 10**9, tx_hash="0xgood")
    client.routes["/accounts/" + WALLET + "/events?limit=30"] = events(broken, good)

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert [t["hash"] for t in result["tx_list"]] == ["0xbad", "0xgood"]
    assert result["tx_list"][0]["value"] == "0.0000 TON"


def test_lists_where_the_api_promised_them_are_not_fatal(monkeypatch):
    fake = FakeClient(routes={
        "/accounts/" + WALLET: account(),
        "/jettons": Resp({"balances": "not-a-list"}),
        "/events?limit=30": Resp({"events": "not-a-list"}),
    })
    monkeypatch.setattr(ts, "get_http_client", lambda: fake)

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["tx_count"] == 0
    assert result["balance"] == 5.0


def test_a_spam_memo_on_a_dust_transfer_is_filtered_out(client):
    client.routes["/accounts/" + WALLET + "/events?limit=30"] = events(
        ton_transfer(CLONE, WALLET_BOUNCEABLE, 10**6,  # 0.001 TON
                     comment="Claim your airdrop at t.me/claim_gift_bot", tx_hash="0xspam"))

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["tx_count"] == 0
    assert result["spam_transactions_filtered"] == 1
    assert result["spam_transactions"][0]["tx_hash"] == "0xspam"
    assert result["graph_data"] == []


def test_a_legitimate_memo_on_a_real_transfer_is_kept(client):
    client.routes["/accounts/" + WALLET + "/events?limit=30"] = events(
        ton_transfer(CONTACT, WALLET_BOUNCEABLE, 10**9,
                     comment="Payment for design consultation #108"))

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["spam_transactions_filtered"] == 0
    assert result["tx_list"][0]["comment"].startswith("Payment")


def test_address_poisoning_is_detected_through_the_parsed_history(client):
    poison = "EQA1xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx9999"
    contact = "EQA111111111111111111111111111111111111111119999"
    client.routes["/accounts/" + WALLET + "/events?limit=30"] = events(
        ton_transfer(contact, WALLET_BOUNCEABLE, 5 * 10**9, tx_hash="0xreal"),
        ton_transfer(poison, WALLET_BOUNCEABLE, 10**6, tx_hash="0xdust"),
    )

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["anti_poisoning_shield_active"] is True
    alerts = result["address_poisoning_attacks"]
    assert len(alerts) == 1
    assert alerts[0]["tx_hash"] == "0xdust"


# ───────────────────────────── request discipline ─────────────────────────────

def test_the_shared_client_is_used_with_a_per_request_timeout(client):
    """A fresh httpx.AsyncClient per check meant a TLS handshake per check."""
    client.routes["/accounts/" + WALLET] = account()

    _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert client.calls, "no request was made"
    for url, kwargs in client.calls:
        assert kwargs.get("timeout") == ts.REQUEST_TIMEOUT
        assert kwargs.get("headers") == {"Accept": "application/json"}


def test_an_explorer_outage_degrades_instead_of_raising(client):
    boom = RuntimeError("connection reset")
    client.boom = {"/accounts/" + WALLET: boom}
    client.routes["/accounts/" + WALLET + "/jettons"] = jettons(
        jetton(USDT_TON_MASTER_RAW, balance=1_000_000))

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["balance"] == 0.0
    assert result["balance_usdt"] == 1.0  # the jettons call still answered
    assert "error" not in result


def test_a_non_200_from_tonapi_is_not_an_exception(client):
    client.routes["/accounts/" + WALLET] = Resp({}, status=500)
    client.routes["/accounts/" + WALLET + "/jettons"] = Resp({}, status=503)
    client.routes["/accounts/" + WALLET + "/events?limit=30"] = Resp({}, status=429)

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["balance"] == 0.0
    assert result["balance_usdt"] == 0.0
    assert result["tx_count"] == 0


def test_an_api_key_is_sent_when_configured(client, monkeypatch):
    monkeypatch.setenv("TONAPI_KEY", "secret-key")
    client.routes["/accounts/" + WALLET] = account()

    _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert client.calls[0][1]["headers"]["Authorization"] == "Bearer secret-key"


def test_without_a_key_no_authorization_header_is_sent(client, monkeypatch):
    monkeypatch.delenv("TONAPI_KEY", raising=False)
    client.routes["/accounts/" + WALLET] = account()

    _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert "Authorization" not in client.calls[0][1]["headers"]


def test_a_failing_jettons_or_events_request_still_returns_the_wallet(client):
    """Each of the three calls is best-effort: one outage must not lose the
    account balance or the rest of the history."""
    client.routes["/accounts/" + WALLET] = account(balance=3 * 10**9)
    client.boom = {"/jettons": RuntimeError("dns"), "/events?limit=30": RuntimeError("tls")}

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["balance"] == 3.0
    assert result["verified_jettons"] == []
    assert result["tx_count"] == 0


def test_actions_and_transfers_without_addresses_are_skipped(client):
    no_addresses = {"event_id": "0x1", "timestamp": 1, "actions": [
        {"type": "TonTransfer", "TonTransfer": {"amount": 1, "sender": {}, "recipient": {}}},
        {"type": "Unknown"},
        "not-an-action",
    ]}
    client.routes["/accounts/" + WALLET + "/events?limit=30"] = events(no_addresses)

    result = _run(TonService.get_stats(WALLET_BOUNCEABLE))

    assert result["tx_count"] == 0
    assert result["graph_data"] == []


def test_poisoning_ignores_an_unparseable_amount():
    alerts = ts.detect_address_poisoning(
        target_addr=WALLET,
        incoming_txs=[
            {"from": "EQA1xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx9999", "value": "not-a-number"},
            {"from": "EQA1xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx9999", "value": "0.001 TON"},
        ],
        all_counterparties=["EQA111111111111111111111111111111111111111119999"],
    )

    # The unreadable one is treated as dust and compared; the readable one matches.
    assert len(alerts) == 2


def test_the_jetton_master_matcher_accepts_both_forms():
    assert ts.is_official_usdt_jetton(USDT_TON_MASTER_RAW) is True
    assert ts.is_official_usdt_jetton(USDT_TON_MASTER_RAW.upper()) is True
    assert ts.is_official_usdt_jetton(USDT_TON_MASTER_BOUNCEABLE) is True
    assert ts.is_official_usdt_jetton(FAKE_MASTER) is False
    assert ts.is_official_usdt_jetton("") is False
    assert ts.is_official_usdt_jetton(None) is False
