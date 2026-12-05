"""Integration tests for /preview/* routes and zero-LLM Studio REST endpoints."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from starlette.testclient import TestClient

from nyaya import storage
from nyaya.config import get_settings
from nyaya.models import ProvisionRecord, SourceProvenance, StatutoryValidity
from nyaya.preview.config import reset_preview_settings_cache
from nyaya.server import create_http_app
from tests.test_tools_contract import _build_rich_memory_backend

pytestmark = pytest.mark.integration


def _setup_app():
    backend = _build_rich_memory_backend()
    storage.set_backend(backend)
    return create_http_app(backend=backend), backend


def test_preview_health_and_turn_when_ai_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("NYAYA_PREVIEW_API_KEY", "NVIDIA_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    reset_preview_settings_cache()
    try:
        app, _ = _setup_app()
        with TestClient(app) as client:
            rh = client.get("/preview/health")
            assert rh.status_code == 200
            hb = rh.json()
            assert hb["ai_enabled"] is False
            assert hb["status"] == "degraded"
            assert hb["tools_loaded"] == 15
            assert hb["is_nvidia_provider"] is True
            assert hb["is_nvidia"] is True

            rt = client.post("/preview/turn", json={"message": "What is IPC 302?"})
            assert rt.status_code == 503
            tb = rt.json()
            assert tb["message"] == "preview_ai_unconfigured"
            assert tb["detail"]
            assert tb["rid"]
    finally:
        reset_preview_settings_cache()


def test_preview_turn_422_uses_unified_error_shape() -> None:
    app, _ = _setup_app()
    with TestClient(app) as client:
        r = client.post("/preview/turn", json={"message": "   "})
        assert r.status_code == 422
        body = r.json()
        assert body["message"] == "validation_error"
        assert body["detail"]
        assert body["rid"]

        r_bad = client.post("/preview/turn", content="not-json", headers={"Content-Type": "application/json"})
        assert r_bad.status_code == 422
        assert r_bad.json()["message"] == "validation_error"


def test_preview_turn_streams_sse_v2_and_keepalive_pings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NYAYA_PREVIEW_API_KEY", "dummy-preview-key")
    monkeypatch.setenv("NYAYA_PREVIEW_SSE_KEEPALIVE_S", "0.03")
    reset_preview_settings_cache()

    turn_idx = {"n": 0}

    async def _mock_handler(_request: httpx.Request) -> httpx.Response:
        turn_idx["n"] += 1
        if turn_idx["n"] == 1:
            await asyncio.sleep(0.06)  # triggers at least one keepalive ping
            args_str = json.dumps({"act": "IPC", "ref": "302"})
            chunk_payload = {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "c1",
                                    "function": {"name": "get_provision", "arguments": args_str},
                                }
                            ]
                        }
                    }
                ]
            }
            sse = f"data: {json.dumps(chunk_payload)}\n\ndata: [DONE]\n\n"
            return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})
        ans_payload = {"choices": [{"delta": {"content": "Murder is under [[act: IPC, ref: s. 302]]."}}]}
        sse = f"data: {json.dumps(ans_payload)}\n\ndata: [DONE]\n\n"
        return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})

    import nyaya.preview.routes as preview_routes
    from nyaya.preview.llm_client import OpenAICompatClient

    orig_factory = preview_routes._make_llm_client
    monkeypatch.setattr(
        preview_routes,
        "_make_llm_client",
        lambda s: OpenAICompatClient(
            s,
            client=httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler)),
        ),
    )
    try:
        app, _ = _setup_app()
        with TestClient(app) as client:
            r = client.post("/preview/turn", json={"message": "Explain IPC s. 302"})
            assert r.status_code == 200
            assert "event: meta" in r.text
            assert "event: ping" in r.text
            assert "event: tool_start" in r.text
            assert "event: tool_result" in r.text
            assert "event: citations" in r.text
            assert "event: done" in r.text
            assert "raw_json" in r.text
            assert "duration_ms" in r.text
    finally:
        monkeypatch.setattr(preview_routes, "_make_llm_client", orig_factory)
        reset_preview_settings_cache()


def test_api_tools_includes_input_schema_and_category_for_all_15_tools() -> None:
    app, _ = _setup_app()
    with TestClient(app) as client:
        r = client.get("/api/tools")
        assert r.status_code == 200
        body = r.json()
        assert body["total"] == 15
        counts: dict[str, int] = {}
        for item in body["items"]:
            assert isinstance(item["input_schema"], dict)
            assert item["input_schema"].get("type") == "object"
            cat = item["category"]
            counts[cat] = counts.get(cat, 0) + 1
        assert counts == {"statutes": 7, "judgments": 4, "audit": 2, "meta": 2}


def test_direct_mcp_preview_call_all_tools_and_commercial_safe_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = _setup_app()
    with TestClient(app) as client:
        r_cmp = client.post(
            "/api/mcp-preview/call",
            json={"tool": "compare_provisions", "arguments": {"source": "IPC 302"}},
        )
        assert r_cmp.status_code == 200
        b_cmp = r_cmp.json()
        assert b_cmp["tool"] == "compare_provisions"
        assert b_cmp["is_error"] is False
        assert b_cmp["duration_ms"] >= 0.0
        assert "IPC" in b_cmp["summary"]
        assert isinstance(b_cmp["result"], dict)
        assert b_cmp["jsonrpc_request"]["method"] == "tools/call"

        r_st = client.post("/api/mcp-preview/call", json={"tool": "corpus_status", "arguments": {}})
        assert r_st.status_code == 200
        assert r_st.json()["is_error"] is False

        r_404 = client.post("/api/mcp-preview/call", json={"tool": "not_a_tool", "arguments": {}})
        assert r_404.status_code == 404
        assert r_404.json()["error"] == "unknown_tool"

        monkeypatch.setenv("NYAYA_COMMERCIAL_SAFE_ONLY", "1")
        get_settings.cache_clear()
        try:
            r_cs = client.post(
                "/api/mcp-preview/call",
                json={
                    "tool": "search_judgments",
                    "arguments": {"query": "privacy", "commercial_safe_only": False},
                },
            )
            assert r_cs.status_code == 200
            assert r_cs.json()["jsonrpc_request"]["params"]["arguments"]["commercial_safe_only"] is True
        finally:
            get_settings.cache_clear()


def test_audit_brief_50k_and_strips_corpus_tags() -> None:
    app, backend = _setup_app()
    # Add a non-commercial provision so we can verify 403 CommercialLicenseBlocked mapping on verify_quotes
    from datetime import date as Date

    nc_prov = SourceProvenance(
        source_id="nc-test",
        source_name="NC Test",
        source_url="https://example.invalid/nc",
        license_spdx="CC-BY-NC-4.0",
        commercial_safe=False,
        terms_status="non_commercial_only",
        as_of=Date(2026, 11, 22),
    )
    backend.aliases["ncact"] = "NCAct"
    backend.provisions["ncact-1:1"] = ProvisionRecord(
        doc_id="ncact-1:1",
        act_id="ncact-1",
        act="NCAct",
        act_full_name="Non Commercial Act",
        ref="1",
        ref_norm="1",
        title="Test",
        text="Non commercial provision text.",
        validity=StatutoryValidity(status="in_force"),
        provenance=nc_prov,
    )

    with TestClient(app) as client:
        brief = (
            "The petitioner relies on IPC s. 302 and IT Act s. 66A, "
            "as well as 2017 INSC 801 and AIR 1973 SC 9999. "
            + ("Background facts. " * 100)
        )
        assert len(brief) <= 50_000
        r = client.post(
            "/api/audit-brief",
            json={
                "text": brief,
                "verify_quotes": [{"citation": "IPC s. 302", "quote": "Whoever commits murder"}],
                "check_date": "2026-12-01",
            },
        )
        assert r.status_code == 200
        assert "<corpus_text" not in r.text
        assert "</corpus_text>" not in r.text
        body = r.json()
        assert body["duration_ms"] >= 0.0
        assert body["jsonrpc_request"]["params"]["name"] == "verify_citations"
        assert body["jsonrpc_response"]["result"]["isError"] is False
        statuses = {f["status"] for f in body["findings"]}
        assert "VERIFIED_REPEALED" in statuses
        assert "VERIFIED_STRUCK_DOWN_OR_READ_DOWN" in statuses
        assert "NOT_FOUND_IN_CORPUS" in statuses
        assert "QUOTE_VERIFIED" in statuses

        # Invalid check_date -> 400
        r_bad_date = client.post("/api/audit-brief", json={"text": "IPC s. 302", "check_date": "not-a-date"})
        assert r_bad_date.status_code == 400

        # Non-commercial provision under commercial_safe_only=True -> 403
        r_403 = client.post(
            "/api/audit-brief",
            json={
                "verify_quotes": [{"citation": "NCAct s. 1", "quote": "Non commercial"}],
                "commercial_safe_only": True,
            },
        )
        assert r_403.status_code == 403
        assert r_403.json()["error"] == "commercial_license_blocked"


def test_chat_routes_removed_404_and_openapi_updated() -> None:
    app, _ = _setup_app()
    with TestClient(app) as client:
        assert client.post("/chat/turn", json={"message": "hi"}).status_code == 404
        assert client.get("/chat/health").status_code == 404

        spec = client.get("/openapi.json").json()
        for path in ("/preview/health", "/preview/turn", "/api/mcp-preview/call", "/api/audit-brief"):
            assert path in spec["paths"]


def test_audit_brief_malformed_verify_quotes_returns_422_and_health_redacts_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = _setup_app()
    with TestClient(app) as client:
        for bad_item in (
            {"foo": "bar"},
            {"citation": "IPC s. 302"},
            {"citation": "", "quote": "Whoever"},
            {"citation": "IPC s. 302", "quote": "   "},
        ):
            r = client.post("/api/audit-brief", json={"verify_quotes": [bad_item]})
            assert r.status_code == 422
            assert r.json()["error"] == "validation_error"

    monkeypatch.setenv("NYAYA_PREVIEW_BASE_URL", "https://user:topsecret@proxy.example.com/v1?api_key=abc")
    reset_preview_settings_cache()
    try:
        with TestClient(app) as client:
            rh = client.get("/preview/health")
            assert rh.status_code == 200
            pb = rh.json()["provider_base_url"]
            assert "topsecret" not in pb
            assert "api_key=abc" not in pb
            assert pb == "https://***@proxy.example.com/v1"
    finally:
        reset_preview_settings_cache()

    monkeypatch.setenv("NYAYA_COMMERCIAL_SAFE_ONLY", "1")
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            r_cl = client.post(
                "/api/mcp-preview/call",
                json={"tool": "get_cause_list", "arguments": {"court": "SC", "commercial_safe_only": True}},
            )
            assert r_cl.status_code == 200
            assert r_cl.json()["is_error"] is False
    finally:
        get_settings.cache_clear()
