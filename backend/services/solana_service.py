"""Solana blockchain service.
Provides:
- Native SOL balance (via getBalance)
- SPL USDT & USDC balances (via getTokenAccountsByOwner)
- Fake Token Mint detection (Anti-Scam Shield for Solana)
- Transaction history and parsed counterparty transfers
- Memo / Phishing program spam filtering
"""
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from services.http_client import get_http_client
from services.solana_address import validate_solana_address

logger = logging.getLogger("aml.solana_service")

# Official Solana SPL Stablecoin Mints
USDT_SOL_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
USDC_SOL_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

#: SPL Memo program — where a payer can leave free text (our claim code).
MEMO_PROGRAM_ID = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"
TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"

# Memo spam & phishing filter keywords
_SPAM_KEYWORDS = re.compile(
    r"(t\.me/|claim|airdrop|free\s*sol|free\s*usdt|bonus|gift|giveaway|reward|drainer|presale|whitelist|\.io|\.xyz|\.top|\.click)",
    re.IGNORECASE,
)


def _safe_float(value, default: float = 0.0) -> float:
    """Number from an untrusted JSON value instead of raising on it."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def usdt_transfer_amount(info: Dict[str, Any], token_balance: Optional[Dict[str, Any]]) -> float:
    """USDT amount from a parsed spl-token transfer instruction.

    `transferChecked` carries a `tokenAmount` with the UI value; plain
    `transfer` carries a raw integer, and its decimals live on the token
    account (`postTokenBalances[].uiTokenAmount.decimals`). Guessing 1e6 by
    "if the number looks big" was how a 9-decimal token became a 1000x payment.
    """
    amount = info.get("tokenAmount")
    if isinstance(amount, dict) and amount.get("uiAmount") is not None:
        return _safe_float(amount.get("uiAmount"))
    raw = info.get("amount")
    if raw is None:
        return 0.0
    decimals = 6
    if isinstance(token_balance, dict):
        ui = token_balance.get("uiTokenAmount") or {}
        if isinstance(ui, dict) and ui.get("decimals") is not None:
            decimals = int(_safe_float(ui.get("decimals"), 6))
    return _safe_float(raw) / (10 ** decimals)


class SolanaRPCUnavailable(RuntimeError):
    """No endpoint produced a JSON-RPC reply, so the call learned nothing.

    A node answering `{"result": null}` for `getTransaction` means "no such
    transaction" — that is an answer. Two endpoints timing out means we did not
    look. Callers need the difference: one is "your transfer is not here", the
    other is "try again in a minute".
    """


class SolanaService:
    RPC_ENDPOINTS = [
        "https://api.mainnet-beta.solana.com",
        "https://solana-rpc.publicnode.com",
    ]

    @classmethod
    async def _rpc_call(cls, method: str, params: list, timeout: float = 9.0) -> Optional[Any]:
        """Execute a JSON-RPC call with automatic fallback across public endpoints."""
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params,
        }
        answered = False
        # Shared client: a wallet check makes up to eight RPC calls, and this
        # used to open a fresh client (and a fresh TLS handshake) for each one.
        client = get_http_client()
        for endpoint in cls.RPC_ENDPOINTS:
            try:
                resp = await client.post(endpoint, json=payload, timeout=timeout)
                if resp.status_code != 200:
                    logger.warning("Solana RPC HTTP %s from %s on %s", resp.status_code, endpoint, method)
                    continue
                data = resp.json()
            except Exception as e:
                logger.debug("Solana RPC endpoint %s failed for %s: %s", endpoint, method, e)
                continue
            if "result" in data:
                # May legitimately be None (unknown signature / empty account).
                return data["result"]
            answered = True
            if "error" in data:
                logger.warning("Solana RPC error from %s on %s: %s", endpoint, method, data["error"])
        if answered:
            # The node replied, it just had no result to give: not an outage.
            return None
        raise SolanaRPCUnavailable(
            f"no endpoint answered {method} ({len(cls.RPC_ENDPOINTS)} tried)"
        )

    @classmethod
    async def get_wallet_stats(cls, address: str) -> Dict[str, Any]:
        """Stats for an address, or an error payload if the RPC is down.

        Returning zeros when nothing answered would describe a healthy empty
        wallet that does not exist.
        """
        try:
            return await cls._wallet_stats(address)
        except SolanaRPCUnavailable as exc:
            return {
                "chain": "SOL",
                "address": address,
                "balance": 0.0,
                "balance_native_symbol": "SOL",
                "balance_usdt": 0.0,
                "tx_count": 0,
                "tx_list": [],
                "error": str(exc),
            }

    @classmethod
    async def _wallet_stats(cls, address: str) -> Dict[str, Any]:
        """Gathers comprehensive on-chain stats for a Solana address."""
        ok, err = validate_solana_address(address)
        if not ok:
            return {
                "chain": "SOL",
                "address": address,
                "balance": 0.0,
                "balance_native_symbol": "SOL",
                "balance_usdt": 0.0,
                "tx_count": 0,
                "tx_list": [],
                "error": err or "Invalid Solana address",
            }

        # 1. Native SOL Balance (lamports / 1e9)
        balance_sol = 0.0
        bal_res = await cls._rpc_call("getBalance", [address])
        if bal_res and isinstance(bal_res, dict) and "value" in bal_res:
            balance_sol = round(bal_res["value"] / 1e9, 6)

        # 2. SPL Token Accounts (USDT, USDC, Fake Tokens)
        balance_usdt = 0.0
        balance_usdc = 0.0
        unverified_tokens = []
        token_accounts_res = await cls._rpc_call(
            "getTokenAccountsByOwner",
            [address, {"programId": TOKEN_PROGRAM_ID}, {"encoding": "jsonParsed"}]
        )

        if token_accounts_res and isinstance(token_accounts_res, dict):
            for item in token_accounts_res.get("value", []):
                try:
                    info = item.get("account", {}).get("data", {}).get("parsed", {}).get("info", {})
                    mint = info.get("mint", "")
                    amt_info = info.get("tokenAmount", {})
                    ui_amt = float(amt_info.get("uiAmount") or 0.0)

                    if mint == USDT_SOL_MINT:
                        balance_usdt += ui_amt
                    elif mint == USDC_SOL_MINT:
                        balance_usdc += ui_amt
                    elif ui_amt > 0:
                        # Every other SPL token is reported as unverified, not as
                        # a fake. The old check searched `str(info)` for "usdt"
                        # — a mint address does not carry a ticker, so it could
                        # never fire: real copycat tokens were never flagged,
                        # and the list was always empty.
                        # Reading a ticker needs Metaplex metadata, which this
                        # service does not fetch (documented gap).
                        unverified_tokens.append({
                            "contract": mint,
                            "balance": ui_amt,
                            "note": "Символ SPL-токена не читается: минт-адрес не содержит тикера",
                        })
                except Exception as e:
                    logger.debug("Error parsing Solana token account: %s", e)

        # 3. Transaction Signatures & Memo Spam Filter
        tx_list = []
        spam_filtered = 0
        sig_res = await cls._rpc_call("getSignaturesForAddress", [address, {"limit": 25}])

        if sig_res and isinstance(sig_res, list):
            for s in sig_res:
                sig_hash = s.get("signature")
                memo = s.get("memo") or ""
                block_time = s.get("blockTime") or 0
                err_val = s.get("err")

                # Filter spam/phishing memos
                if memo and _SPAM_KEYWORDS.search(memo):
                    spam_filtered += 1
                    continue

                tx_list.append({
                    "hash": sig_hash,
                    "timestamp": block_time,
                    "from": "",
                    "to": address,
                    "value": "0.0 SOL",
                    "status": "success" if err_val is None else "failed",
                    "memo": memo if memo else None,
                })

        # Enrich up to 5 recent transactions with actual amounts and counterparties
        for tx in tx_list[:5]:
            sig = tx["hash"]
            try:
                tx_detail = await cls._rpc_call(
                    "getTransaction",
                    [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}]
                )
            except SolanaRPCUnavailable as exc:
                # Keep the signatures we already have; enrichment is optional.
                logger.debug("Solana enrichment stopped on %s: %s", sig, exc)
                break
            if tx_detail and isinstance(tx_detail, dict):
                try:
                    meta = tx_detail.get("meta", {})
                    msg = tx_detail.get("transaction", {}).get("message", {})
                    keys = [k.get("pubkey") if isinstance(k, dict) else str(k) for k in msg.get("accountKeys", [])]
                    if keys:
                        sender = keys[0]
                        tx["from"] = sender
                        if len(keys) > 1 and sender.lower() == address.lower():
                            tx["to"] = keys[1]

                        # The wallet's own balance change, not accountKeys[0].
                        # For an incoming transfer accountKeys[0] is the sender,
                        # so the old code showed the sender's outflow (plus its
                        # fee) as the amount this wallet received.
                        pre_bals = meta.get("preBalances") or []
                        post_bals = meta.get("postBalances") or []
                        wallet_index = next(
                            (i for i, key in enumerate(keys) if key.lower() == address.lower()),
                            None,
                        )
                        if (wallet_index is not None
                                and wallet_index < len(pre_bals)
                                and wallet_index < len(post_bals)):
                            delta = (post_bals[wallet_index] - pre_bals[wallet_index]) / 1e9
                            if delta < 0 and wallet_index == 0:
                                # The fee payer's delta includes the network fee,
                                # which was not sent to the counterparty.
                                delta += _safe_float(meta.get("fee")) / 1e9
                            tx["value"] = f"{abs(delta):.4f} SOL"
                            tx["direction"] = "in" if delta > 0 else "out"
                except Exception as e:
                    logger.debug("Failed parsing Solana tx %s: %s", sig, e)

        # Signatures we actually kept. Counting the raw list included the spam
        # entries the filter had just dropped, so a wallet with 20 spam memos
        # showed 20 transactions and an empty history.
        tx_count = len(tx_list)

        return {
            "chain": "SOL",
            "address": address,
            "type": "SOL",
            "balance": balance_sol,
            "balance_display": f"{balance_sol:.4f} SOL",
            "balance_native_symbol": "SOL",
            "balance_usdt": round(balance_usdt, 2),
            "balance_usdc": round(balance_usdc, 2),
            # Kept for the risk engine, which escalates any entry to CRITICAL.
            # Solana gives us no ticker, so nothing here is provably a fake:
            # see `unverified_tokens` and `token_metadata_available`.
            "fake_tokens": [],
            "unverified_tokens": unverified_tokens,
            "token_metadata_available": False,
            "tx_count": tx_count,
            "tx_list": tx_list,
            "spam_transactions_filtered": spam_filtered,
            "explorer_url": f"https://solscan.io/account/{address}",
        }

    @staticmethod
    def _extract_memo(msg: Dict[str, Any]) -> Optional[str]:
        """Read the SPL Memo instruction's text, if the payer added one.

        Solana memos are a separate instruction whose `parsed` is just the
        string. jsonParsed encoding gives us that directly.
        """
        instructions = msg.get("instructions") or []
        for ix in instructions:
            if not isinstance(ix, dict):
                continue
            if ix.get("program") == "spl-memo" or ix.get("programId") == MEMO_PROGRAM_ID:
                parsed = ix.get("parsed")
                if isinstance(parsed, str):
                    return parsed.strip() or None
                if isinstance(parsed, dict):
                    text = parsed.get("memo") or parsed.get("message")
                    if isinstance(text, str) and text.strip():
                        return text.strip()
        return None

    @classmethod
    async def verify_tx(cls, signature: str, expected_dest: str) -> Dict[str, Any]:
        """
        Verify on-chain that a Solana transaction transferred USDT SPL tokens to expected_dest.
        Checks both token balances delta (postTokenBalances vs preTokenBalances)
        and parsed SPL token instructions (transfer / transferChecked).
        """
        signature = (signature or "").strip()
        expected_dest = (expected_dest or "").strip()
        if not signature or not expected_dest:
            return {"verified": False, "error": "Signature and expected destination required"}

        try:
            tx_detail = await cls._rpc_call(
                "getTransaction",
                [signature, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
            )
        except SolanaRPCUnavailable as exc:
            return {"verified": False, "error": str(exc), "unavailable": True}
        if not tx_detail or not isinstance(tx_detail, dict):
            return {"verified": False, "error": "Transaction not found on Solana"}

        meta = tx_detail.get("meta") or {}
        if meta.get("err") is not None:
            return {"verified": False, "error": f"Transaction failed on Solana: {meta.get('err')}"}

        block_time = tx_detail.get("blockTime")
        if block_time:
            now_ts = datetime.now(timezone.utc).timestamp()
            if (now_ts - block_time) > 7200:
                return {"verified": False, "error": "Transaction expired (older than 2 hours)"}

        msg = tx_detail.get("transaction", {}).get("message", {})
        account_keys = [k.get("pubkey") if isinstance(k, dict) else str(k) for k in msg.get("accountKeys", [])]
        sender = account_keys[0] if account_keys else "Unknown"

        # 1. Search postTokenBalances vs preTokenBalances
        post_tokens = meta.get("postTokenBalances") or []
        pre_tokens = meta.get("preTokenBalances") or []
        pre_map = {
            f"{t.get('accountIndex')}_{t.get('mint')}": float(
                (t.get("uiTokenAmount") or {}).get("uiAmount") or 0.0
            )
            for t in pre_tokens
        }

        for pt in post_tokens:
            mint = pt.get("mint", "")
            owner = pt.get("owner", "")
            if owner.lower() == expected_dest.lower() and mint == USDT_SOL_MINT:
                post_amt = float((pt.get("uiTokenAmount") or {}).get("uiAmount") or 0.0)
                idx = pt.get("accountIndex")
                pre_amt = pre_map.get(f"{idx}_{mint}", 0.0)
                diff = round(post_amt - pre_amt, 2)
                if diff > 0:
                    return {
                        "verified": True,
                        "amount": diff,
                        "currency": "USDT",
                        "sender": sender,
                        "memo": cls._extract_memo(msg),
                    }

        # 2. Parsed instructions (spl-token transfer / transferChecked)
        #
        # The instruction's `destination` is a token account (ATA), not a
        # wallet, so it can only be matched to the deposit address through the
        # owner recorded in postTokenBalances. The previous version compared the
        # ATA with the wallet address and, when that failed, fell through an
        # `or` whose second half (`authority != expected_dest`) is true for
        # essentially every transfer. Repro before this fix: a transfer of a
        # self-minted token to the attacker's own address returned
        # {"verified": True, "amount": 50.0, "currency": "USDT"} — enough to
        # credit a balance through /payments/confirm.
        instructions = list(msg.get("instructions") or []) + list(meta.get("innerInstructions") or [])
        balances_by_index = {}
        for entry in post_tokens:
            if isinstance(entry, dict) and entry.get("accountIndex") is not None:
                balances_by_index[entry["accountIndex"]] = entry
        key_index = {str(key): i for i, key in enumerate(account_keys)}

        for item in instructions:
            if not isinstance(item, dict):
                continue
            ixs = item.get("instructions") if isinstance(item.get("instructions"), list) else [item]
            for ix in ixs:
                parsed = ix.get("parsed") if isinstance(ix, dict) else None
                if not isinstance(parsed, dict):
                    continue
                if parsed.get("type") not in ("transfer", "transferChecked"):
                    continue
                info = parsed.get("info") or {}
                if not isinstance(info, dict):
                    continue
                dest_account = str(info.get("destination") or "")
                index = key_index.get(dest_account)
                token_balance = balances_by_index.get(index) if index is not None else None
                mint = str(info.get("mint") or (token_balance or {}).get("mint") or "")
                owner = str((token_balance or {}).get("owner") or "")
                # Only USDT, and only when the receiving token account provably
                # belongs to the deposit address.
                if mint != USDT_SOL_MINT:
                    continue
                if owner.lower() != expected_dest.lower():
                    continue
                amt = round(usdt_transfer_amount(info, token_balance), 2)
                if amt > 0:
                    return {
                        "verified": True,
                        "amount": amt,
                        "currency": "USDT",
                        "sender": sender,
                        "memo": cls._extract_memo(msg),
                    }

        return {"verified": False, "error": "No matching USDT transfer to payment address"}
