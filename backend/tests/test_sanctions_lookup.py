"""Sanctions lookups: a failed query is not a clean address.

`check_sanctions` gates deposits, `bulk_check_sanctions` feeds the graph and the
counterparty section of a report. Both used to answer "not sanctioned" when the
database was unreachable, which is the answer an exchange acts on.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import RiskLabel, SanctionedAddress, SessionLocal  # noqa: E402
from services import sanctions as sn  # noqa: E402

MANUAL = next(iter(sn.MANUAL_BLACKLIST))


@pytest.fixture(autouse=True)
def _clean_list():
    def wipe():
        db = SessionLocal()
        try:
            db.query(SanctionedAddress).delete()
            db.query(RiskLabel).delete()
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    wipe()
    yield
    wipe()


def _store(address, source="OFAC", category="Sanctions", entity="Test Entity"):
    db = SessionLocal()
    try:
        db.add(SanctionedAddress(address=address.lower(), currency="ETH", source=source,
                                 category=category, entity_name=entity,
                                 source_url="https://example.gov/list"))
        db.commit()
    finally:
        db.close()


# ───────────────────────────── single lookup ─────────────────────────────

def test_a_manual_entry_is_sanctioned_with_its_provenance():
    result = sn.check_sanctions(MANUAL.upper())  # case must not matter

    assert result["is_sanctioned"] is True
    assert result["checked"] is True
    assert result["source"] == "OFAC"
    assert result["source_url"].startswith("https://home.treasury.gov")
    assert result["listed_at"]  # a manual entry without a date is not allowed
    assert result["confidence"] == "high"


def test_a_stored_address_is_sanctioned():
    _store("0x" + "a" * 40)

    result = sn.check_sanctions("0X" + "A" * 40)

    assert result["is_sanctioned"] is True
    assert result["checked"] is True
    assert result["reason"] == "Test Entity"
    assert result["confidence"] == "high"


def test_a_clean_address_says_checked_and_not_sanctioned():
    result = sn.check_sanctions("0x" + "b" * 40)

    assert result == {"is_sanctioned": False, "source": None, "category": None,
                      "reason": None, "checked": True}


def test_an_empty_address_is_not_a_match():
    assert sn.check_sanctions("")["is_sanctioned"] is False
    assert sn.check_sanctions(None)["is_sanctioned"] is False


def test_a_broken_database_says_not_checked(monkeypatch, caplog):
    """The gate reads `checked`; without it a dead database looked clean."""
    db = SessionLocal()

    def explode(*a, **kw):
        raise RuntimeError("database is down")

    monkeypatch.setattr(db, "query", explode)
    monkeypatch.setattr(sn, "SessionLocal", lambda: db)
    try:
        with caplog.at_level("ERROR"):
            result = sn.check_sanctions("0x" + "c" * 40)
    finally:
        db.close()

    assert result["is_sanctioned"] is False
    assert result["checked"] is False
    assert "sanctions lookup failed" in caplog.text


# ───────────────────────────── bulk lookup ─────────────────────────────

def test_bulk_mixes_manual_entries_stored_rows_and_clean_addresses():
    stored = "0x" + "d" * 40
    clean = "0x" + "e" * 40
    _store(stored)

    result = sn.bulk_check_sanctions([MANUAL, stored.upper(), clean, "", None])

    assert result[MANUAL]["is_sanctioned"] is True
    assert result[stored]["is_sanctioned"] is True
    assert result[stored]["reason"] == "Test Entity"
    assert result[clean] == {"is_sanctioned": False, "source": None, "category": None,
                             "reason": None, "checked": True}
    assert "" not in result and None not in result


def test_bulk_marks_every_entry_checked_on_success():
    _store("0x" + "f" * 40)

    result = sn.bulk_check_sanctions(["0x" + "f" * 40, "0x" + "1" * 40])

    assert all(entry["checked"] is True for entry in result.values())


def test_bulk_of_manual_entries_never_touches_the_database(monkeypatch):
    def explode():
        raise AssertionError("manual entries must not need a session")

    monkeypatch.setattr(sn, "SessionLocal", explode)

    result = sn.bulk_check_sanctions([MANUAL])

    assert result[MANUAL]["is_sanctioned"] is True


def test_bulk_reports_not_checked_when_the_database_fails(monkeypatch, caplog):
    """A whole graph of "clean" addresses from a failed query is a lie."""
    db = SessionLocal()

    def explode(*a, **kw):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(db, "query", explode)
    monkeypatch.setattr(sn, "SessionLocal", lambda: db)
    try:
        with caplog.at_level("ERROR"):
            result = sn.bulk_check_sanctions(["0x" + "2" * 40, MANUAL])
    finally:
        db.close()

    assert result["0x" + "2" * 40]["checked"] is False
    assert result["0x" + "2" * 40]["is_sanctioned"] is False
    assert result[MANUAL]["checked"] is True  # manual entries are still known
    assert "bulk sanctions lookup failed" in caplog.text


def test_bulk_of_nothing_is_empty():
    assert sn.bulk_check_sanctions([]) == {}
    assert sn.bulk_check_sanctions(None) == {}


def test_risk_labels_are_a_different_table():
    """check_sanctions reads SanctionedAddress only; scam labels live elsewhere."""
    db = SessionLocal()
    try:
        db.add(RiskLabel(address="0x" + "3" * 40, source="ScamSniffer", category="Scam",
                         label="phishing", confidence="high"))
        db.commit()
    finally:
        db.close()

    assert sn.check_sanctions("0x" + "3" * 40)["is_sanctioned"] is False


def test_the_manual_list_stays_documented():
    """Every manual entry must carry a source, a date and a URL."""
    for address, entry in sn.MANUAL_BLACKLIST.items():
        assert address == address.lower()
        assert entry["source"] and entry["listed_at"] and entry["source_url"]
        assert entry["category"]
