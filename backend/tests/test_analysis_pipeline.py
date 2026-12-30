"""Wallet analysis pipeline and the verdict text the user actually reads.

`analyze_wallet` is the seam between three kinds of truth: chain data (may be
down), sanctions lists (must not be down), and the verdict a human acts on.
These tests hold the failure modes apart — a dead explorer must not look like a
clean wallet, and must not fail the product for an address that is sanctioned.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.analysis as analysis  # noqa: E402
from database import ListSnapshot, RiskLabel, SessionLocal  # noqa: E402
from time_utils import utcnow  # noqa: E402

ADDRESS = "0x52908400098527886E0F7030069857D2E4169EE7"
OTHER = "0x" + "b" * 40
SANCTIONED_CP = "0x" + "5" * 40


def coro(value):
    async def inner(*args, **kwargs):
        return value
    return inner


def patch_pipeline(monkeypatch, *, chain_data, live=None, sanctions=None, bulk=None,
                   score=(10, [], "SAFE", {}), cached_raw=None):
    """Replace every external dependency of `analyze_wallet` except the verdict."""
    calls = {"get_stats": 0, "refresh": 0, "cache_set": [], "cache_delete": []}

    async def get_stats(chain, address):
        calls["get_stats"] += 1
        return chain_data

    async def refresh(chain, address, data):
        calls["refresh"] += 1
        return {**data, "balance": 99.0}

    monkeypatch.setattr(analysis.ChainService, "get_stats", staticmethod(get_stats))
    monkeypatch.setattr(analysis.ChainService, "refresh_balances", staticmethod(refresh))
    monkeypatch.setattr(analysis, "fetch_live_signals", coro(live if live is not None else {}))
    monkeypatch.setattr(analysis, "check_sanctions",
                        lambda address: sanctions if sanctions is not None else {"is_sanctioned": False})
    monkeypatch.setattr(analysis, "bulk_check_sanctions",
                        lambda addresses: bulk if bulk is not None else {})
    monkeypatch.setattr(analysis, "calculate_risk_score", lambda s, cd, address=None: score)
    monkeypatch.setattr(analysis, "build_graph_data", lambda address, cd: {"nodes": [], "edges": []})
    monkeypatch.setattr(analysis, "cache_get", lambda key: cached_raw)
    monkeypatch.setattr(analysis, "cache_set", lambda key, value, ttl_seconds=0: calls["cache_set"].append(key))
    monkeypatch.setattr(analysis, "cache_delete", lambda key: calls["cache_delete"].append(key))
    return calls


CHAIN_OK = {
    "balance": 1.0,
    "tx_count": 1,
    "graph_data": [],
    "tx_list": [{"from": OTHER, "to": ADDRESS.lower(), "value": "1.5 ETH", "timestamp": 1730000000}],
}


@pytest.mark.asyncio
async def test_unsupported_chain_is_a_client_error():
    with pytest.raises(HTTPException) as exc:
        await analysis.analyze_wallet(ADDRESS, "DOGE")

    assert exc.value.status_code == 400
    assert "Supported:" in exc.value.detail


@pytest.mark.asyncio
async def test_invalid_address_is_a_client_error():
    with pytest.raises(HTTPException) as exc:
        await analysis.analyze_wallet("0xnot-an-address", "ETH")

    assert exc.value.status_code == 400
    assert "Invalid ETH address" in exc.value.detail


@pytest.mark.asyncio
async def test_explorer_outage_fails_the_check_without_charging(monkeypatch):
    patch_pipeline(monkeypatch, chain_data={"error": "Explorer unavailable (HTTP 503)"})

    with pytest.raises(HTTPException) as exc:
        await analysis.analyze_wallet(ADDRESS, "ETH")

    assert exc.value.status_code == 502
    assert "Funds were not charged" in exc.value.detail


@pytest.mark.asyncio
async def test_explorer_outage_still_reports_a_sanctioned_wallet(monkeypatch):
    """A hit on a sanctions list must not hide behind a dead explorer."""
    patch_pipeline(
        monkeypatch,
        chain_data={"error": "Explorer unavailable (HTTP 503)"},
        sanctions={"is_sanctioned": True, "source": "OFAC", "category": "Sanctions"},
        score=(95, [{"level": "CRITICAL", "desc": "Direct match"}], "CRITICAL", {}),
    )

    result = await analysis.analyze_wallet(ADDRESS, "ETH")

    assert result["risk_level"] == "CRITICAL"
    assert result["chain_data"]["explorer_error"] == "Explorer unavailable (HTTP 503)"
    assert result["chain_data"]["tx_list"] == []
    assert result["verdict"]["cex_profile"]["status"] == "CRITICAL"


@pytest.mark.asyncio
async def test_tether_blacklist_overrides_a_clean_sanctions_lookup(monkeypatch):
    patch_pipeline(monkeypatch, chain_data=dict(CHAIN_OK), live={"tether_blacklisted": True},
                   score=(90, [], "CRITICAL", {}))

    result = await analysis.analyze_wallet(ADDRESS, "ETH")

    assert result["sanctions"]["source"] == "Tether"
    assert result["sanctions"]["is_sanctioned"] is True
    assert "Tether" in result["sanctions"]["reason"]
    assert result["verdict"]["cex_profile"]["status"] == "CRITICAL"


@pytest.mark.asyncio
async def test_goplus_flags_become_risk_flags(monkeypatch):
    patch_pipeline(monkeypatch, chain_data=dict(CHAIN_OK), live={"goplus": {
        "honeypot_related_address": "1", "phishing_activities": "1",
        "money_laundering": "0", "mixer": None, "darkweb_transactions": "1",
    }})

    result = await analysis.analyze_wallet(ADDRESS, "ETH")

    assert result["chain_data"]["live_risk_flags"] == [
        "honeypot_related_address", "phishing_activities", "darkweb_transactions",
    ]


@pytest.mark.asyncio
async def test_counterparty_sanctions_are_aggregated_with_direction(monkeypatch):
    chain_data = dict(CHAIN_OK, tx_list=[
        {"from": SANCTIONED_CP, "to": ADDRESS.lower(), "value": "2.0 ETH", "timestamp": 1730000000},
        {"from": ADDRESS.lower(), "to": SANCTIONED_CP.upper(), "value": "1.0 ETH", "timestamp": 1730000100},
        {"from": OTHER, "to": ADDRESS.lower(), "value": "0.5 ETH", "timestamp": 1730000200},
    ])
    patch_pipeline(
        monkeypatch,
        chain_data=chain_data,
        bulk={SANCTIONED_CP.lower(): {
            "is_sanctioned": True, "category": "Mixer", "source": "OFAC",
        }},
        score=(70, [], "HIGH", {}),
    )

    result = await analysis.analyze_wallet(ADDRESS, "ETH")
    exposure = result["chain_data"]["counterparty_sanctions"]

    # direct_hits counts transactions with the sanctioned counterparty (in + out),
    # distinct_sanctioned counts the addresses behind them.
    assert exposure["direct_hits"] == 2
    assert exposure["distinct_sanctioned"] == 1
    assert exposure["categories"] == ["Mixer"]
    directions = [e["direction"] for e in exposure["exposure_events"]]
    assert directions == ["in", "out"]
    assert {e["source"] for e in exposure["exposure_events"]} == {"OFAC"}


@pytest.mark.asyncio
async def test_clean_wallet_has_no_exposure_block(monkeypatch):
    patch_pipeline(monkeypatch, chain_data=dict(CHAIN_OK))

    result = await analysis.analyze_wallet(ADDRESS, "ETH")

    assert "counterparty_sanctions" not in result["chain_data"]
    assert result["chain_data"]["target_sanctions"]["is_sanctioned"] is False


@pytest.mark.asyncio
async def test_list_versions_mark_live_sources(monkeypatch):
    patch_pipeline(monkeypatch, chain_data=dict(CHAIN_OK))

    result = await analysis.analyze_wallet(ADDRESS, "ETH")

    assert result["list_versions"]["GoPlus"] == "live"
    assert result["list_versions"]["Tether"] == "live"


@pytest.mark.asyncio
async def test_cache_hit_refreshes_balances_and_flags_the_result(monkeypatch):
    cached = json.dumps({"balance": 0.0, "tx_count": 3, "graph_data": [], "tx_list": []})
    calls = patch_pipeline(monkeypatch, chain_data=dict(CHAIN_OK), cached_raw=cached)

    result = await analysis.analyze_wallet(ADDRESS, "ETH")

    assert result["cached"] is True
    assert result["chain_data"]["balance"] == 99.0  # refreshed, not the stored 0.0
    assert result["chain_data"]["tx_count"] == 3    # the rest comes from cache
    assert calls["get_stats"] == 0
    assert calls["refresh"] == 1


@pytest.mark.asyncio
async def test_cached_error_payload_is_ignored(monkeypatch):
    cached = json.dumps({"error": "Explorer unavailable"})
    calls = patch_pipeline(monkeypatch, chain_data=dict(CHAIN_OK), cached_raw=cached)

    result = await analysis.analyze_wallet(ADDRESS, "ETH")

    assert result["cached"] is False
    assert calls["get_stats"] == 1
    assert calls["refresh"] == 0


@pytest.mark.asyncio
async def test_failed_lookup_is_never_cached(monkeypatch):
    calls = patch_pipeline(monkeypatch, chain_data={"error": "boom"},
                           sanctions={"is_sanctioned": True})

    await analysis.analyze_wallet(ADDRESS, "ETH")

    assert calls["cache_set"] == []
    assert calls["cache_delete"] == [f"chain_data:ETH:{ADDRESS.lower()}"]


@pytest.mark.asyncio
async def test_successful_lookup_is_cached(monkeypatch):
    calls = patch_pipeline(monkeypatch, chain_data=dict(CHAIN_OK))

    await analysis.analyze_wallet(ADDRESS, "ETH")

    assert calls["cache_set"] == [f"chain_data:ETH:{ADDRESS.lower()}"]


# ─────────────────────────────── verdict text ───────────────────────────────

def verdict(level="SAFE", factors=(), sanctions=None, live=None, meta=None):
    return analysis._human_verdict(
        level, list(factors), sanctions or {"is_sanctioned": False}, live or {}, meta or {},
    )


def test_clean_wallet_gets_a_reassuring_verdict_but_no_guarantee():
    out = verdict()

    assert out["cex_profile"]["status"] == "SAFE"
    assert out["cex_profile"]["badge"].startswith("🟢")
    assert out["why"] == ["Ончейн-угроз, санкционных меток и связей с криминальными адресами не обнаружено."]
    assert "остаётся за вами" in out["what_to_do"]
    assert len(out["cex_profile"]["criteria"]) == 6
    assert all(c["passed"] for c in out["cex_profile"]["criteria"])


def test_fake_asset_outranks_every_other_signal():
    out = verdict(level="CRITICAL", factors=[{"level": "CRITICAL", "desc": "Direct match"}],
                  sanctions={"is_sanctioned": True, "source": "OFAC"},
                  meta={"has_fake_assets": True})

    assert out["cex_profile"]["status"] == "CRITICAL"
    assert "ФЕЙКОВЫЙ АКТИВ" in out["cex_profile"]["badge"]
    assert out["why"][0].startswith("Обнаружен поддельный токен")
    # The old wording is a hard instruction, not a warning.
    assert "Не принимайте" in out["what_to_do"]


def test_sanctioned_wallet_is_told_not_to_send_funds_to_a_cex():
    out = verdict(level="CRITICAL", factors=[{"level": "CRITICAL", "desc": "Direct match"}],
                  sanctions={"is_sanctioned": True, "source": "OFAC"})

    assert out["cex_profile"]["status"] == "CRITICAL"
    assert out["why"][0] == "Прямое совпадение с санкционными базами (OFAC)"
    assert out["cex_profile"]["criteria"][0]["passed"] is False


def test_high_exposure_turns_a_safe_level_into_a_warning():
    """The score can say SAFE while 20% of inflows came from risky wallets."""
    out = verdict(level="SAFE", meta={"exposure_pct_in_90d": 20.0})

    assert out["cex_profile"]["status"] == "WARNING"
    assert "20.0% грязного объёма" in [c["note"] for c in out["cex_profile"]["criteria"]]


def test_exposure_below_ten_percent_passes_the_criterion():
    out = verdict(level="CAUTION", meta={"exposure_pct_in_90d": 9.9, "attribution_coverage_pct": 55.0})

    criteria = {c["name"]: c for c in out["cex_profile"]["criteria"]}
    assert criteria["Связи с миксерами и хаками (90 дней)"]["passed"] is True
    assert criteria["Прозрачность источников (% атрибуции)"]["passed"] is True
    assert out["cex_profile"]["status"] == "CAUTION"


def test_unknown_attribution_is_reported_as_unknown_not_clean():
    out = verdict(meta={"attribution_coverage_pct": 0.0})
    criteria = {c["name"]: c for c in out["cex_profile"]["criteria"]}

    note = criteria["Прозрачность источников (% атрибуции)"]["note"]
    assert note == "0% (Неизвестно ≠ чисто)"
    assert criteria["Прозрачность источников (% атрибуции)"]["passed"] is False
    assert out["attribution_profile"]["coverage_pct"] == 0.0
    assert "Низкое покрытие" in out["attribution_profile"]["honesty_note"]


@pytest.mark.parametrize("pct,expected", [
    (80.0, "Высокая прозрачность"),
    (79.9, "Умеренная прозрачность"),
    (40.0, "Умеренная прозрачность"),
    (39.9, "Низкое покрытие"),
])
def test_attribution_honesty_note_thresholds(pct, expected):
    out = verdict(meta={"attribution_coverage_pct": pct})
    assert out["attribution_profile"]["honesty_note"].startswith(expected)


def test_verdict_keeps_only_the_three_strongest_reasons():
    factors = [
        {"level": "HIGH", "desc": "ScamSniffer: phishing"},
        {"level": "HIGH", "desc": "Ransomware payouts"},
        {"level": "WARNING", "desc": "Inbound exposure from mixers"},
        {"level": "INFO", "desc": "Noise that must not appear"},
        {"level": "HIGH", "desc": "GoPlus: mixer activity"},
    ]

    out = verdict(level="HIGH", factors=factors, meta={"exposure_pct_in_90d": 30.0})

    assert len(out["why"]) == 3
    assert not any("Noise" in w for w in out["why"])


def test_address_poisoning_is_called_out_first():
    out = verdict(meta={"poisoning_attacks_count": 3})

    assert "3 попыток Address Poisoning" in out["why"][0]


def test_dust_counts_are_reported_as_protection():
    out = verdict(meta={"dust_filtered": 4, "spam_transactions_filtered": 6})
    criteria = {c["name"]: c for c in out["cex_profile"]["criteria"]}

    assert criteria["Защита от спам-пыли (Anti-Dusting Shield)"]["note"] == "Защищено: 10 спам-транзакций отсеяны"
    assert criteria["Защита от спам-пыли (Anti-Dusting Shield)"]["passed"] is True


def test_tether_freeze_is_explained_in_russian(monkeypatch):
    out = verdict(level="CRITICAL", factors=[{"level": "CRITICAL", "desc": "Tether blacklist hit"}],
                  live={"tether_blacklisted": True})

    assert out["why"][0] == "Адрес заморожен в официальном ончейн-блэклисте Tether USDT"
    assert out["cex_profile"]["criteria"][1]["passed"] is False


# ─────────────────────────── labels, versions, serialisation ───────────────────────────

def test_labels_are_looked_up_lowercased():
    db = SessionLocal()
    try:
        db.add(RiskLabel(address=SANCTIONED_CP, source="OFAC", category="Mixer",
                         label="Sanctioned mixer", confidence="high"))
        db.commit()

        found = analysis._lookup_labels([SANCTIONED_CP.upper()], db)
        missing = analysis._lookup_labels(["0x" + "e" * 40], db)
        empty = analysis._lookup_labels([], db)
    finally:
        db.delete(db.query(RiskLabel).filter(RiskLabel.address == SANCTIONED_CP).first())
        db.commit()
        db.close()

    assert found[SANCTIONED_CP]["category"] == "Mixer"
    assert missing == {}
    assert empty == {}


def test_list_versions_report_the_newest_sync_per_source():
    db = SessionLocal()
    try:
        old = utcnow() - timedelta(days=10)
        db.add_all([
            ListSnapshot(source="ofac_sdn", version="2026-01-01", synced_at=old),
            ListSnapshot(source="ofac_sdn", version="2026-12-01", synced_at=utcnow()),
            ListSnapshot(source="scamsniffer", version="v9", synced_at=old),
        ])
        db.commit()

        versions = analysis.get_list_versions(db)
    finally:
        db.query(ListSnapshot).filter(ListSnapshot.source.in_(["ofac_sdn", "scamsniffer"])).delete(
            synchronize_session=False)
        db.commit()
        db.close()

    assert versions["ofac_sdn"] == utcnow().strftime("%Y-%m-%d")
    assert versions["scamsniffer"] == old.strftime("%Y-%m-%d")


def test_serialize_payload_turns_datetimes_into_iso_strings():
    payload = {"when": datetime(2026, 12, 1, 10, 30), "amount": 12.5}

    text = analysis.serialize_payload(payload)

    assert json.loads(text) == {"when": "2026-12-01T10:30:00", "amount": 12.5}


# ─────────────── an unread sanctions list is not a passed check ───────────────

def test_a_sanctions_lookup_that_failed_is_not_reported_as_clean():
    """The checklist row used to say "Чисто" whenever the query itself failed —
    the same answer an exchange reads to accept the deposit."""
    out = verdict(sanctions={"is_sanctioned": False, "checked": False})

    row = next(c for c in out["cex_profile"]["criteria"] if "Санкционные" in c["name"])
    assert row["passed"] is False
    assert "Не проверено" in row["note"]


def test_a_sanctions_lookup_that_ran_and_found_nothing_is_a_pass():
    out = verdict(sanctions={"is_sanctioned": False, "checked": True})

    row = next(c for c in out["cex_profile"]["criteria"] if "Санкционные" in c["name"])
    assert row["passed"] is True
    assert row["note"] == "Чисто"


def test_a_sanctions_hit_is_a_failure_whatever_the_checked_flag_says():
    out = verdict(sanctions={"is_sanctioned": True, "checked": True, "source": "OFAC"})

    row = next(c for c in out["cex_profile"]["criteria"] if "Санкционные" in c["name"])
    assert row["passed"] is False
    assert row["note"] == "Обнаружено совпадение"


# ───────────────────── flow KPIs and exposure units ─────────────────────

@pytest.mark.asyncio
async def test_the_pipeline_produces_the_volumes_the_report_prints(monkeypatch):
    """The PDF's two KPIs read `chain_data["inflow_usd"]`; nothing ever wrote
    it, so the page showed "—" under both labels."""
    chain = {
        **CHAIN_OK,
        "tx_list": [
            {"from": OTHER, "to": ADDRESS.lower(), "value": "1500 USDT", "timestamp": int(time.time()) - 3600},
            {"from": ADDRESS.lower(), "to": OTHER, "value": "0.5 ETH", "timestamp": int(time.time()) - 3600},
        ],
    }
    patch_pipeline(monkeypatch, chain_data=dict(chain))

    result = await analysis.analyze_wallet(ADDRESS, "ETH")

    assert result["chain_data"]["inflow_usd"].startswith("$")
    assert result["chain_data"]["flow_usd"]["inflow_usd"] == pytest.approx(1500.0)


@pytest.mark.asyncio
async def test_an_unpriced_token_is_counted_not_converted(monkeypatch):
    chain = {
        **CHAIN_OK,
        "tx_list": [
            {"from": OTHER, "to": ADDRESS.lower(), "value": "100 USDT", "timestamp": int(time.time()) - 3600},
            {"from": OTHER, "to": ADDRESS.lower(), "value": "900 SCRAP", "timestamp": int(time.time()) - 3600},
        ],
    }
    patch_pipeline(monkeypatch, chain_data=dict(chain))

    result = await analysis.analyze_wallet(ADDRESS, "ETH")
    chain_data = result["chain_data"]

    assert chain_data["flow_unpriced"] == 1
    assert chain_data["flow_usd"]["inflow_usd"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_a_sanctions_event_carries_both_native_and_usd_amounts(monkeypatch):
    chain = {
        **CHAIN_OK,
        "tx_list": [
            {"from": SANCTIONED_CP, "to": ADDRESS.lower(), "value": "5 ETH", "timestamp": int(time.time()) - 3600},
        ],
    }
    patch_pipeline(
        monkeypatch,
        chain_data=dict(chain),
        bulk={SANCTIONED_CP: {"is_sanctioned": True, "category": "Sanctions", "source": "OFAC"}},
    )

    result = await analysis.analyze_wallet(ADDRESS, "ETH")
    chain_data = result["chain_data"]
    event = chain_data["counterparty_sanctions"]["exposure_events"][0]

    assert event["value"] == pytest.approx(5.0)          # native ETH
    assert event["usd"] == pytest.approx(5 * 2500.0)     # dollars


@pytest.mark.asyncio
async def test_an_unparseable_sanctioned_amount_does_not_crash_the_pipeline(monkeypatch):
    chain = {
        **CHAIN_OK,
        "tx_list": [
            {"from": SANCTIONED_CP, "to": ADDRESS.lower(), "value": "garbage", "timestamp": int(time.time()) - 3600},
        ],
    }
    patch_pipeline(
        monkeypatch,
        chain_data=dict(chain),
        bulk={SANCTIONED_CP: {"is_sanctioned": True, "category": "Sanctions", "source": "OFAC"}},
    )

    result = await analysis.analyze_wallet(ADDRESS, "ETH")
    chain_data = result["chain_data"]
    event = chain_data["counterparty_sanctions"]["exposure_events"][0]

    assert event["value"] == 0
    assert event["usd"] is None
