"""Paid API documentation: readable contract, closed schema.

The app runs with `openapi_url=None`, so nothing about the API is public. The
fix must not undo that: the schema is served only to a valid `X-API-Key`, the
page never puts the key in a URL, and it loads nothing from a third-party host
(a docs page that pulls script from a CDN is a supply-chain surface).
"""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import http_support  # noqa: E402
from api_docs import render_docs_html  # noqa: E402

API = http_support.client()


@pytest.fixture(autouse=True)
def _limits():
    http_support.reset_limits()


def _schema():
    import main

    return main.app.openapi()


def _api_key(user, *, quota=500, used=0, plan="api_starter"):
    from database import ApiKey, SessionLocal

    raw = "live_" + hashlib.md5(f"{user.id}".encode()).hexdigest()
    db = SessionLocal()
    try:
        db.add(ApiKey(
            user_id=user.id,
            key_hash=hashlib.sha256(raw.encode()).hexdigest(),
            key_prefix=raw[:8],
            plan=plan,
            quota_monthly=quota,
            used_this_month=used,
            active=True,
        ))
        db.commit()
    finally:
        db.close()
    return raw


# ───────────────────────────── the schema endpoint ─────────────────────────────

def test_the_schema_is_not_public():
    resp = API.get("/api/v1/openapi.json")

    assert resp.status_code == 401


def test_a_wrong_key_gets_nothing():
    resp = API.get("/api/v1/openapi.json", headers={"X-API-Key": "not-a-key"})

    assert resp.status_code == 401


def test_a_paying_customer_gets_the_schema():
    user = http_support.make_user()
    key = _api_key(user)

    resp = API.get("/api/v1/openapi.json", headers={"X-API-Key": key})

    assert resp.status_code == 200
    spec = resp.json()
    assert spec["openapi"].startswith("3.")
    assert "/v1/check" in spec["paths"] or "/check" in spec["paths"]
    assert resp.headers["cache-control"] == "no-store"


def test_an_exhausted_key_is_told_why():
    user = http_support.make_user()
    key = _api_key(user, quota=10, used=10)

    assert API.get("/api/v1/openapi.json", headers={"X-API-Key": key}).status_code == 402


def test_reading_the_schema_does_not_burn_quota():
    from database import ApiKey, SessionLocal

    user = http_support.make_user()
    key = _api_key(user, quota=500, used=0)

    API.get("/api/v1/openapi.json", headers={"X-API-Key": key})

    db = SessionLocal()
    try:
        record = db.query(ApiKey).filter(ApiKey.user_id == user.id).first()
        assert record.used_this_month == 0
    finally:
        db.close()


def test_the_new_routes_stay_out_of_the_schema():
    # They are for humans and must not appear as API surface of their own.
    spec = _schema()

    assert "/api/v1/docs" not in spec["paths"]
    assert "/api/v1/openapi.json" not in spec["paths"]


# ───────────────────────────── the page ─────────────────────────────

def test_the_docs_page_loads_without_a_key():
    resp = API.get("/api/v1/docs")

    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"


def test_the_page_lists_the_endpoints_in_the_html():
    html = API.get("/api/v1/docs").text

    assert "/check" in html
    assert "/api/v1/verify" in html
    assert "X-API-Key" in html


def test_the_page_loads_nothing_from_a_third_party():
    html = API.get("/api/v1/docs").text

    assert "<script src" not in html.lower()
    assert "cdn." not in html.lower()
    assert "unpkg" not in html.lower()
    assert "googleapis" not in html.lower()


def test_the_page_is_not_indexed():
    assert "noindex" in API.get("/api/v1/docs").text


def test_the_key_is_never_put_in_a_url():
    html = API.get("/api/v1/docs").text

    # The key travels in a header, from a constant URL: no ?api_key=, no
    # #key=, and the fetch target does not interpolate the key.
    assert "api_key=" not in html.lower()
    assert "fetch('/api/v1/openapi.json'" in html
    assert "sessionStorage" in html
    assert re.search(r"fetch\([^)]*\+ *key", html) is None


def test_the_page_says_what_the_plans_cost():
    html = API.get("/api/v1/docs").text

    assert "$49" in html
    assert "$199" in html


# ───────────────────────────── the renderer ─────────────────────────────

def test_the_renderer_works_on_an_empty_schema():
    html = render_docs_html({})

    assert "The schema is empty." in html


def test_parameters_are_resolved_through_refs():
    spec = {
        "openapi": "3.1.0",
        "info": {"version": "1.0"},
        "components": {"schemas": {"Chain": {"type": "string"}}},
        "paths": {
            "/x": {
                "get": {
                    "summary": "Thing",
                    "tags": ["things"],
                    "parameters": [
                        {"name": "chain", "in": "query", "required": True,
                         "schema": {"$ref": "#/components/schemas/Chain"}},
                    ],
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
    }

    html = render_docs_html(spec)

    assert "<code>chain</code>" in html
    assert "string" in html
    assert "required" in html
    assert "200" in html


def test_an_unresolvable_ref_does_not_crash_the_page():
    spec = {"paths": {"/x": {"get": {"parameters": [
        {"name": "p", "in": "query", "schema": {"$ref": "#/components/schemas/Missing"}}]}}}}

    assert render_docs_html(spec)


def test_user_controlled_text_is_escaped():
    spec = {"paths": {"/x": {"get": {"summary": "<script>alert(1)</script>",
                                     "tags": ["<img src=x onerror=1>"]}}}}

    html = render_docs_html(spec)

    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html
    assert "<img src=x" not in html


def test_a_path_item_that_is_not_an_object_is_skipped():
    html = render_docs_html({"paths": {"/broken": "nonsense", "/ok": {"get": {"summary": "Fine"}}}})

    assert "Fine" in html


def test_a_remote_ref_is_not_followed():
    spec = {"paths": {"/x": {"get": {"parameters": [
        {"name": "p", "in": "query", "schema": {"$ref": "https://evil.example/schema.json"}}]}}}}

    html = render_docs_html(spec)

    assert "<code>p</code>" in html


def test_an_optional_union_parameter_shows_its_type():
    spec = {"paths": {"/x": {"get": {"parameters": [
        {"name": "depth", "in": "query",
         "schema": {"anyOf": [{"type": "integer"}, {"type": "null"}]}}]}}}}

    assert "integer" in render_docs_html(spec)
