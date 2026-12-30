"""HTTP contract of /auth/monitors — the watch list behind Telegram alerts.

The router had no tests at all (33%). Two behaviours matter beyond the happy
path: garbage addresses must not become monitors, and one wallet must not be
watchable twice under different letter case, or the owner gets two alerts.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import http_support  # noqa: E402

API = http_support.client()

TRON = "T" + "m" * 33
ETH = "0x" + "ab" * 20


@pytest.fixture(autouse=True)
def _limits():
    http_support.reset_limits()


@pytest.fixture
def user():
    return http_support.make_user(email=f"{http_support.unique('mon')}@example.com")


@pytest.fixture(autouse=True)
def _no_baseline(monkeypatch):
    """Baseline scoring runs a full wallet analysis over the network."""
    import services.monitor_worker as worker

    async def fake(db, monitor):
        return {"id": monitor.id}

    monkeypatch.setattr(worker, "recheck_monitor", fake)


def _auth(user):
    return http_support.auth_headers(user)


def _add(user, address=TRON, chain="TRON", label=None):
    return API.post("/auth/monitors", json={"address": address, "chain": chain, "label": label},
                    headers=_auth(user))


# ─────────────────────────────── create ───────────────────────────────

def test_add_and_list_a_monitor(user):
    created = _add(user, TRON, "TRON", "my wallet")

    assert created.status_code == 200
    body = created.json()
    assert body["status"] == "ok"
    assert body["monitor"]["address"] == TRON
    assert body["monitor"]["label"] == "my wallet"

    listed = API.get("/auth/monitors", headers=_auth(user)).json()
    assert [m["address"] for m in listed["monitors"]] == [TRON]
    assert listed["max_per_user"] >= 1


def test_add_rejects_an_address_that_is_not_on_the_claimed_chain(user):
    """Before this, any string became a monitor and the worker re-analysed it."""
    for address, chain in (("12345", "TRON"), ("not-an-address", "ETH"),
                           (TRON, "ETH"), ("0x123", "SOL")):
        resp = _add(user, address, chain)
        assert resp.status_code == 400, (address, chain, resp.text)
        assert "Invalid" in resp.json()["detail"]

    assert API.get("/auth/monitors", headers=_auth(user)).json()["monitors"] == []


def test_add_rejects_an_unsupported_chain(user):
    resp = _add(user, "anything", "DOGE")

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Unsupported chain"


def test_add_requires_an_address(user):
    assert _add(user, "   ").status_code == 400


def test_the_same_wallet_in_different_case_is_the_same_monitor(user):
    """EVM addresses are case-insensitive: two rows would double every alert."""
    _add(user, ETH.upper().replace("0X", "0x"), "ETH")
    second = _add(user, ETH, "ETH")

    assert second.json()["status"] == "exists"
    listed = API.get("/auth/monitors", headers=_auth(user)).json()["monitors"]
    assert len(listed) == 1
    assert listed[0]["address"] == ETH.lower()


def test_existing_monitor_accepts_a_new_label(user):
    _add(user, TRON, "TRON", "old name")

    renamed = _add(user, TRON, "TRON", "new name")

    assert renamed.json()["status"] == "exists"
    listed = API.get("/auth/monitors", headers=_auth(user)).json()["monitors"]
    assert listed[0]["label"] == "new name"


def test_label_is_trimmed_to_the_column_size(user):
    resp = _add(user, TRON, "TRON", "x" * 200)

    assert len(resp.json()["monitor"]["label"]) == 80


def test_monitor_limit_per_user(user, monkeypatch):
    import routers.monitors as mon_mod

    monkeypatch.setattr(mon_mod.settings, "MONITOR_MAX_PER_USER", 1, raising=False)
    assert _add(user, TRON, "TRON").status_code == 200

    second = _add(user, ETH, "ETH")

    assert second.status_code == 400
    assert "Max 1 monitors" in second.json()["detail"]


def test_monitors_are_per_user(user):
    other = http_support.make_user(email=f"{http_support.unique('racy')}@example.com")
    _add(user, TRON, "TRON")

    assert API.get("/auth/monitors", headers=_auth(other)).json()["monitors"] == []


def test_monitor_endpoints_require_authentication():
    assert API.get("/auth/monitors").status_code == 401
    assert API.post("/auth/monitors", json={"address": TRON, "chain": "TRON"}).status_code == 401


# ─────────────────────────────── update / delete ───────────────────────────────

def test_update_label_and_notifications(user):
    monitor_id = _add(user).json()["monitor"]["id"]

    resp = API.patch(f"/auth/monitors/{monitor_id}",
                     params={"label": "  renamed  ", "notify_telegram": False},
                     headers=_auth(user))

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "id": monitor_id, "label": "renamed",
                           "notify_telegram": False, "notify_email": False}
    listed = API.get("/auth/monitors", headers=_auth(user)).json()["monitors"][0]
    assert listed["label"] == "renamed"
    assert listed["notify_telegram"] is False


def test_update_to_an_empty_label_clears_it(user):
    monitor_id = _add(user, TRON, "TRON", "named").json()["monitor"]["id"]

    API.patch(f"/auth/monitors/{monitor_id}", params={"label": "   "}, headers=_auth(user))

    assert API.get("/auth/monitors", headers=_auth(user)).json()["monitors"][0]["label"] is None


def test_delete_retires_the_monitor_instead_of_dropping_the_history(user):
    monitor_id = _add(user).json()["monitor"]["id"]

    assert API.delete(f"/auth/monitors/{monitor_id}", headers=_auth(user)).status_code == 200

    assert API.get("/auth/monitors", headers=_auth(user)).json()["monitors"] == []
    from database import AddressMonitor, SessionLocal

    db = SessionLocal()
    try:
        row = db.query(AddressMonitor).filter(AddressMonitor.id == monitor_id).one()
        assert row.active is False  # the row survives for audit
    finally:
        db.close()


def test_cannot_touch_someone_elses_monitor(user):
    owner = http_support.make_user(email=f"{http_support.unique('own')}@example.com")
    monitor_id = _add(owner).json()["monitor"]["id"]

    assert API.delete(f"/auth/monitors/{monitor_id}", headers=_auth(user)).status_code == 404
    assert API.patch(f"/auth/monitors/{monitor_id}", params={"label": "x"},
                     headers=_auth(user)).status_code == 404


def test_deleting_an_unknown_monitor_is_404(user):
    assert API.delete("/auth/monitors/999999", headers=_auth(user)).status_code == 404


def test_a_deleted_address_can_be_watched_again(user):
    monitor_id = _add(user).json()["monitor"]["id"]
    API.delete(f"/auth/monitors/{monitor_id}", headers=_auth(user))

    again = _add(user, TRON, "TRON")

    assert again.json()["status"] == "ok"  # a fresh row, not "exists"
    assert again.json()["monitor"]["id"] != monitor_id


# ───────────────────────────── e-mail channel ─────────────────────────────

def test_a_monitor_can_be_created_with_email_alerts(user):
    resp = API.post("/auth/monitors",
                    json={"address": TRON, "chain": "TRON", "notify_email": True},
                    headers=_auth(user))

    assert resp.status_code == 200
    assert resp.json()["monitor"]["notify_email"] is True


def test_email_alerts_are_off_by_default(user):
    resp = _add(user)

    assert resp.json()["monitor"]["notify_email"] is False


def test_email_can_be_switched_on_and_off(user):
    monitor_id = _add(user).json()["monitor"]["id"]
    params = {"notify_email": True}

    assert API.patch(f"/auth/monitors/{monitor_id}", params=params,
                     headers=_auth(user)).json()["notify_email"] is True
    assert API.patch(f"/auth/monitors/{monitor_id}", params={"notify_email": False},
                     headers=_auth(user)).json()["notify_email"] is False


def test_email_cannot_be_enabled_without_an_address(user):
    # Otherwise the user gets a monitor that silently never notifies.
    from database import SessionLocal, User

    db = SessionLocal()
    try:
        db.query(User).filter(User.id == user.id).update({"email": ""})
        db.commit()
    finally:
        db.close()

    monitor_id = _add(user).json()["monitor"]["id"]
    resp = API.patch(f"/auth/monitors/{monitor_id}", params={"notify_email": True},
                     headers=_auth(user))

    assert resp.status_code == 400
    assert "e-mail" in resp.json()["detail"].lower()


def test_the_list_shows_both_channels(user):
    _add(user)

    listed = API.get("/auth/monitors", headers=_auth(user)).json()["monitors"][0]

    assert listed["notify_telegram"] is True
    assert listed["notify_email"] is False


def test_a_failed_baseline_is_reported_instead_of_hidden(user, monkeypatch):
    """`print` inside a request lost the failure: the caller got "ok", and the
    monitor sat there with no baseline score."""
    import services.monitor_worker as worker

    async def broken(db, monitor):
        raise RuntimeError("explorer timeout")

    monkeypatch.setattr(worker, "recheck_monitor", broken)

    resp = _add(user)

    assert resp.status_code == 200
    assert "explorer timeout" in resp.json()["monitor"]["baseline_error"]


def test_a_good_baseline_reports_no_error(user):
    assert _add(user).json()["monitor"]["baseline_error"] is None
