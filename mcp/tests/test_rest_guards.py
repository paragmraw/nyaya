"""Regression tests for the REST/MCP edge guards (F9/F12/F13/F17/F31/F32)."""

from __future__ import annotations

import asyncio
import json
from datetime import date as Date
from typing import Any

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from nyaya import rest
from nyaya.config import get_rate_limit_settings, get_settings
from nyaya.exceptions import StorageUnavailable
from nyaya.http_app import create_http_app
from nyaya.models import JudgmentMeta
from nyaya.tools._error import structured_errors
from tests.test_tools_contract import _build_rich_memory_backend


def _request(*, path: str = "/api/corpus-status", body: bytes = b"") -> Request:
    scope = {
        "type": "http",
        "method": "POST" if body else "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-type", b"application/json")] if body else [],
        "client": ("198.51.100.9", 5000),
        "server": ("testserver", 80),
        "scheme": "http",
    }
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


def test_rest_judgments_drops_publication_banned_cards() -> None:
    """F9: /api/judgments must enforce the same ban policy as the MCP tool."""
    backend = _build_rich_memory_backend()
    safe_prov = next(iter(backend.judgments.values())).provenance
    banned = JudgmentMeta(
        case_id="sc:2020:sealed",
        court_tier="supreme_court",
        court_code="SCI",
        court_name="Supreme Court of India",
        title="Matter ordered to be kept in a sealed cover v. State",
        snippet="The report shall not be opened.",
        decision_date=Date(2020, 1, 1),
        year=2020,
        bench_strength=3,
        provenance=safe_prov,
    )
    backend.judgments[banned.case_id] = banned

    app = create_http_app(backend=backend)
    with TestClient(app) as client:
        resp = client.get("/api/judgments?tier=supreme_court&limit=100")
    assert resp.status_code == 200
    case_ids = {item["case_id"] for item in resp.json()["items"]}
    assert "sc:2020:sealed" not in case_ids
    # A normal record still comes back.
    assert "ildc:2021:sample" in case_ids


@pytest.mark.asyncio
async def test_corpus_status_uses_single_flight_cache() -> None:
    """F17: two public status calls collect the expensive snapshot once."""

    class _CountingBackend:
        def __init__(self) -> None:
            self.calls = 0

        def corpus_status(self, **_kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            return {"counts": {}, "tiers": {"sqlite_core": "ok"}}

    backend = _CountingBackend()
    original = rest.get_backend
    rest.get_backend = lambda: backend  # type: ignore[assignment]
    rest._CORPUS_STATUS_CACHE.clear()
    try:
        first = await rest._build_corpus_status_dict(_request())
        second = await rest._build_corpus_status_dict(_request())
    finally:
        rest.get_backend = original  # type: ignore[assignment]
        rest._CORPUS_STATUS_CACHE.clear()
    assert first == second
    assert backend.calls == 1


def test_failed_api_key_attempts_are_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    """F12: OperatorAuth runs inside RateLimit, so bad keys consume the bucket."""
    monkeypatch.setenv("NYAYA_REQUIRE_API_KEY", "1")
    monkeypatch.setenv("NYAYA_OPERATOR_API_KEY", "correct-key")
    get_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    try:
        app = create_http_app(backend=_build_rich_memory_backend())
        statuses: list[int] = []
        with TestClient(app) as client:
            for _ in range(get_rate_limit_settings().mcp_per_min + 5):
                statuses.append(
                    client.post(
                        "/mcp",
                        headers={"X-Nyaya-API-Key": "wrong-key"},
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    ).status_code
                )
    finally:
        get_settings.cache_clear()
        get_rate_limit_settings.cache_clear()
    assert 401 in statuses
    assert 429 in statuses


def test_preview_call_redacts_storage_errors() -> None:
    """F13: a structured StorageUnavailable must not leak paths to the caller."""
    app = create_http_app(backend=_build_rich_memory_backend())
    mcp = app.state.mcp

    @mcp.tool(name="explode_storage")
    @structured_errors
    def explode_storage() -> str:
        raise StorageUnavailable(
            "SQLite core not found at C:\\Users\\svc-nyaya\\.cache\\nyaya-core.sqlite"
        )

    @mcp.tool(name="explode_oserror")
    def explode_oserror() -> str:
        raise OSError("boom at C:\\secret\\nyaya-core.sqlite")

    with TestClient(app) as client:
        storage_resp = client.post(
            "/api/mcp-preview/call",
            json={"tool": "explode_storage", "arguments": {}},
        )
        os_resp = client.post(
            "/api/mcp-preview/call",
            json={"tool": "explode_oserror", "arguments": {}},
        )

    assert storage_resp.status_code == 200
    storage_body = storage_resp.text
    assert "svc-nyaya" not in storage_body
    assert "nyaya-core.sqlite" not in storage_body
    payload = storage_resp.json()
    error = payload["result"]["error"]
    assert error["code"] == "storage_unavailable"
    assert error.get("request_id")
    assert "svc-nyaya" not in json.dumps(payload["jsonrpc_response"])

    assert os_resp.status_code == 200
    assert "C:\\secret" not in os_resp.text


@pytest.mark.asyncio
async def test_audit_semaphore_is_held_until_worker_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F32: a timed-out/abandoned audit keeps its slot until the worker exits."""
    started = asyncio.Event()
    release = asyncio.Event()

    class _Response:
        def model_dump(self, **_kwargs: Any) -> dict[str, Any]:
            return {"status": "ok"}

    async def _fake_verify_citations(**_kwargs: Any) -> _Response:
        started.set()
        await release.wait()
        return _Response()

    monkeypatch.setattr(rest, "verify_citations", _fake_verify_citations)
    semaphore = rest._get_audit_semaphore()

    request = _request(
        path="/api/audit-brief",
        body=json.dumps({"text": "IPC s. 302"}).encode(),
    )
    task = asyncio.create_task(rest.audit_brief_endpoint(request))
    await asyncio.wait_for(started.wait(), timeout=1.0)

    # One slot is held by the running audit; only three remain.
    for _ in range(rest.AUDIT_BRIEF_MAX_IN_FLIGHT - 1):
        await asyncio.wait_for(semaphore.acquire(), timeout=0.5)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(semaphore.acquire(), timeout=0.05)
    for _ in range(rest.AUDIT_BRIEF_MAX_IN_FLIGHT - 1):
        semaphore.release()

    release.set()
    response = await asyncio.wait_for(task, timeout=1.0)
    assert response.status_code == 200

    # The slot was released only when the audit worker actually finished.
    for _ in range(rest.AUDIT_BRIEF_MAX_IN_FLIGHT):
        await asyncio.wait_for(semaphore.acquire(), timeout=0.5)
    for _ in range(rest.AUDIT_BRIEF_MAX_IN_FLIGHT):
        semaphore.release()


def test_health_key_resolution_never_runs_on_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F31: resolving the /health cache key may load the manifest; do it off-loop."""
    from nyaya import http_app as http_app_mod

    observed_on_loop: list[bool] = []
    names = ("get_backend", "get_analytics", "get_retrieval")
    reals = {name: getattr(http_app_mod._storage, name) for name in names}

    def _wrap(name: str):
        def _inner(*args: Any, **kwargs: Any):
            try:
                asyncio.get_running_loop()
                observed_on_loop.append(True)
            except RuntimeError:
                observed_on_loop.append(False)
            return reals[name](*args, **kwargs)

        return _inner

    for name in names:
        monkeypatch.setattr(http_app_mod._storage, name, _wrap(name))

    app = create_http_app(backend=_build_rich_memory_backend())
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

    assert observed_on_loop, "storage accessors were never exercised"
    assert not any(observed_on_loop), "storage accessor ran on the event loop"
