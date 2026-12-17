"""Nightly/periodic sync for sanctions + public risk labels."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta

from time_utils import utcnow
from typing import Iterable

from sqlalchemy.orm import Session

from database import SessionLocal, SanctionedAddress, RiskLabel, ListSnapshot, CheckHistory
from services.http_client import get_http_client

logger = logging.getLogger(__name__)

OFAC_GITHUB = "https://raw.githubusercontent.com/0xB10C/ofac-sanctioned-digital-currency-addresses/lists"
OFAC_ASSETS = ["ETH", "TRX", "XBT", "USDT", "USDC"]

SCAMSNIFFER_URL = "https://raw.githubusercontent.com/scamsniffer/scam-database/main/blacklist/address.json"
DEFILLAMA_HACKS = "https://api.llama.fi/hacks"
RANSOMWHERE_URL = "https://api.ransomwhe.re/export"


def _upsert_snapshot(db: Session, source: str, count: int, notes: str = ""):
    version = utcnow().strftime("%Y-%m-%d")
    db.add(ListSnapshot(
        source=source,
        version=version,
        record_count=count,
        synced_at=utcnow(),
        notes=notes,
    ))
    db.commit()


async def sync_ofac(db: Session) -> int | None:
    """Refresh the OFAC list. Returns rows added, or None if nothing was read.

    None matters: the caller writes a "synced just now" snapshot, and doing that
    after a failed fetch made /health and every report claim a fresh list while
    the data was weeks old.

    Delistings are applied too — but only when *every* asset answered and the
    feed is not empty, so a partial outage can never wipe the list.
    """
    added = 0
    removed = 0
    fetched = 0
    feed: set[str] = set()
    existing = {r[0] for r in db.query(SanctionedAddress.address).filter(SanctionedAddress.source == "OFAC").all()}
    client = get_http_client()
    accepted = []
    for asset in OFAC_ASSETS:
        url = f"{OFAC_GITHUB}/sanctioned_addresses_{asset}.json"
        try:
            resp = await client.get(url, timeout=30.0)
            if resp.status_code != 200:
                logger.warning("OFAC sync %s: HTTP %s", asset, resp.status_code)
                continue
            try:
                payload = resp.json()
            except Exception as e:
                # A 200 that is not JSON (a rate-limit page, an HTML error) is
                # not a successful read — counting it as one would let a whole
                # pass report "synced" without a single address in hand.
                logger.error("OFAC sync %s: unreadable payload: %s", asset, e)
                continue
            fetched += 1
            for addr in payload:
                normalized = (addr or "").strip().lower()
                if not normalized:
                    continue
                feed.add(normalized)
                if normalized not in existing:
                    accepted.append(SanctionedAddress(
                        address=normalized,
                        currency=asset,
                        source="OFAC",
                        category="Sanctions",
                        entity_name="Specially Designated National (SDN)",
                        source_url=url,
                        listed_at=utcnow(),
                        updated_at=utcnow(),
                    ))
                    existing.add(normalized)
                    added += 1
        except Exception as e:
            logger.error("OFAC sync error %s: %s", asset, e)

    if fetched == 0:
        logger.error("OFAC sync: no asset list could be read — keeping the previous data")
        return None

    if accepted:
        db.add_all(accepted)
        db.commit()

    # A delisted address must stop blocking people. Only a complete refresh may
    # prune, and a suspiciously empty feed is treated as a broken feed.
    if fetched == len(OFAC_ASSETS) and len(feed) >= 100:
        stale = db.query(SanctionedAddress).filter(
            SanctionedAddress.source == "OFAC",
            ~SanctionedAddress.address.in_(feed),
        ).delete(synchronize_session=False)
        db.commit()
        removed = int(stale or 0)
    elif fetched == len(OFAC_ASSETS) and feed and len(feed) < 100:
        logger.warning("OFAC sync: feed returned only %d addresses — skipping delisting", len(feed))

    total = db.query(SanctionedAddress).filter(SanctionedAddress.source == "OFAC").count()
    _upsert_snapshot(db, "OFAC", total, notes=f"added={added} removed={removed}")
    return added


async def sync_scamsniffer(db: Session) -> int | None:
    added = 0
    try:
        existing = {r[0] for r in db.query(RiskLabel.address).filter(RiskLabel.source == "ScamSniffer").all()}
        client = get_http_client()
        resp = await client.get(SCAMSNIFFER_URL, timeout=30.0)
        if resp.status_code != 200:
            logger.warning("ScamSniffer sync: HTTP %s — no snapshot written", resp.status_code)
            return None
        data = resp.json()
        addresses: Iterable[str] = data if isinstance(data, list) else (data.get("addresses") or data.get("data") or [])
        new_records = []
        for addr in addresses:
            normalized = (addr or "").strip().lower()
            if not normalized or normalized in existing:
                continue
            new_records.append(RiskLabel(
                address=normalized,
                source="ScamSniffer",
                category="Scam",
                label="ScamSniffer blocklist (phishing/drainer)",
                confidence="high",
                source_url=SCAMSNIFFER_URL,
            ))
            existing.add(normalized)
            added += 1
        if new_records:
            db.add_all(new_records)
            db.commit()
    except Exception as e:
        logger.error("ScamSniffer sync error: %s", e)
        return None
    total = db.query(RiskLabel).filter(RiskLabel.source == "ScamSniffer").count()
    _upsert_snapshot(db, "ScamSniffer", total, notes=f"added={added}")
    return added


async def sync_defillama_hacks(db: Session) -> int | None:
    added = 0
    try:
        existing = {r[0] for r in db.query(RiskLabel.address).filter(RiskLabel.source == "DefiLlama").all()}
        client = get_http_client()
        resp = await client.get(DEFILLAMA_HACKS, timeout=30.0)
        if resp.status_code != 200:
            logger.warning("DefiLlama sync: HTTP %s — no snapshot written", resp.status_code)
            return None
        new_records = []
        for item in resp.json() or []:
            if not isinstance(item, dict):
                continue
            addrs = []
            for k, v in item.items():
                if "address" in k.lower() and isinstance(v, str) and v.startswith("0x"):
                    addrs.append(v)
                if k == "addresses" and isinstance(v, list):
                    addrs.extend(v)

            returned = item.get("returnedFunds")
            if isinstance(returned, dict):
                for key in returned:
                    if isinstance(key, str) and key.startswith("0x"):
                        addrs.append(key)
            elif isinstance(returned, list):
                addrs.extend([x for x in returned if isinstance(x, str) and x.startswith("0x")])

            label_name = item.get("name") or item.get("title") or "Hack"
            for addr in addrs:
                normalized = addr.strip().lower()
                if not normalized or normalized in existing:
                    continue
                new_records.append(RiskLabel(
                    address=normalized,
                    source="DefiLlama",
                    category="Hack",
                    label=f"Exploit: {label_name}",
                    confidence="high",
                    source_url=DEFILLAMA_HACKS,
                ))
                existing.add(normalized)
                added += 1
        if new_records:
            db.add_all(new_records)
            db.commit()
    except Exception as e:
        logger.error("DefiLlama sync error: %s", e)
        return None
    total = db.query(RiskLabel).filter(RiskLabel.source == "DefiLlama").count()
    _upsert_snapshot(db, "DefiLlama", total, notes=f"added={added}")
    return added


async def sync_ransomwhere(db: Session) -> int | None:
    added = 0
    try:
        existing = {r[0] for r in db.query(RiskLabel.address).filter(RiskLabel.source == "Ransomwhere").all()}
        import urllib.request
        def _fetch_ransomwhere():
            req = urllib.request.Request(
                RANSOMWHERE_URL,
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"}
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read())

        data = await asyncio.to_thread(_fetch_ransomwhere)
        items = data.get("result", [])
        new_records = []
        for item in items:
            raw_addr = item.get("address")
            if not raw_addr or not isinstance(raw_addr, str):
                continue
            normalized = raw_addr.strip().lower()
            if not normalized or normalized in existing:
                continue  # a blank "address" used to be stored as a risk label
            family = item.get("family") or "Ransomware"
            new_records.append(RiskLabel(
                address=normalized,
                source="Ransomwhere",
                category="Ransomware",
                label=f"Ransomware payout address ({family})",
                confidence="high",
                source_url="https://ransomwhe.re",
            ))
            existing.add(normalized)
            added += 1
        if new_records:
            # Вставляем пакетами по 1000 строк
            batch_size = 1000
            for i in range(0, len(new_records), batch_size):
                db.add_all(new_records[i:i + batch_size])
                db.commit()
    except Exception as e:
        logger.error("Ransomwhere sync error: %s", e)
        return None
    total = db.query(RiskLabel).filter(RiskLabel.source == "Ransomwhere").count()
    _upsert_snapshot(db, "Ransomwhere", total, notes=f"added={added}")
    return added


async def sync_slowmist_placeholder(db: Session) -> int:
    """
    SlowMist hacked DB — public HTML/JSON endpoints change often.
    Record a snapshot marker so reports show source awareness; full parse can be extended.
    """
    _upsert_snapshot(db, "SlowMist", 0, notes="manual/curated — extend parser as feed stabilizes")
    return 0


def purge_old_free_checks(db: Session, hours: int = 24) -> int:
    """
    GDPR-совместимое удаление бесплатных чеков старше N часов.
    Физически удаляет строки (не обфусцирует) — соответствует праву на забвение (Art. 17 GDPR).
    """
    cutoff = utcnow() - timedelta(hours=hours)
    rows = db.query(CheckHistory).filter(
        CheckHistory.is_free == True,
        CheckHistory.created_at < cutoff,
    ).all()
    n = len(rows)
    for row in rows:
        db.delete(row)
    db.commit()
    return n


async def run_sync_once():
    """One full pass. Returns a per-source summary of what really refreshed.

    Schema is owned by Alembic and applied by the API container
    (`alembic upgrade head && uvicorn ...`); the worker depends on that
    container being healthy. Calling init_db() here used to race the
    migration on a first deploy and create the tables Alembic was about to
    create, which failed the API with "table already exists".
    """
    db = SessionLocal()
    summary = {}
    try:
        print("Starting data sync across all threat intelligence sources...")
        for name, syncer in (
            ("OFAC", sync_ofac),
            ("ScamSniffer", sync_scamsniffer),
            ("DefiLlama", sync_defillama_hacks),
            ("Ransomwhere", sync_ransomwhere),
        ):
            added = await syncer(db)
            summary[name] = "failed" if added is None else added
        await sync_slowmist_placeholder(db)
        summary["purged_free"] = purge_old_free_checks(db)
        failed = [name for name, value in summary.items() if value == "failed"]
        if failed:
            logger.error(
                "Sync incomplete — %s did not refresh; previous data is kept and "
                "no snapshot was written for them", ", ".join(failed),
            )
        logger.info("Sync done: %s", summary)
        print(f"✅ Sync completed: {summary}")
        return summary
    finally:
        db.close()


async def worker_loop(interval_seconds: int = 86400):
    while True:
        try:
            await run_sync_once()
        except Exception as e:
            logger.error("Worker sync failed: %s", e, exc_info=True)
        await asyncio.sleep(interval_seconds)


if __name__ == "__main__":
    asyncio.run(run_sync_once())
