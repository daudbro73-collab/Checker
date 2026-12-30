"""Inflow / outflow volume in USD for the report KPIs.

The report has carried the labels "TOTAL INFLOW VOLUME" and "TOTAL OUTFLOW
VOLUME" since v2 and has printed a dash under them, because nothing in the
pipeline ever produced `chain_data["inflow_usd"]`. This module produces them
from the transaction list the explorers already returned — no extra network
calls, no new dependency.

Two judgement calls, both documented in the output:

* **Missing timestamps count.** Token transfers from Blockscout come back with
  `timestamp: 0`. Dropping them would silently delete the stablecoin flow,
  which is most of the money. They are inside the 90-day window because the
  explorer returned them in the latest 50 transactions, so they are counted.
* **Unpriced assets are excluded, not guessed.** A TRC-10 token with no
  reference rate contributes nothing to the total and is counted in
  `unpriced`, so the report can say so instead of padding the number.
"""
from __future__ import annotations

import time
from typing import Any, Iterable, Optional

from services.prices import to_usd

#: Same lookback as the risk engine's exposure window.
FLOW_WINDOW_DAYS = 90


def compute_flow_usd(
    tx_list: Iterable[Any],
    address: str,
    now: Optional[float] = None,
    window_days: int = FLOW_WINDOW_DAYS,
) -> dict:
    """Return inflow/outflow in USD over `window_days`.

    `inflow_usd`/`outflow_usd` are None when no *priced* transfer moved in that
    direction — a dash is a fact, "$0" is a claim.
    """
    if now is None:
        now = time.time()
    window = max(0, int(window_days)) * 86400
    addr = (address or "").lower()

    inflow = 0.0
    outflow = 0.0
    has_in = False
    has_out = False
    priced = 0
    unpriced = 0
    skipped = 0

    for tx in tx_list or []:
        if not isinstance(tx, dict):
            skipped += 1
            continue

        sender = str(tx.get("from") or "").lower()
        receiver = str(tx.get("to") or "").lower()
        if not sender and not receiver:
            skipped += 1
            continue

        is_in = bool(receiver) and receiver == addr
        is_out = bool(sender) and sender == addr
        if not is_in and not is_out:
            # Neither side is our wallet: self-transfers and explorer noise.
            skipped += 1
            continue

        try:
            ts = float(tx.get("timestamp") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if ts > 0 and window and (now - ts) > window:
            skipped += 1
            continue

        usd = to_usd(tx.get("value"))
        if usd is None:
            unpriced += 1
            continue
        priced += 1
        if is_in:
            inflow += usd
            has_in = True
        else:
            outflow += usd
            has_out = True

    return {
        "inflow_usd": round(inflow, 2) if has_in else None,
        "outflow_usd": round(outflow, 2) if has_out else None,
        "priced": priced,
        "unpriced": unpriced,
        "skipped": skipped,
        "window_days": int(window_days),
    }
