"""USD reference rates for the amounts the explorers report.

Why this file exists: there is no price feed in this deployment. Blockchair and
Blockscout hand us native amounts ("0.0042 ETH", "150.0000 USDT"), the report
KPI is a dollar figure, and the risk engine's dust filter is documented as
"< $10". Both used to compare native units against dollars, which is only true
for stablecoins: 2 ETH (~$5k) counted as dust, while 0.0004 ETH (~$1) did not.

The rates below are operator-maintained reference values, **not** a live feed.
They are dated on purpose — whoever updates them bumps `PRICES_AS_OF` and the
report keeps saying which rates it used. Override at runtime without touching
code:

    AML_PRICE_OVERRIDES='{"ETH": 3100, "SOL": 180}'

Unknown assets are deliberately *not* priced: `to_usd` returns None, the report
shows a dash for that share of the flow. Treating one unit of an unknown token
as one dollar would fabricate the number this module was written to stop
fabricating.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional, Tuple

logger = logging.getLogger(__name__)

#: Reference rates, USD per 1 unit. Stablecoins are 1.0 by definition.
REFERENCE_PRICES: dict[str, float] = {
    "USDT": 1.0,
    "USDC": 1.0,
    "DAI": 1.0,
    "BUSD": 1.0,
    "TUSD": 1.0,
    "FDUSD": 1.0,
    "BTC": 60000.0,
    "ETH": 2500.0,
    "BNB": 500.0,
    "SOL": 150.0,
    "TON": 4.0,
    "TRX": 0.30,
    "LTC": 80.0,
    "XRP": 1.5,
    "ADA": 0.5,
    "DOGE": 0.15,
    "MATIC": 0.4,
    "POL": 0.4,
    "AVAX": 25.0,
    "LINK": 12.0,
}

#: Date the table above was set. Printed nowhere as a guarantee — it only tells
#: an auditor how stale the reference rates are.
PRICES_AS_OF = "2026-12-01"

#: Symbols that mean "this amount is already denominated in USD".
_STABLE = {"USDT", "USDC", "DAI", "BUSD", "TUSD", "FDUSD"}


def _load_overrides() -> dict[str, float]:
    raw = os.getenv("AML_PRICE_OVERRIDES", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        logger.warning("AML_PRICE_OVERRIDES is not valid JSON — ignoring it")
        return {}
    if not isinstance(parsed, dict):
        logger.warning("AML_PRICE_OVERRIDES must be a JSON object — ignoring it")
        return {}
    out: dict[str, float] = {}
    for key, value in parsed.items():
        try:
            rate = float(value)
        except (TypeError, ValueError):
            logger.warning("AML_PRICE_OVERRIDES[%s] is not a number — ignored", key)
            continue
        if rate <= 0:
            logger.warning("AML_PRICE_OVERRIDES[%s] must be positive — ignored", key)
            continue
        out[str(key).strip().upper()] = rate
    return out


def normalize_symbol(symbol: Optional[str]) -> Optional[str]:
    """Uppercase a ticker; None when there is no ticker to speak of."""
    if symbol is None:
        return None
    text = str(symbol).strip().upper()
    if not text or text in {"?", "-", "—"}:
        return None
    return text


def parse_value(value: Any) -> Tuple[Optional[float], Optional[str]]:
    """Split an explorer value into (amount, symbol).

    Accepts the shapes the explorers actually emit:

        "0.0042 ETH"        -> (0.0042, "ETH")
        "150.0000 USDT"     -> (150.0, "USDT")
        "1500 SCRAP (TRC-10)" -> (1500.0, "SCRAP")
        0.75                -> (0.75, None)   # bare number: unit unknown

    Returns (None, None) for anything unparseable.
    """
    if value is None or isinstance(value, bool):
        return None, None
    if isinstance(value, (int, float)):
        return float(value), None
    text = str(value).strip()
    if not text:
        return None, None
    parts = text.split()
    try:
        amount = float(parts[0].replace(",", ""))
    except (ValueError, IndexError):
        return None, None
    symbol = normalize_symbol(parts[1]) if len(parts) > 1 else None
    return amount, symbol


def price_usd(symbol: Optional[str]) -> Optional[float]:
    """USD rate for a ticker, or None when we refuse to guess.

    A missing ticker keeps the historical behaviour: a bare number was already
    a dollar amount in the payloads that used to feed this code, so it stays
    one. A *present but unknown* ticker is not a dollar.
    """
    tick = normalize_symbol(symbol)
    if tick is None:
        return 1.0
    overrides = _load_overrides()
    if tick in overrides:
        return overrides[tick]
    return REFERENCE_PRICES.get(tick)


def is_stable(symbol: Optional[str]) -> bool:
    return normalize_symbol(symbol) in _STABLE


def to_usd(value: Any) -> Optional[float]:
    """USD value of an explorer amount, or None when the asset is unpriced."""
    amount, symbol = parse_value(value)
    if amount is None:
        return None
    rate = price_usd(symbol)
    if rate is None:
        return None
    return amount * rate


def format_usd(amount: Optional[float]) -> Optional[str]:
    """'$1,234' for a number; None stays None so callers can print a dash."""
    if amount is None:
        return None
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return None
    if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
        return None
    return f"${value:,.0f}"
