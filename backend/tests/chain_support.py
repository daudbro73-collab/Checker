"""Shared HTTP plumbing for the chain-service tests.

A real (in-process) `httpx.AsyncClient` backed by `MockTransport`, so tests
exercise URL building, status handling and JSON parsing instead of replacing
the functions that do it.
"""
from __future__ import annotations

import httpx

import services.chain as chain_mod

#: Captured at import: patching `chain_mod.httpx.AsyncClient` mutates the httpx
#: module itself, so a second patch in the same test would otherwise "wrap" the
#: previous factory and keep the first handler alive.
REAL_CLIENT = httpx.AsyncClient


def route(monkeypatch, handler):
    """Point every HTTP call in the chain service at an in-process transport."""
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def factory(*args, **kwargs):
        return REAL_CLIENT(transport=httpx.MockTransport(wrapped))

    monkeypatch.setattr(chain_mod, "get_http_client", factory)
    monkeypatch.setattr(chain_mod.httpx, "AsyncClient", factory)
    return seen


def by_path(routes: dict, default: httpx.Response | None = None):
    """Dispatch a request on its path suffix, with an optional catch-all."""
    def handler(request: httpx.Request) -> httpx.Response:
        for suffix, response in routes.items():
            if request.url.path.endswith(suffix):
                return response(request) if callable(response) else response
        if default is not None:
            return default
        raise AssertionError(f"unexpected request: {request.url}")
    return handler


def ok(payload: dict | list) -> httpx.Response:
    return httpx.Response(200, json=payload)
