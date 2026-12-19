"""TON blockchain service using TonAPI.io.
Provides:
- Native TON balance & Jetton USDT balance
- Decoded transaction history & counterparty flows
- Anti-Address Poisoning detection (spoofing attacks)
- Memo / Payload spam & phishing filtering
"""
import logging
import os
import re
from typing import Any, Dict, List
from services.http_client import get_http_client
from services.token_security import parse_decimals
from services.ton_address import parse_and_validate_ton_address

logger = logging.getLogger("aml.ton_service")

# Official Tether USD₮ Jetton Master Contract on TON
USDT_TON_MASTER_RAW = "0:b113a994b5024a16719f69139328eb759596c38a25f59028b146fecdc3621dfe"
USDT_TON_MASTER_BOUNCEABLE = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"

#: The only jetton master that may be reported as USD₮. A jetton's symbol is
#: chosen by whoever deployed it, so "USD" in the ticker proves nothing.
_USDT_MASTERS = {USDT_TON_MASTER_RAW.lower(), USDT_TON_MASTER_BOUNCEABLE.lower()}

#: Per-request ceiling. TonAPI occasionally takes longer than httpx's 5s default
#: for an address with a long history, and a timeout here reads as "no history".
REQUEST_TIMEOUT = 10.0

_SPAM_KEYWORDS = re.compile(
    r"(t\.me/|claim|airdrop|free\s*ton|free\s*usdt|bonus|gift|giveaway|reward|drainer|presale|whitelist)",
    re.IGNORECASE,
)


def _as_dict(value: Any) -> Dict[str, Any]:
    """A JSON sub-object, or {} — TonAPI omits and reshapes fields freely."""
    return value if isinstance(value, dict) else {}


def _to_float(value: Any, default: float = 0.0) -> float:
    """Number from an untrusted JSON value instead of raising on it."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def is_official_usdt_jetton(master_address: str) -> bool:
    """Is this jetton master the real Tether USD₮ on TON?"""
    return (master_address or "").strip().lower() in _USDT_MASTERS


def detect_address_poisoning(
    target_addr: str,
    incoming_txs: List[Dict[str, Any]],
    all_counterparties: List[str],
) -> List[Dict[str, Any]]:
    """
    Detects Address Poisoning Attacks.
    Scammers generate vanity addresses with matching prefix and suffix
    and send dust transactions to place the fake address in victim's history.
    """
    poisoning_alerts = []
    # Only compare against established counterparties
    frequent_contacts = [cp for cp in all_counterparties if cp and len(cp) >= 40]

    for tx in incoming_txs:
        sender = tx.get("from") or ""
        try:
            val = float(str(tx.get("value", "0")).split()[0])
        except (ValueError, TypeError):
            val = 0.0
        # Poisoning attacks are almost always dust (< 0.05 TON or < 0.1 USDT)
        if val > 0.05 or len(sender) < 40:
            continue

        for contact in frequent_contacts:
            if contact.lower() == sender.lower():
                continue
            # Check 4-character prefix and suffix collision
            prefix_match = sender[:4].lower() == contact[:4].lower()
            suffix_match = sender[-4:].lower() == contact[-4:].lower()
            if prefix_match and suffix_match:
                poisoning_alerts.append({
                    "fake_sender": sender,
                    "target_contact": contact,
                    "dust_amount": val,
                    "tx_hash": tx.get("hash"),
                    "note": f"Адрес {sender[:6]}...{sender[-4:]} имитирует контакт {contact[:6]}...{contact[-4:]}",
                })
                break

    return poisoning_alerts


class TonService:
    BASE_URL = "https://tonapi.io/v2"

    @staticmethod
    def _headers() -> Dict[str, str]:
        token = os.getenv("TONAPI_KEY", "")
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    @classmethod
    async def get_stats(cls, address: str) -> Dict[str, Any]:
        """Fetch full TON account state, Jetton balances, and transaction graph data."""
        ok, err, parsed = parse_and_validate_ton_address(address)
        if not ok or not parsed:
            return {"error": f"Invalid TON address: {err}"}

        raw_addr = parsed["raw"]
        friendly_addr = parsed["bounceable"]
        non_bounceable = parsed["non_bounceable"]

        headers = cls._headers()
        balance_ton = 0.0
        balance_usdt = 0.0
        is_scam = False
        status = "uninit"
        tx_list = []
        graph_data = []
        verified_jettons = []
        spam_transactions = []
        lookalike_jettons = []
        all_incoming = []
        seen_counterparties = set()

        # Shared client: this used to be a fresh httpx.AsyncClient per call, so
        # every TON check paid a new TCP + TLS handshake to tonapi.io.
        client = get_http_client()
        # 1. Account details
        try:
            r_acc = await client.get(f"{cls.BASE_URL}/accounts/{raw_addr}",
                                     headers=headers, timeout=REQUEST_TIMEOUT)
            if r_acc.status_code == 200:
                data = _as_dict(r_acc.json())
                balance_ton = _to_float(data.get("balance")) / 1e9
                is_scam = bool(data.get("is_scam"))
                status = data.get("status", "active")
        except Exception as e:
            logger.warning("TonAPI account query failed: %s", e)

        # 2. Jetton balances (USDT and others)
        try:
            r_jet = await client.get(f"{cls.BASE_URL}/accounts/{raw_addr}/jettons",
                                    headers=headers, timeout=REQUEST_TIMEOUT)
            if r_jet.status_code == 200:
                jet_data = _as_dict(r_jet.json()).get("balances") or []
                for item in jet_data:
                    if not isinstance(item, dict):
                        continue
                    jetton = _as_dict(item.get("jetton"))
                    symbol = str(jetton.get("symbol") or "").strip().upper()
                    master = str(jetton.get("address") or "").strip().lower()
                    # A jetton contract picks its own decimals; a non-numeric
                    # value used to raise and abort the whole loop, which
                    # reported the wallet as holding no jettons at all.
                    decimals = parse_decimals(jetton, default=6)
                    j_bal = _to_float(item.get("balance")) / (10 ** decimals)

                    if is_official_usdt_jetton(master):
                        balance_usdt = j_bal
                        verified_jettons.append({
                            "symbol": "USD₮",
                            "name": "Tether USD₮ (TON)",
                            "balance": j_bal,
                            "contract": master,
                            "verified": True,
                        })
                    else:
                        entry = {
                            "symbol": symbol,
                            "name": jetton.get("name"),
                            "balance": j_bal,
                            "contract": master,
                            "verified": jetton.get("verification") == "whitelist",
                        }
                        # "USD" in the ticker is not an issuer: a copy of
                        # USD₮ is one deploy away and would otherwise be
                        # shown as a verified balance.
                        if "USD" in symbol:
                            entry["verified"] = False
                            entry["lookalike_of"] = "USD₮"
                            lookalike_jettons.append(entry)
                        verified_jettons.append(entry)
        except Exception as e:
            logger.warning("TonAPI jettons query failed: %s", e)

        # 3. Events & Decoded Transfers
        try:
            r_ev = await client.get(f"{cls.BASE_URL}/accounts/{raw_addr}/events?limit=30",
                                   headers=headers, timeout=REQUEST_TIMEOUT)
            if r_ev.status_code == 200:
                events = _as_dict(r_ev.json()).get("events") or []
                for ev in events:
                    if not isinstance(ev, dict):
                        continue
                    actions = ev.get("actions") or []
                    timestamp = _to_float(ev.get("timestamp"))
                    tx_hash = ev.get("event_id")

                    for act in actions:
                        if not isinstance(act, dict):
                            continue
                        act_type = act.get("type")
                        sender_addr = ""
                        recipient_addr = ""
                        amount = 0.0
                        currency = "TON"
                        comment = ""

                        if act_type == "TonTransfer":
                            detail = _as_dict(act.get("TonTransfer"))
                            sender_data = _as_dict(detail.get("sender"))
                            recipient_data = _as_dict(detail.get("recipient"))
                            sender_addr = sender_data.get("address") or ""
                            recipient_addr = recipient_data.get("address") or ""
                            amount = _to_float(detail.get("amount")) / 1e9
                            currency = "TON"
                            comment = detail.get("comment") or ""

                        elif act_type == "JettonTransfer":
                            detail = _as_dict(act.get("JettonTransfer"))
                            sender_data = _as_dict(detail.get("sender"))
                            recipient_data = _as_dict(detail.get("recipient"))
                            sender_addr = sender_data.get("address") or ""
                            recipient_addr = recipient_data.get("address") or ""
                            jetton_info = _as_dict(detail.get("jetton"))
                            decimals = parse_decimals(jetton_info, default=6)
                            amount = _to_float(detail.get("amount")) / (10 ** decimals)
                            currency = jetton_info.get("symbol") or "JETTON"
                            comment = detail.get("comment") or ""

                        if not sender_addr or not recipient_addr:
                            continue

                        # Convert to friendly address for display, and to raw for
                        # the direction test. Comparing the friendly form to the
                        # raw one never matched, which quietly emptied the
                        # incoming list the poisoning shield reads.
                        _, _, s_info = parse_and_validate_ton_address(sender_addr)
                        _, _, r_info = parse_and_validate_ton_address(recipient_addr)
                        s_disp = s_info["bounceable"] if s_info else sender_addr
                        r_disp = r_info["bounceable"] if r_info else recipient_addr
                        recipient_raw = (r_info or {}).get("raw") or recipient_addr
                        target_is_recipient = recipient_raw.lower() == raw_addr.lower()

                        counterparty = s_disp if target_is_recipient else r_disp
                        seen_counterparties.add(counterparty)

                        # Check for memo-spam / phishing in comment
                        is_spam = False
                        if comment and _SPAM_KEYWORDS.search(comment) and amount < 0.05:
                            is_spam = True
                            spam_transactions.append({
                                "from": s_disp,
                                "amount": amount,
                                "comment": comment,
                                "tx_hash": tx_hash,
                            })

                        tx_item = {
                            "hash": tx_hash,
                            "method": act_type,
                            "from": s_disp,
                            "to": r_disp,
                            "value": f"{amount:.4f} {currency}",
                            "currency": currency,
                            "timestamp": timestamp,
                            "comment": comment,
                            "is_spam": is_spam,
                            "explorer_url": f"https://tonviewer.com/transaction/{tx_hash}",
                        }

                        if not is_spam:
                            tx_list.append(tx_item)
                            graph_data.append({
                                "source": s_disp,
                                "target": r_disp,
                                "value": amount,
                                "currency": currency,
                                "hash": tx_hash,
                                "timestamp": timestamp * 1000,
                            })
                        if target_is_recipient:
                            all_incoming.append(tx_item)
        except Exception as e:
            logger.warning("TonAPI events query failed: %s", e)

        # Run Anti-Address Poisoning detection
        poisoning_attacks = detect_address_poisoning(
            friendly_addr, all_incoming, list(seen_counterparties)
        )

        return {
            "balance": balance_ton,
            "balance_usdt": balance_usdt,
            "balance_native_symbol": "TON",
            "balance_display": f"{balance_ton:.4f} TON",
            "tx_count": len(tx_list),
            "is_contract": False,
            "type": "TON",
            "explorer_link": "https://tonviewer.com",
            "graph_data": graph_data,
            "tx_list": tx_list,
            "ton_status": status,
            "is_scam": is_scam,
            "raw_address": raw_addr,
            "bounceable_address": friendly_addr,
            "non_bounceable_address": non_bounceable,
            "verified_jettons": verified_jettons,
            "lookalike_jettons": lookalike_jettons,
            "spam_transactions_filtered": len(spam_transactions),
            "spam_transactions": spam_transactions,
            "address_poisoning_attacks": poisoning_attacks,
            "anti_poisoning_shield_active": True,
        }
