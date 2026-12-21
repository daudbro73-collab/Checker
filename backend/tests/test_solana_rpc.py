"""Solana RPC: "no such transaction" and "nobody answered" are different facts.

`_rpc_call` used to return None for both, so a dead RPC looked like a wallet
with zero balance and, on the deposit path, like a transaction that does not
match our addresses. Both are answers the product should never invent.
"""
from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.solana_service as solana_module  # noqa: E402
from services.solana_service import (  # noqa: E402
    USDT_SOL_MINT,
    SolanaRPCUnavailable,
    SolanaService,
)

REAL_CLIENT = httpx.AsyncClient  # captured before any patching

WALLET = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"
DEST = "8Dq2Z1Y9zLk9s6mJm2nQ3f9o8Kq3QpzMNpKZ4m8yQvAq"


def rpc(monkeypatch, handler):
    """Serve every JSON-RPC POST from an in-process transport.

    The service uses the shared client from `services.http_client`, so the
    transport is injected there instead of on httpx itself.
    """
    transport = httpx.MockTransport(handler)

    def factory(*args, **kwargs):
        return REAL_CLIENT(transport=transport)

    monkeypatch.setattr(solana_module, "get_http_client", factory)


def reply(result, *, method="getTransaction"):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})
    return handler


@pytest.mark.asyncio
async def test_result_is_returned_as_is(monkeypatch):
    rpc(monkeypatch, reply({"value": 1_000_000_000}))
    assert await SolanaService._rpc_call("getBalance", [WALLET]) == {"value": 1_000_000_000}


@pytest.mark.asyncio
async def test_null_result_means_no_such_transaction_not_an_outage(monkeypatch):
    """Solana answers `{"result": null}` for an unknown signature."""
    rpc(monkeypatch, reply(None))
    assert await SolanaService._rpc_call("getTransaction", ["sig"]) is None


@pytest.mark.asyncio
async def test_every_endpoint_failing_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out")

    rpc(monkeypatch, handler)
    with pytest.raises(SolanaRPCUnavailable) as exc:
        await SolanaService._rpc_call("getTransaction", ["sig"])

    assert "no endpoint answered" in str(exc.value)


@pytest.mark.asyncio
async def test_http_errors_count_as_unreachable(monkeypatch):
    rpc(monkeypatch, lambda request: httpx.Response(502))
    with pytest.raises(SolanaRPCUnavailable):
        await SolanaService._rpc_call("getBalance", [WALLET])


@pytest.mark.asyncio
async def test_json_rpc_error_is_an_answer_not_an_outage(monkeypatch):
    """The node understood the request and rejected it; retrying will not help."""
    rpc(monkeypatch, lambda request: httpx.Response(200, json={
        "jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "invalid params"},
    }))
    assert await SolanaService._rpc_call("getBalance", ["bad"]) is None


@pytest.mark.asyncio
async def test_second_endpoint_takes_over(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("first node is down")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": [1, 2, 3]})

    rpc(monkeypatch, handler)
    assert await SolanaService._rpc_call("getSignaturesForAddress", [WALLET]) == [1, 2, 3]


@pytest.mark.asyncio
async def test_verify_tx_reports_an_rpc_outage(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable")

    rpc(monkeypatch, handler)
    result = await SolanaService.verify_tx("sig", DEST)

    assert result["verified"] is False
    assert result["unavailable"] is True
    assert "no endpoint answered" in result["error"]


@pytest.mark.asyncio
async def test_verify_tx_reports_an_unknown_signature_as_not_found(monkeypatch):
    rpc(monkeypatch, reply(None))
    result = await SolanaService.verify_tx("sig", DEST)

    assert result["verified"] is False
    assert "not found" in result["error"].lower()
    assert "unavailable" not in result


@pytest.mark.asyncio
async def test_wallet_stats_fail_loudly_instead_of_reporting_zero(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable")

    rpc(monkeypatch, handler)
    stats = await SolanaService.get_wallet_stats(WALLET)

    assert stats["error"].startswith("no endpoint answered")
    assert stats["chain"] == "SOL"


@pytest.mark.asyncio
async def test_wallet_stats_still_work_when_rpc_answers(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        payload = request.content.decode()
        if '"getBalance"' in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"value": 2_500_000_000}})
        if '"getTokenAccountsByOwner"' in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"value": [{
                "account": {"data": {"parsed": {"info": {
                    "mint": USDT_SOL_MINT, "tokenAmount": {"uiAmount": 12.5},
                }}}},
            }]}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": []})

    rpc(monkeypatch, handler)
    stats = await SolanaService.get_wallet_stats(WALLET)

    assert "error" not in stats
    assert stats["balance"] == 2.5
    assert stats["balance_usdt"] == 12.5


@pytest.mark.asyncio
async def test_history_enrichment_survives_a_dying_rpc(monkeypatch):
    """Signatures already fetched are kept; enrichment is best-effort."""
    def handler(request: httpx.Request) -> httpx.Response:
        payload = request.content.decode()
        if '"getBalance"' in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"value": 1_000_000_000}})
        if '"getTokenAccountsByOwner"' in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"value": []}})
        if '"getSignaturesForAddress"' in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": [
                {"signature": "sig1", "blockTime": 1730000000, "err": None, "memo": None},
            ]})
        raise httpx.ConnectError("enrichment call dies")

    rpc(monkeypatch, handler)
    stats = await SolanaService.get_wallet_stats(WALLET)

    assert "error" not in stats
    assert [tx["hash"] for tx in stats["tx_list"]] == ["sig1"]


@pytest.mark.asyncio
async def test_usdt_balance_on_sol_falls_back_to_zero_without_crashing(monkeypatch):
    from services.chain import ChainService

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable")

    rpc(monkeypatch, handler)
    assert await ChainService.get_usdt_balance("SOL", WALLET) == 0.0
