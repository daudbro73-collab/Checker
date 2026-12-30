"""The PDF report: what it says when the data is missing, and whom it accuses.

The PDF is the artefact that leaves the system — a client forwards it to an
exchange. So the two ways it can be wrong both cost money:

* it prints numbers nobody measured (a fixed "$47 253" inflow, a fixed
  "12 480.55 USDT" balance, "3.2% · $1 514" of mixer exposure);
* it reads keys that do not exist, so a shield silently reports the opposite
  of the truth (a fake asset shown as clean, or address poisoning reported on
  every wallet).

The renderer draws through a `reportlab` canvas, so the tests record the draw
calls instead of parsing a PDF: the text is what we assert on, and a real
end-to-end render proves the layout still works.
"""
from __future__ import annotations

import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import report_v2 as rv  # noqa: E402


class RecordingCanvas:
    """Stands in for reportlab's canvas, keeping every string drawn."""

    instances: list["RecordingCanvas"] = []

    def __init__(self, filename, pagesize=None, **kwargs):
        self.filename = filename
        self.texts: list[tuple[float, float, str]] = []
        self.state_calls: list[str] = []
        self.links: list[str] = []
        self.saved = False
        RecordingCanvas.instances.append(self)

    # text
    def drawString(self, x, y, text, *a, **kw):
        self.texts.append((x, y, str(text)))

    def drawRightString(self, x, y, text, *a, **kw):
        self.texts.append((x, y, str(text)))

    def drawCentredString(self, x, y, text, *a, **kw):
        self.texts.append((x, y, str(text)))

    def stringWidth(self, text, font=None, size=None):
        return len(str(text)) * (size or 7) * 0.5

    # graphics: accepted and ignored
    def __getattr__(self, name):
        if name in {"save", "showPage"}:
            def _save():
                self.saved = True
            return _save
        if name in {"saveState", "restoreState"}:
            def _state():
                self.state_calls.append(name)
            return _state
        if name == "linkURL":
            def _link(url, rect, **kw):
                self.links.append(url)
            return _link

        def _noop(*args, **kwargs):
            return None
        return _noop

    @property
    def text(self) -> str:
        return "\n".join(t for _, _, t in self.texts)

    @property
    def yy(self) -> dict[str, float]:
        """Text → y coordinate, for "did it overflow the card" checks."""
        return {t: y for _, y, t in self.texts}


@pytest.fixture
def canvas(monkeypatch):
    RecordingCanvas.instances = []
    monkeypatch.setattr(rv.canvas, "Canvas", RecordingCanvas)
    return RecordingCanvas


def render(canvas, **data):
    payload = {"lang": "ru", "risk_score": 0, "chain": "ETH", "address": "0xabc",
               "chain_data": {}, "risk_factors": [], "sanctions": {}}
    payload.update(data)
    rv.create_premium_pdf("/dev/null", payload)
    return canvas.instances[-1]


# ───────────────────────────── metadata & helpers ─────────────────────────────

def test_report_metadata_is_deterministic_given_a_nonce():
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    first = rv.compute_report_metadata("ETH", "0xabc", 10, now, nonce="ABC123")
    second = rv.compute_report_metadata("ETH", "0xabc", 10, now, nonce="ABC123")

    assert first == second
    assert first[0] == "AG-20260102-ETH-" + first[0].rsplit("-", 2)[-2] + "-ABC123"
    assert len(first[1]) == 64
    assert first[2].startswith("09.01.2026")  # +7 days


def test_the_hash_covers_the_score():
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    _, sha_low, _ = rv.compute_report_metadata("ETH", "0xabc", 10, now, nonce="AAAAAA")
    _, sha_high, _ = rv.compute_report_metadata("ETH", "0xabc", 90, now, nonce="AAAAAA")

    assert sha_low != sha_high


def test_ids_are_unique_without_a_nonce():
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    ids = {rv.compute_report_metadata("ETH", "0xabc", 0, now)[0] for _ in range(50)}

    assert len(ids) == 50


def test_metadata_stamps_now_when_no_time_is_given():
    report_id, sha, exp = rv.compute_report_metadata("ETH", "0xabc", 0)

    assert report_id.startswith("AG-")
    assert len(sha) == 64
    assert exp.count(":") == 1


def test_wrap_text_splits_on_width_and_never_loses_words():
    lines = rv.wrap_text("one two three four five six", max_width=40, font_name="Helvetica", font_size=10)

    assert len(lines) > 1
    assert " ".join(lines) == "one two three four five six"


def test_wrap_text_keeps_a_word_longer_than_the_line():
    lines = rv.wrap_text("x" * 200, max_width=10, font_name="Helvetica", font_size=10)

    assert lines == ["x" * 200]


def test_wrap_text_of_nothing_is_nothing():
    assert rv.wrap_text("", 100, "Helvetica", 10) == []


def test_shaping_an_empty_string_is_a_no_op():
    assert rv.shape_rtl("") == ""


def test_without_the_bundled_fonts_the_report_still_renders(monkeypatch):
    """The Docker image must not depend on a font directory being present;
    reportlab's base-14 fonts are the fallback."""
    import importlib

    def boom(*args, **kwargs):
        raise RuntimeError("font file missing")

    monkeypatch.setattr(rv.pdfmetrics, "registerFont", boom)
    try:
        importlib.reload(rv)
        assert rv.FONT_REGULAR == "Helvetica"
        assert rv.FONT_BOLD == "Helvetica-Bold"
        assert rv.FONT_AR_REGULAR == "Helvetica"
    finally:
        monkeypatch.undo()
        importlib.reload(rv)


# ───────────────────────────── honesty about missing data ─────────────────────────────

@pytest.mark.parametrize("invented", [
    "12 480.55 USDT", "02.11.2023", "16.09.2026", "$47 253", "$29 627",
    "3.2%", "$1 514", "100.0%",
])
def test_nothing_is_invented_when_the_payload_is_empty(canvas, invented):
    c = render(canvas)

    assert invented not in c.text


def test_missing_values_are_drawn_as_a_dash(canvas):
    c = render(canvas, chain="", address="0xabc")

    assert "—" in c.text
    assert c.text.count("—") >= 3  # chain, first_seen, last_active, balance, KPIs


def test_present_values_are_shown_verbatim(canvas):
    c = render(canvas, chain_data={
        "first_seen": "01.01.2024", "last_active": "02.02.2025",
        "balance_display": "3.5 TON", "inflow_usd": "$1 000", "outflow_usd": "$500",
    })

    assert "01.01.2024" in c.text
    assert "3.5 TON" in c.text
    assert "$1 000" in c.text


def test_a_missing_chain_is_not_printed_as_tron(canvas):
    c = render(canvas, chain=None)

    assert "TRON · TRC-20" not in c.text


# ───────────────────────────── shields: real keys only ─────────────────────────────

def test_a_fake_asset_is_reported_as_fake(canvas):
    """`has_fake_token` does not exist anywhere in the codebase; the real signal
    is asset_validity.has_fake_assets. The shield always said "clean"."""
    c = render(canvas, chain_data={"asset_validity": {"has_fake_assets": True}})

    assert rv.REPORT_I18N["ru"]["shield_fake_hit"] in c.text
    assert rv.REPORT_I18N["ru"]["fake_shield_warn"] in c.text


def test_a_fake_token_list_is_enough_to_flag_the_shield(canvas):
    c = render(canvas, chain_data={"fake_tokens": [{"symbol": "USDT"}]})

    assert rv.REPORT_I18N["ru"]["shield_fake_hit"] in c.text


def test_without_fake_assets_the_shield_is_clean(canvas):
    c = render(canvas, chain_data={"asset_validity": {"has_fake_assets": False}})

    assert rv.REPORT_I18N["ru"]["shield_fake_clean"] in c.text
    assert rv.REPORT_I18N["ru"]["fake_shield_ok"] in c.text


def test_the_direct_fake_assets_flag_is_honoured(canvas):
    c = render(canvas, chain_data={"has_fake_assets": True})

    assert rv.REPORT_I18N["ru"]["shield_fake_hit"] in c.text


def test_the_legacy_tether_flag_is_honoured(canvas):
    c = render(canvas, chain_data={"is_tether_blacklisted": True})

    assert rv.REPORT_I18N["ru"]["shield_tether_hit"] in c.text


def test_poisoning_is_clean_unless_the_list_is_not_empty(canvas):
    """The old default (`get("poisoning_attacks", 2)`) accused every wallet of
    two reflected dust attacks — the key never existed."""
    c = render(canvas, chain_data={})

    assert rv.REPORT_I18N["ru"]["shield_poison_clean"] in c.text
    assert rv.REPORT_I18N["ru"]["shield_poison_hit"] not in c.text


def test_poisoning_is_reported_when_attacks_are_listed(canvas):
    c = render(canvas, chain_data={"address_poisoning_attacks": [{"tx_hash": "0x1"}]})

    assert rv.REPORT_I18N["ru"]["shield_poison_hit"] in c.text


def test_the_legacy_poisoning_counter_still_counts(canvas):
    c = render(canvas, chain_data={"poisoning_attacks_count": 3})

    assert rv.REPORT_I18N["ru"]["shield_poison_hit"] in c.text


def test_a_sanctions_hit_is_shown(canvas):
    c = render(canvas, sanctions={"is_sanctioned": True})

    assert rv.REPORT_I18N["ru"]["shield_sanctions_hit"] in c.text


def test_an_unread_sanctions_list_is_not_reported_as_clean(canvas):
    """Same rule as the API: "not checked" is not "clean"."""
    c = render(canvas, sanctions={"is_sanctioned": False, "checked": False})

    assert rv.REPORT_I18N["ru"]["shield_sanctions_unknown"] in c.text
    assert rv.REPORT_I18N["ru"]["shield_sanctions_clean"] not in c.text


def test_a_tether_hit_comes_from_live_signals(canvas):
    c = render(canvas, chain_data={"live_signals": {"tether_blacklisted": True}})

    assert rv.REPORT_I18N["ru"]["shield_tether_hit"] in c.text


def test_an_unanswered_tether_contract_is_not_reported_as_clean(canvas):
    c = render(canvas, chain_data={"live_signals": {"tether_checked": False}})

    assert rv.REPORT_I18N["ru"]["shield_tether_unknown"] in c.text
    assert rv.REPORT_I18N["ru"]["shield_tether_clean"] not in c.text


def test_a_clean_tether_check_is_clean(canvas):
    c = render(canvas, chain_data={"live_signals": {"tether_blacklisted": False,
                                                    "tether_checked": True}})

    assert rv.REPORT_I18N["ru"]["shield_tether_clean"] in c.text


# ───────────────────────────── the verdict text ─────────────────────────────

@pytest.mark.parametrize("lang", ["ru", "en", "fr", "es", "ar"])
def test_the_cex_reason_is_localized_and_matches_the_risk_level(canvas, lang):
    c = render(canvas, lang=lang, risk_score=90, sanctions={"is_sanctioned": True})

    reason = rv.REPORT_I18N[lang]["cex_reason_critical"]
    expected = rv.shape_rtl(reason) if lang == "ar" else reason
    assert expected[:20] in c.text


def test_a_critical_report_never_claims_everything_is_normal(canvas):
    """This Russian sentence was drawn on every report: "all on-chain criteria
    are normal ... no ties to illegal platforms" — including on a sanction hit."""
    c = render(canvas, lang="en", risk_score=95, sanctions={"is_sanctioned": True})

    assert "Все ончейн-критерии в норме" not in c.text
    assert "не обнаружено" not in c.text
    assert rv.REPORT_I18N["en"]["cex_reason_critical"][:20] in c.text


def test_an_english_report_contains_no_cyrillic(canvas):
    c = render(canvas, lang="en", risk_score=50, chain_data={"fake_tokens": [{}]})

    assert not any("а" <= ch.lower() <= "я" for ch in c.text), \
        [t for t in c.text.split("\n") if any("а" <= ch.lower() <= "я" for ch in t)][:5]


def test_the_engine_level_warning_is_shown_as_risk(canvas):
    c = render(canvas, risk_score=55, risk_level="WARNING")

    assert rv.REPORT_I18N["ru"]["risk_label_risk"] in c.text


def test_an_unknown_level_falls_back_to_the_score(canvas):
    c = render(canvas, risk_score=10, risk_level="WHATEVER")

    assert rv.REPORT_I18N["ru"]["risk_label_safe"] in c.text


@pytest.mark.parametrize("score,key", [
    (0, "risk_label_safe"), (25, "risk_label_caution"),
    (45, "risk_label_risk"), (90, "risk_label_critical"),
])
def test_the_level_follows_the_score(canvas, score, key):
    c = render(canvas, risk_score=score)

    assert rv.REPORT_I18N["ru"][key] in c.text


# ───────────────────────────── exposure rows ─────────────────────────────

def test_measured_exposure_is_printed(canvas):
    c = render(canvas, scoring_meta={"exposure_pct_in_90d": 12.5})

    assert "12.5%" in c.text
    assert "87.5%" in c.text


def test_exposure_rows_come_from_the_factors_without_inventing_amounts(canvas):
    c = render(canvas, risk_score=45, risk_factors=[
        {"desc": "Mixer exposure (Tornado Cash)", "level": "CRITICAL"},
        {"desc": "High-risk P2P volume", "level": "WARNING"},
    ])

    assert "Mixer exposure" in c.text
    assert "$1 514" not in c.text
    assert "3.2%" not in c.text


def test_junk_scoring_meta_falls_back_to_the_factors(canvas):
    c = render(canvas, scoring_meta="nope", risk_factors=[
        {"desc": "Sanctioned counterparty", "level": "CRITICAL"}])

    assert "Sanctioned counterparty" in c.text


def test_factors_without_a_description_are_skipped(canvas):
    c = render(canvas, risk_factors=[{"level": "CRITICAL"}, {"desc": "   "}])

    assert rv.REPORT_I18N["ru"]["exposure_none"] in c.text


def test_unmeasured_exposure_says_so(canvas):
    c = render(canvas)

    assert rv.REPORT_I18N["ru"]["exposure_none"] in c.text


def test_a_provided_breakdown_is_used_verbatim(canvas):
    c = render(canvas, chain_data={"exposure_breakdown": [
        ("• Measured mixer inflow", "0.4%", rv.COLOR_CRITICAL)]})

    assert "Measured mixer inflow" in c.text


# ───────────────────────────── render plumbing ─────────────────────────────

def test_a_free_trial_report_is_watermarked(canvas):
    c = render(canvas, is_free_trial=True)

    assert rv.REPORT_I18N["ru"]["free_badge"] in c.text
    assert "saveState" in c.state_calls and "restoreState" in c.state_calls


def test_demo_and_verified_badges(canvas):
    assert rv.REPORT_I18N["ru"]["demo_badge"] in render(canvas, is_demo=True).text
    RecordingCanvas.instances = []
    assert rv.REPORT_I18N["ru"]["verified_badge"] in render(canvas).text


def test_the_verify_link_is_clickable_and_matches_the_report_id(canvas):
    c = render(canvas, report_id="AG-20260102-ETH-ABCDEF-123456")

    assert any("AG-20260102-ETH-ABCDEF-123456" in link for link in c.links)


def test_a_provided_report_id_is_reused_and_not_regenerated(canvas):
    c = render(canvas, report_id="AG-20260102-ETH-ABCDEF-123456")

    assert "AG-20260102-ETH-ABCDEF-123456" in c.text


def test_the_sha256_line_shows_the_full_hash(canvas):
    c = render(canvas, sha256="a" * 64)

    assert "a" * 64 in c.text


def test_the_document_is_saved_once(canvas):
    c = render(canvas)

    assert c.saved is True


@pytest.mark.parametrize("lang", ["ru", "en", "fr", "es", "ar"])
def test_every_language_renders(canvas, lang):
    c = render(canvas, lang=lang, risk_score=42, chain_data={"fake_tokens": [{}]})

    assert len(c.texts) > 30


def test_an_unknown_language_falls_back_to_russian(canvas):
    c = render(canvas, lang="xx")

    assert rv.REPORT_I18N["ru"]["verified_badge"] in c.text


def test_an_arabic_report_shapes_the_text(canvas):
    """Arabic is drawn in presentation forms (U+FB50..U+FEFF), not in the
    isolated letters that are stored in the table."""
    c = render(canvas, lang="ar")

    assert any("\ufe70" <= ch <= "\ufeff" for ch in c.text)


def test_a_junk_payload_does_not_crash_the_renderer(canvas):
    c = render(canvas, risk_score="oops", chain_data="nope",
               risk_factors="nope", sanctions="nope")

    assert c.saved is True


# ───────────────────────────── real PDF end to end ─────────────────────────────

def test_a_real_pdf_is_one_page(tmp_path):
    path = tmp_path / "report.pdf"
    rv.create_premium_pdf(str(path), {
        "lang": "en", "risk_score": 80, "chain": "ETH", "address": "0x" + "a" * 40,
        "chain_data": {"asset_validity": {"has_fake_assets": True}},
        "risk_factors": [{"desc": "Direct match", "level": "CRITICAL"}],
        "sanctions": {"is_sanctioned": True},
    })

    raw = path.read_bytes()
    assert raw.startswith(b"%PDF")
    assert len(re.findall(rb"/Type\s*/Page(?![a-zA-Z])", raw)) == 1  # not /Pages
    assert len(raw) > 10_000


def test_without_the_arabic_reshaper_the_text_is_passed_through(monkeypatch):
    """Arabic shaping is optional: without the library the report is ugly, not
    broken."""
    import importlib
    import sys

    monkeypatch.setitem(sys.modules, "arabic_reshaper", None)
    monkeypatch.setitem(sys.modules, "bidi.algorithm", None)
    try:
        importlib.reload(rv)
        assert rv.shape_rtl("سلام") == "سلام"
    finally:
        monkeypatch.undo()
        importlib.reload(rv)


def test_i18n_tables_have_the_same_keys():
    """A key added to one language and forgotten in another is a KeyError at
    render time — i.e. a paid report the user never receives."""
    base = set(rv.REPORT_I18N["ru"])
    for lang, table in rv.REPORT_I18N.items():
        assert set(table) == base, (lang, set(table) ^ base)


# ───────────────────── the two KPI numbers ─────────────────────
# The labels "входящий/исходящий объём" were on the page from the first version
# and the values were "—", because nothing in the pipeline ever produced them.

def test_the_kpis_print_the_measured_dollar_volumes(canvas):
    c = render(canvas, chain_data={"inflow_usd": "$12,345", "outflow_usd": "$0"})

    assert "$12,345" in c.text
    assert "$0" in c.text


def test_a_missing_volume_stays_a_dash(canvas):
    c = render(canvas, chain_data={"inflow_usd": None, "outflow_usd": None})

    assert rv.REPORT_I18N["ru"]["no_data"] in c.text


def test_unpriced_transfers_are_marked_and_explained(canvas):
    c = render(canvas, chain_data={"inflow_usd": "$100", "flow_unpriced": 3})

    assert "$100*" in c.text
    assert rv.REPORT_I18N["ru"]["flow_note"].format(n=3) in c.text


def test_no_asterisk_when_everything_was_priced(canvas):
    c = render(canvas, chain_data={"inflow_usd": "$100", "flow_unpriced": 0})

    assert "$100*" not in c.text
    assert rv.REPORT_I18N["ru"]["flow_note"].format(n=1) not in c.text


def test_a_broken_unpriced_counter_does_not_break_the_page(canvas):
    c = render(canvas, chain_data={"inflow_usd": "$100", "flow_unpriced": "n/a"})

    assert "$100" in c.text


def test_every_language_can_explain_an_unpriced_transfer():
    for lang, tr in rv.REPORT_I18N.items():
        assert "{n}" in tr["flow_note"], lang
        assert tr["flow_note"].format(n=7)
