"""
Daily treasury job: screen all deposit addresses BEFORE sweep to treasury.

Sweep itself is manual/off-chain for now (no private keys in app).
Worker marks clean addresses as sweep_ready and logs audit trail.
"""
from __future__ import annotations

import json
from time_utils import utcnow

from sqlalchemy.orm import Session

from config import get_settings
from database import DepositAddress, DepositSweepLog, SessionLocal
from services.chain import ChainService
from services.deposit_pool import QUARANTINE, sync_all_pools, quarantine_address
from services.deposit_screening import PASS, REJECT, REVIEW, screen_address

settings = get_settings()


async def screen_deposit_address(db: Session, deposit: DepositAddress) -> DepositSweepLog:
    """Screen one deposit wallet: all inbound senders + balance snapshot.

    Three outcomes must never collapse into "clean":

    * a sender the screening service wants a human to look at (REVIEW);
    * an explorer that did not answer, which reads as "no inbound transfers";
    * a balance that could not be read, which reads as zero.

    Each of those used to fall through to ``sweep_ready`` — the exact flag that
    tells an operator this address may be swept into treasury.
    """
    balance = await ChainService.get_usdt_balance_optional(deposit.chain, deposit.address)
    deposit.last_screened_at = utcnow()
    if balance is not None:
        deposit.balance_usdt = round(balance, 4)

    inbound = await ChainService.get_usdt_inbound_transfers_optional(
        deposit.chain, deposit.address, limit=30
    )
    senders = []
    reasons: list[str] = []
    worst = PASS
    if inbound is None:
        worst = "unknown"
    else:
        seen = set()
        for tx in inbound:
            sender = (tx.get("sender") or "").strip()
            if not sender or sender in seen:
                continue
            seen.add(sender)
            screen = await screen_address(sender, deposit.chain)
            status = screen.get("status")
            senders.append({"sender": sender, "screening": status, "reasons": screen.get("reasons", [])})
            reasons.extend(screen.get("reasons") or [])
            if status == REJECT:
                worst = REJECT
            elif status == REVIEW and worst != REJECT:
                worst = REVIEW

    treasury = settings.TREASURY_ADDRESS_TRON if deposit.chain == "TRON" else settings.TREASURY_ADDRESS_ETH
    reason_text = ",".join(sorted(set(reasons)))[:300]

    if worst == REJECT:
        q = quarantine_address(
            db,
            deposit,
            reason=f"daily_screen:{','.join(sorted(set(reasons)))[:500]}",
        )
        log = DepositSweepLog(
            deposit_address_id=deposit.id,
            chain=deposit.chain,
            balance_usdt=balance,
            senders_json=json.dumps(senders),
            screening_result="quarantine",
            action="quarantined",
            detail=json.dumps({**q, "reasons": sorted(set(reasons))[:20]}),
        )
        db.add(log)
        db.add(deposit)
        db.commit()
        return log

    screening_result = "pass"
    if worst == "unknown":
        screening_result = "unknown"
        action = "screening_unavailable"
        detail = "Inbound transfers could not be read — NOT marked sweep_ready, retried next run"
    elif worst == REVIEW:
        screening_result = "review"
        action = "review"
        detail = (
            f"Manual review required ({reason_text}). Balance {balance} USDT — "
            "do not sweep until a human clears it"
        )
    elif balance is None:
        action = "balance_unknown"
        detail = "Senders are clean, but the USDT balance could not be read — NOT marked sweep_ready"
    elif balance <= 0:
        action = "no_balance"
        detail = "No USDT balance — nothing to sweep"
    elif not treasury:
        action = "manual_sweep"
        detail = f"Clean. Balance {balance} USDT — set TREASURY_ADDRESS_{deposit.chain} and sweep manually"
    else:
        action = "sweep_ready"
        detail = f"Clean. Ready to sweep {balance} USDT → {treasury} (manual or external signer)"
        deposit.last_sweep_at = utcnow()

    log = DepositSweepLog(
        deposit_address_id=deposit.id,
        chain=deposit.chain,
        balance_usdt=balance,
        senders_json=json.dumps(senders),
        screening_result=screening_result,
        action=action,
        detail=detail,
    )
    db.add(log)
    db.add(deposit)
    db.commit()
    return log


async def run_daily_treasury_screen() -> dict:
    """
    Run before daily sweep:
    1) Sync pool from env (keep 10 active)
    2) Screen every active + quarantine-with-balance deposit
    """
    db = SessionLocal()
    try:
        sync_reports = sync_all_pools(db)
        targets = db.query(DepositAddress).filter(
            DepositAddress.status.in_(["active", "quarantine"]),
        ).all()

        results = []
        quarantined = 0
        sweep_ready = 0
        blocked = 0

        for dep in targets:
            if dep.status == QUARANTINE and (dep.balance_usdt or 0) <= 0:
                # An unreadable balance is not an empty one: re-screen rather
                # than skip, otherwise a quarantined wallet holding funds waits
                # for an explorer that may never answer the same way twice.
                bal = await ChainService.get_usdt_balance_optional(dep.chain, dep.address)
                if bal is not None and bal <= 0:
                    continue
            log = await screen_deposit_address(db, dep)
            results.append({
                "address": dep.address,
                "chain": dep.chain,
                "action": log.action,
                "balance_usdt": log.balance_usdt,
            })
            if log.action == "quarantined":
                quarantined += 1
            elif log.action == "sweep_ready":
                sweep_ready += 1
            elif log.action in ("review", "screening_unavailable", "balance_unknown"):
                blocked += 1

        return {
            "ok": True,
            "sync": sync_reports,
            "screened": len(results),
            "quarantined": quarantined,
            "sweep_ready": sweep_ready,
            "blocked": blocked,
            "results": results,
        }
    finally:
        db.close()
