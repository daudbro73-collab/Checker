"""Solana: deposit verification and wallet stats.

`SolanaService.verify_tx` decides whether money arrived. Before this file it
accepted a transfer of *any* token to *any* address as "USDT to our deposit
address", because the instruction's token account was compared with the wallet
and the failing comparison fell through an `or` that is true for almost every
transfer. The first test here is that repro.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.solana_service as sol  # noqa: E402
from services.solana_service import (  # noqa: E402
    USDC_SOL_MINT,
    USDT_SOL_MINT,
    SolanaService,
    usdt_transfer_amount,
)

REAL_CLIENT = httpx.AsyncClient

WALLET = "9WzDXwBbmkg8ZTbNMqUxQRAyrZzDsGYdLVL9zYtAWWM"
DEPOSIT = "8Dq2Z1Y9zLk9s6mJm2nQ3f9o8Kq3QpzMNpKZ4m8yQvAq"
OTHER = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
ATA = "AtaAccount111111111111111111111111111111111"
FAKE_MINT = "Fake111111111111111111111111111111111111111"


def route(monkeypatch, results=None, boom=False):
    """Answer JSON-RPC by method; `results` maps method → result."""
    results = results or {}
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        payload = _json.loads(request.content)
        calls.append((payload["method"], payload.get("params")))
        if boom:
            raise httpx.ConnectTimeout("no route")
        if payload["method"] not in results:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": None})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": results[payload["method"]]})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(sol, "get_http_client", lambda: REAL_CLIENT(transport=transport))
    return calls


def transaction(instructions, post_tokens=(), pre_tokens=(), keys=(WALLET,), **meta_extra):
    meta = {"err": None, "postTokenBalances": list(post_tokens),
            "preTokenBalances": list(pre_tokens), "innerInstructions": []}
    meta.update(meta_extra)
    return {"blockTime": int(time.time()), "meta": meta,
            "transaction": {"message": {"accountKeys": list(keys),
                                        "instructions": list(instructions)}}}


def transfer(destination, amount="5000000", mint=None, checked=False, authority=WALLET):
    info = {"source": WALLET, "destination": destination, "authority": authority}
    if checked:
        info["mint"] = mint
        info["tokenAmount"] = {"amount": amount, "decimals": 6, "uiAmount": int(amount) / 1e6}
    else:
        info["amount"] = amount
    return {"program": "spl-token", "parsed": {"type": "transferChecked" if checked else "transfer",
                                               "info": info}}


def token_balance(index, mint, owner, ui_amount, decimals=6):
    return {"accountIndex": index, "mint": mint, "owner": owner,
            "uiTokenAmount": {"uiAmount": ui_amount, "decimals": decimals}}


# ─────────────────────── the deposit-verification bypass ───────────────────────

@pytest.mark.asyncio
async def test_a_transfer_of_a_self_minted_token_to_the_attacker_is_rejected(monkeypatch):
    """Repro from before the fix: this returned verified=True, 50.0 USDT."""
    tx = transaction([transfer(WALLET, amount="50000000")], keys=(WALLET,))
    route(monkeypatch, {"getTransaction": tx})

    result = await SolanaService.verify_tx("sig", DEPOSIT)

    assert result["verified"] is False
    assert "No matching USDT transfer" in result["error"]


@pytest.mark.asyncio
async def test_usdt_to_an_account_owned_by_someone_else_is_rejected(monkeypatch):
    tx = transaction([transfer(ATA, mint=USDT_SOL_MINT, checked=True)],
                     post_tokens=[token_balance(1, USDT_SOL_MINT, OTHER, 5.0)],
                     keys=(WALLET, ATA))
    route(monkeypatch, {"getTransaction": tx})

    assert (await SolanaService.verify_tx("sig", DEPOSIT))["verified"] is False


@pytest.mark.asyncio
async def test_a_checked_transfer_to_our_token_account_verifies(monkeypatch):
    tx = transaction([transfer(ATA, mint=USDT_SOL_MINT, checked=True, amount="5000000")],
                     post_tokens=[token_balance(1, USDT_SOL_MINT, DEPOSIT, 5.0)],
                     keys=(WALLET, ATA))
    route(monkeypatch, {"getTransaction": tx})

    result = await SolanaService.verify_tx("sig", DEPOSIT)

    assert result["verified"] is True
    assert result["amount"] == 5.0
    assert result["currency"] == "USDT"


@pytest.mark.asyncio
async def test_a_plain_transfer_is_scaled_by_the_token_accounts_decimals(monkeypatch):
    """Plain `transfer` carries a raw integer. The old code guessed 1e6 "if the
    number looks big", so a 9-decimal token became a 1000x payment."""
    tx = transaction([transfer(ATA, amount="5" + "0" * 6)],
                     post_tokens=[token_balance(1, USDT_SOL_MINT, DEPOSIT, 5.0)],
                     keys=(WALLET, ATA))
    route(monkeypatch, {"getTransaction": tx})

    assert (await SolanaService.verify_tx("sig", DEPOSIT))["amount"] == 5.0


@pytest.mark.asyncio
async def test_a_transfer_without_a_token_balance_entry_is_not_provable(monkeypatch):
    """No postTokenBalances entry: the owner of the destination cannot be
    established, so the transfer must not be credited."""
    tx = transaction([transfer(ATA, mint=FAKE_MINT, checked=True)], keys=(WALLET, ATA))
    route(monkeypatch, {"getTransaction": tx})

    assert (await SolanaService.verify_tx("sig", DEPOSIT))["verified"] is False


@pytest.mark.asyncio
async def test_inner_instructions_are_searched_too(monkeypatch):
    inner = {"index": 1, "instructions": [transfer(ATA, mint=USDT_SOL_MINT, checked=True)]}
    tx = transaction([], post_tokens=[token_balance(1, USDT_SOL_MINT, DEPOSIT, 5.0)],
                     keys=(WALLET, ATA), innerInstructions=[inner])
    route(monkeypatch, {"getTransaction": tx})

    assert (await SolanaService.verify_tx("sig", DEPOSIT))["verified"] is True


@pytest.mark.asyncio
async def test_the_token_balance_delta_path_still_works(monkeypatch):
    tx = transaction([], post_tokens=[token_balance(1, USDT_SOL_MINT, DEPOSIT, 15.0)],
                     pre_tokens=[token_balance(1, USDT_SOL_MINT, DEPOSIT, 5.0)],
                     keys=(WALLET, ATA))
    route(monkeypatch, {"getTransaction": tx})

    result = await SolanaService.verify_tx("sig", DEPOSIT)

    assert (result["verified"], result["amount"]) == (True, 10.0)


@pytest.mark.asyncio
async def test_a_balance_decrease_is_not_a_payment(monkeypatch):
    tx = transaction([], post_tokens=[token_balance(1, USDT_SOL_MINT, DEPOSIT, 5.0)],
                     pre_tokens=[token_balance(1, USDT_SOL_MINT, DEPOSIT, 15.0)],
                     keys=(WALLET, ATA))
    route(monkeypatch, {"getTransaction": tx})

    assert (await SolanaService.verify_tx("sig", DEPOSIT))["verified"] is False


@pytest.mark.asyncio
async def test_usdc_does_not_pay_a_usdt_invoice(monkeypatch):
    tx = transaction([transfer(ATA, mint=USDC_SOL_MINT, checked=True)],
                     post_tokens=[token_balance(1, USDC_SOL_MINT, DEPOSIT, 5.0)],
                     keys=(WALLET, ATA))
    route(monkeypatch, {"getTransaction": tx})

    assert (await SolanaService.verify_tx("sig", DEPOSIT))["verified"] is False


@pytest.mark.asyncio
async def test_the_instruction_path_verifies_when_the_balance_delta_is_flat(monkeypatch):
    """Step 2 is the fallback for a transfer whose token balance delta does not
    show up (already zeroed in the same tx)."""
    tx = transaction([transfer(ATA, mint=USDT_SOL_MINT, checked=True, amount="5000000")],
                     post_tokens=[token_balance(1, USDT_SOL_MINT, DEPOSIT, 5.0)],
                     pre_tokens=[token_balance(1, USDT_SOL_MINT, DEPOSIT, 5.0)],
                     keys=(WALLET, ATA))
    route(monkeypatch, {"getTransaction": tx})

    result = await SolanaService.verify_tx("sig", DEPOSIT)

    assert (result["verified"], result["amount"]) == (True, 5.0)


@pytest.mark.asyncio
async def test_junk_instructions_are_skipped(monkeypatch):
    junk = [
        "not-an-instruction",
        {"parsed": "not-a-dict"},
        {"parsed": {"type": "approve", "info": {}}},
        {"parsed": {"type": "transfer", "info": "not-a-dict"}},
        {"parsed": {"type": "transfer", "info": {"destination": ATA, "amount": "0"}}},
    ]
    tx = transaction(junk, post_tokens=[token_balance(1, USDT_SOL_MINT, DEPOSIT, 0.0)],
                     keys=(WALLET, ATA))
    route(monkeypatch, {"getTransaction": tx})

    assert (await SolanaService.verify_tx("sig", DEPOSIT))["verified"] is False


# ─────────────────────── the rest of verify_tx ───────────────────────

@pytest.mark.asyncio
async def test_a_missing_signature_or_destination_is_rejected_before_any_call(monkeypatch):
    calls = route(monkeypatch)

    assert (await SolanaService.verify_tx("", DEPOSIT))["verified"] is False
    assert (await SolanaService.verify_tx("sig", ""))["verified"] is False
    assert calls == []


@pytest.mark.asyncio
async def test_an_unknown_signature_is_not_found(monkeypatch):
    route(monkeypatch, {"getTransaction": None})

    result = await SolanaService.verify_tx("sig", DEPOSIT)

    assert result == {"verified": False, "error": "Transaction not found on Solana"}


@pytest.mark.asyncio
async def test_a_failed_transaction_is_rejected(monkeypatch):
    tx = transaction([], err="InstructionError")
    route(monkeypatch, {"getTransaction": tx})

    assert "failed on Solana" in (await SolanaService.verify_tx("sig", DEPOSIT))["error"]


@pytest.mark.asyncio
async def test_an_expired_transaction_is_rejected(monkeypatch):
    tx = transaction([transfer(ATA, mint=USDT_SOL_MINT, checked=True)],
                     post_tokens=[token_balance(1, USDT_SOL_MINT, DEPOSIT, 5.0)],
                     keys=(WALLET, ATA))
    tx["blockTime"] = int(time.time()) - 3 * 3600
    route(monkeypatch, {"getTransaction": tx})

    assert "expired" in (await SolanaService.verify_tx("sig", DEPOSIT))["error"]


@pytest.mark.asyncio
async def test_an_rpc_outage_is_reported_as_an_outage(monkeypatch):
    route(monkeypatch, boom=True)

    result = await SolanaService.verify_tx("sig", DEPOSIT)

    assert result["verified"] is False
    assert result.get("unavailable") is True


@pytest.mark.asyncio
async def test_the_memo_is_taken_from_the_instruction(monkeypatch):
    memo = {"program": "spl-memo", "parsed": "CLAIM-12345"}
    tx = transaction([transfer(ATA, mint=USDT_SOL_MINT, checked=True), memo],
                     post_tokens=[token_balance(1, USDT_SOL_MINT, DEPOSIT, 5.0)],
                     keys=(WALLET, ATA))
    route(monkeypatch, {"getTransaction": tx})

    assert (await SolanaService.verify_tx("sig", DEPOSIT))["memo"] == "CLAIM-12345"


def test_memo_extraction_accepts_both_encodings():
    assert SolanaService._extract_memo({"instructions": [{"program": "spl-memo", "parsed": " hi "}]}) == "hi"
    assert SolanaService._extract_memo({"instructions": [
        {"programId": sol.MEMO_PROGRAM_ID, "parsed": {"memo": "code"}}]}) == "code"
    assert SolanaService._extract_memo({"instructions": [{"parsed": ""}]}) is None
    assert SolanaService._extract_memo({"instructions": ["nope", None]}) is None
    assert SolanaService._extract_memo({}) is None


def test_transfer_amount_prefers_the_checked_ui_value():
    assert usdt_transfer_amount({"tokenAmount": {"uiAmount": 7.5}}, None) == 7.5
    assert usdt_transfer_amount({"amount": "2500000"}, {"uiTokenAmount": {"decimals": 6}}) == 2.5
    assert usdt_transfer_amount({"amount": "2500000000"}, {"uiTokenAmount": {"decimals": 9}}) == 2.5
    assert usdt_transfer_amount({}, None) == 0.0
    assert usdt_transfer_amount({"amount": "abc"}, None) == 0.0


# ─────────────────────── wallet stats ───────────────────────

def stats_payload(balance=2_500_000_000, tokens=(), signatures=(), details=None):
    return {
        "getBalance": {"value": balance},
        "getTokenAccountsByOwner": {"value": [
            {"account": {"data": {"parsed": {"info": {
                "mint": mint,
                "tokenAmount": {"uiAmount": ui},
            }}}}} for mint, ui in tokens]},
        "getSignaturesForAddress": list(signatures),
        "getTransaction": (details or {}),
    }


@pytest.mark.asyncio
async def test_native_and_stablecoin_balances(monkeypatch):
    route(monkeypatch, stats_payload(tokens=[(USDT_SOL_MINT, 12.5), (USDC_SOL_MINT, 3.0)]))

    result = await SolanaService.get_wallet_stats(WALLET)

    assert result["balance"] == 2.5
    assert result["balance_display"] == "2.5000 SOL"
    assert result["balance_usdt"] == 12.5
    assert result["balance_usdc"] == 3.0
    assert result["unverified_tokens"] == []


@pytest.mark.asyncio
async def test_an_unknown_spl_token_is_unverified_not_fake(monkeypatch):
    """The old check searched the mint address for "usdt", which a base58 string
    never contains — copycat tokens were never flagged, and the list was
    always empty."""
    route(monkeypatch, stats_payload(tokens=[(FAKE_MINT, 1_000_000.0)]))

    result = await SolanaService.get_wallet_stats(WALLET)

    assert result["fake_tokens"] == []
    assert result["token_metadata_available"] is False
    assert result["unverified_tokens"][0]["contract"] == FAKE_MINT


@pytest.mark.asyncio
async def test_junk_token_accounts_are_skipped(monkeypatch):
    good = stats_payload(tokens=[(USDT_SOL_MINT, 1.0)])
    good["getTokenAccountsByOwner"]["value"].insert(0, {"account": "nope"})
    good["getTokenAccountsByOwner"]["value"].append({"account": {"data": {"parsed": {"info": {
        "mint": USDC_SOL_MINT, "tokenAmount": {"uiAmount": "abc"}}}}}})
    route(monkeypatch, good)

    result = await SolanaService.get_wallet_stats(WALLET)

    assert result["balance_usdt"] == 1.0
    assert result["balance_usdc"] == 0.0


@pytest.mark.asyncio
async def test_spam_memos_are_filtered_and_not_counted(monkeypatch):
    signatures = [
        {"signature": "sig1", "memo": "Claim your airdrop at t.me/gift", "blockTime": 1},
        {"signature": "sig2", "memo": "invoice 42", "blockTime": 2},
        {"signature": "sig3", "memo": None, "blockTime": 3, "err": {"x": 1}},
    ]
    route(monkeypatch, stats_payload(signatures=signatures))

    result = await SolanaService.get_wallet_stats(WALLET)

    assert result["spam_transactions_filtered"] == 1
    assert [t["hash"] for t in result["tx_list"]] == ["sig2", "sig3"]
    assert result["tx_count"] == 2  # spam is not a transaction in the history
    assert result["tx_list"][1]["status"] == "failed"


@pytest.mark.asyncio
async def test_the_value_is_the_wallets_own_balance_change(monkeypatch):
    signatures = [{"signature": "sig1", "memo": None, "blockTime": 1}]
    detail = {
        "meta": {"preBalances": [10 * 10**9, 1 * 10**9],
                 "postBalances": [9 * 10**9, 2 * 10**9],
                 "fee": 5000},
        "transaction": {"message": {"accountKeys": [{"pubkey": OTHER}, {"pubkey": WALLET}]}},
    }
    route(monkeypatch, stats_payload(signatures=signatures, details=detail))

    result = await SolanaService.get_wallet_stats(WALLET)

    tx = result["tx_list"][0]
    assert tx["value"] == "1.0000 SOL"   # WALLET's own delta, not the payer's
    assert tx["direction"] == "in"
    assert tx["from"] == OTHER


@pytest.mark.asyncio
async def test_the_fee_is_not_counted_as_a_transfer_for_the_payer(monkeypatch):
    signatures = [{"signature": "sig1", "memo": None, "blockTime": 1}]
    detail = {
        "meta": {"preBalances": [10 * 10**9, 1 * 10**9],
                 "postBalances": [8_999_995_000, 2 * 10**9],
                 "fee": 5000},
        "transaction": {"message": {"accountKeys": [{"pubkey": WALLET}, {"pubkey": OTHER}]}},
    }
    route(monkeypatch, stats_payload(signatures=signatures, details=detail))

    result = await SolanaService.get_wallet_stats(WALLET)

    tx = result["tx_list"][0]
    assert tx["value"] == "1.0000 SOL"
    assert tx["direction"] == "out"
    assert tx["to"] == OTHER


@pytest.mark.asyncio
async def test_a_transaction_without_the_wallet_keeps_the_default_value(monkeypatch):
    signatures = [{"signature": "sig1", "memo": None, "blockTime": 1}]
    detail = {"meta": {"preBalances": [1], "postBalances": [0]},
              "transaction": {"message": {"accountKeys": [{"pubkey": OTHER}]}}}
    route(monkeypatch, stats_payload(signatures=signatures, details=detail))

    result = await SolanaService.get_wallet_stats(WALLET)

    assert result["tx_list"][0]["value"] == "0.0 SOL"


@pytest.mark.asyncio
async def test_enrichment_stops_when_the_rpc_dies_mid_history(monkeypatch):
    signatures = [{"signature": "sig1", "memo": None, "blockTime": 1},
                  {"signature": "sig2", "memo": None, "blockTime": 2}]
    payload = stats_payload(signatures=signatures)
    attempts = {"getTransaction": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        method = _json.loads(request.content)["method"]
        if method == "getTransaction":
            attempts["getTransaction"] += 1
            raise httpx.ConnectTimeout("node gone")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": payload.get(method)})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(sol, "get_http_client", lambda: REAL_CLIENT(transport=transport))

    result = await SolanaService.get_wallet_stats(WALLET)

    # The signatures we already had are kept, and enrichment stops instead of
    # asking the dead node once per transaction.
    assert [t["hash"] for t in result["tx_list"]] == ["sig1", "sig2"]
    # One signature attempted = one call per endpoint, then stop. Without the
    # break it would be one call per endpoint per transaction.
    assert attempts["getTransaction"] == len(SolanaService.RPC_ENDPOINTS)


@pytest.mark.asyncio
async def test_a_malformed_transaction_detail_is_not_fatal(monkeypatch):
    signatures = [{"signature": "sig1", "memo": None, "blockTime": 1}]
    bad = {"meta": "nope", "transaction": "nope"}
    route(monkeypatch, stats_payload(signatures=signatures, details=bad))

    result = await SolanaService.get_wallet_stats(WALLET)

    assert result["tx_list"][0]["value"] == "0.0 SOL"


@pytest.mark.asyncio
async def test_an_invalid_address_is_reported_as_such(monkeypatch):
    calls = route(monkeypatch)

    result = await SolanaService.get_wallet_stats("not-an-address")

    assert "Invalid Solana address" in result["error"]
    assert calls == []


@pytest.mark.asyncio
async def test_a_dead_rpc_is_an_error_not_an_empty_wallet(monkeypatch):
    route(monkeypatch, boom=True)

    result = await SolanaService.get_wallet_stats(WALLET)

    assert "error" in result
    assert "no endpoint answered" in result["error"]


@pytest.mark.asyncio
async def test_the_shared_client_is_used(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"value": 0}})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(sol, "get_http_client", lambda: REAL_CLIENT(transport=transport))

    await SolanaService._rpc_call("getBalance", [WALLET])

    assert seen and str(seen[0].url).startswith("https://api.mainnet-beta.solana.com")


@pytest.mark.asyncio
async def test_a_non_200_endpoint_falls_back_to_the_next(monkeypatch):
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(str(request.url))
        if len(attempts) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"value": 7}})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(sol, "get_http_client", lambda: REAL_CLIENT(transport=transport))

    assert await SolanaService._rpc_call("getBalance", [WALLET]) == {"value": 7}
    assert len(attempts) == 2


@pytest.mark.asyncio
async def test_an_error_reply_is_not_an_outage(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32601}})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(sol, "get_http_client", lambda: REAL_CLIENT(transport=transport))

    assert await SolanaService._rpc_call("nope", []) is None
