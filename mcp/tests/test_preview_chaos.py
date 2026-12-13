"""Chaos & resilience test suite for Nyaya preview LLM client, MCP bridge, agent, and /preview/turn."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from datetime import date as Date
from email.utils import format_datetime
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from nyaya import storage
from nyaya.mcp_app import create_mcp
from nyaya.models import JudgmentMeta
from nyaya.preview.agent import (
    TRUNCATION_NOTE,
    effective_tool_timeout_s,
    run_preview_turn,
)
from nyaya.preview.config import (
    HistoryTurn,
    PreviewSettings,
    PreviewTurnRequest,
    reset_preview_settings_cache,
)
from nyaya.preview.llm_client import (
    OpenAICompatClient,
    StreamChunkEvent,
    UpstreamStatusError,
    _parse_retry_after,
)
from nyaya.preview.mcp_bridge import (
    FastMCPBridge,
    _judgment_marker,
    build_grounded_corpus_fallback,
)
from nyaya.server import create_http_app
from tests.conftest import _build_rich_memory_backend

pytestmark = pytest.mark.integration


def _build_chaos_backend():
    backend = _build_rich_memory_backend()
    prov_safe = next(iter(backend.acts.values())).provenance
    puttaswamy = JudgmentMeta(
        case_id="sc:2017:puttaswamy",
        court_tier="supreme_court",
        court_code="SCI",
        court_name="Supreme Court of India",
        neutral_citation="2017 INSC 801",
        reporter_citations=["2017 INSC 801", "(2017) 10 SCC 1"],
        title="Justice K.S. Puttaswamy (Retd.) v. Union of India",
        decision_date=Date(2017, 8, 24),
        year=2017,
        bench_strength=9,
        snippet="Right to privacy is protected as an intrinsic part of Article 21.",
        has_lance_text=False,
        provenance=prov_safe,
    )
    backend.judgments[puttaswamy.case_id] = puttaswamy
    return backend


def _sse_bytes(chunks: list[dict[str, Any]]) -> bytes:
    lines = [f"data: {json.dumps(c)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def _tool_call_sse(calls: list[tuple[str, str, dict[str, Any]]]) -> bytes:
    tc_deltas = [
        {
            "index": idx,
            "id": tc_id,
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        for idx, (tc_id, name, args) in enumerate(calls)
    ]
    return _sse_bytes(
        [
            {"choices": [{"delta": {"tool_calls": tc_deltas}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        ]
    )


def _text_sse(text: str, *, finish_reason: str = "stop") -> bytes:
    return _sse_bytes(
        [
            {"choices": [{"delta": {"content": text}}]},
            {"choices": [{"delta": {}, "finish_reason": finish_reason}]},
        ]
    )


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        ev_type = "message"
        data_str = ""
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_type = line[6:].strip()
            elif line.startswith("data:"):
                data_str = line[5:].strip()
        if data_str:
            events.append((ev_type, json.loads(data_str)))
    return events


@pytest.mark.asyncio
async def test_chaos_01_screenshot_repro_3_parallel_tools_empty_leg2_recovers_via_testclient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 1: 3 parallel MCP tools succeed -> Leg 2 empty stream -> Stage 1 recovery succeeds."""
    backend = _build_chaos_backend()
    storage.set_backend(backend)
    app = create_http_app(backend=backend)

    monkeypatch.setenv("NYAYA_PREVIEW_API_KEY", "nvapi-test-key-1234567890")
    monkeypatch.setenv("NYAYA_PREVIEW_BASE_URL", "https://integrate.api.nvidia.com/v1")
    monkeypatch.setenv("NYAYA_PREVIEW_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b")
    monkeypatch.setenv("NYAYA_PREVIEW_SSE_KEEPALIVE_S", "0")
    reset_preview_settings_cache()

    seen_bodies: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        has_tools = bool(body.get("tools"))
        has_tool_msgs = any(m.get("role") == "tool" for m in body["messages"])

        # Leg 1: request 3 parallel MCP tools matching screenshot
        if len(seen_bodies) == 1:
            assert has_tools
            return httpx.Response(
                200,
                content=_tool_call_sse(
                    [
                        ("tc1", "get_judgment", {"identifier": "2017 INSC 801"}),
                        ("tc2", "get_judgment", {"identifier": "AIR 1973 SC 1461"}),
                        ("tc3", "search_judgments", {"query": "fundamental rights privacy"}),
                    ]
                ),
                headers={"content-type": "text/event-stream"},
            )

        # Leg 2 (all 3 OpenAICompatClient attempts: stream w/ extras, stream w/o extras, non-stream): empty!
        if has_tools and has_tool_msgs:
            if not body.get("stream", True):
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"role": "assistant", "content": ""}, "finish_reason": "stop"}]},
                    headers={"content-type": "application/json"},
                )
            return httpx.Response(
                200,
                content=_sse_bytes([{"choices": [{"delta": {}, "finish_reason": "stop"}]}]),
                headers={"content-type": "text/event-stream"},
            )

        # Agent Stage 1 Recovery (tools=[], compacted history/tool payloads): succeeds!
        assert "tools" not in body
        assert len(body["messages"]) <= 8  # old history dropped
        tool_chars = sum(len(m.get("content", "")) for m in body["messages"] if m.get("role") == "tool")
        assert tool_chars <= 10_000
        return httpx.Response(
            200,
            content=_text_sse(
                "## Fundamental Rights & Privacy\n\n"
                "Privacy is a fundamental right [[act: SC, ref: 2017 INSC 801]] and basic structure "
                "cannot be abrogated [[act: SC, ref: AIR 1973 SC 1461]]."
            ),
            headers={"content-type": "text/event-stream"},
        )

    import nyaya.preview.routes as preview_routes

    orig_factory = preview_routes._make_llm_client
    monkeypatch.setattr(
        preview_routes,
        "_make_llm_client",
        lambda s: OpenAICompatClient(
            s, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        ),
    )
    try:
        with TestClient(app) as client:
            r = client.post(
                "/preview/turn",
                json={
                    "message": "Compare Puttaswamy 2017 INSC 801 and Kesavananda Bharati AIR 1973 SC 1461",
                    "history": [
                        {"role": "user", "content": "Old question " * 100},
                        {"role": "assistant", "content": "Old answer " * 100},
                    ],
                },
            )
            assert r.status_code == 200
            parsed = _parse_sse_events(r.text)
            ev_types = [t for t, _ in parsed]
            assert ev_types.count("tool_result") == 3
            assert any(t == "status" and p.get("msg") == "retrying" for t, p in parsed)
            assert "error" not in ev_types
            cites = next(p["citations"] for t, p in parsed if t == "citations")
            assert {"act": "SC", "ref": "2017 INSC 801"} in cites
            assert {"act": "SC", "ref": "AIR 1973 SC 1461"} in cites
            assert ev_types[-1] == "done"
    finally:
        monkeypatch.setattr(preview_routes, "_make_llm_client", orig_factory)
        reset_preview_settings_cache()


@pytest.mark.asyncio
async def test_chaos_02_inline_sse_error_in_200_stream_recovers() -> None:
    """Scenario 2: Inline SSE {'error': ...} and {'object': 'error'} in HTTP 200 recover cleanly."""
    calls = {"n": 0}

    def _handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                200,
                content=_sse_bytes([{"error": {"message": "Upstream overloaded", "code": 503}}]),
                headers={"content-type": "text/event-stream"},
            )
        if calls["n"] == 2:
            return httpx.Response(
                200,
                content=_sse_bytes([{"object": "error", "message": "Temporary gateway glitch", "code": 502}]),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            content=_text_sse("Recovered after inline SSE errors."),
            headers={"content-type": "text/event-stream"},
        )

    settings = PreviewSettings(api_key="k", base_url="https://example.test/v1", turn_budget_s=60.0)
    client = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    res = await client.stream_completion(
        [{"role": "user", "content": "hi"}],
        None,
        remaining_budget_s=45.0,
        on_event=lambda _e: None,
    )
    assert calls["n"] == 3
    assert res.content == "Recovered after inline SSE errors."


@pytest.mark.asyncio
async def test_chaos_03_reasoning_only_empty_stream_retries_and_recovers() -> None:
    """Scenario 3: Reasoning-only empty stream (yielded_reasoning=True, yielded_tokens=False) retries."""
    calls = {"n": 0}

    def _handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                200,
                content=_sse_bytes(
                    [
                        {"choices": [{"delta": {"reasoning_content": "Thinking about IPC 302..."}}]},
                        {"choices": [{"delta": {}, "finish_reason": "length"}]},
                    ]
                ),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            content=_text_sse("IPC s. 302 prescribes punishment for murder."),
            headers={"content-type": "text/event-stream"},
        )

    settings = PreviewSettings(api_key="k", base_url="https://integrate.api.nvidia.com/v1")
    events: list[StreamChunkEvent] = []
    client = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    res = await client.stream_completion(
        [{"role": "user", "content": "IPC 302"}],
        None,
        remaining_budget_s=30.0,
        on_event=events.append,
    )
    assert calls["n"] == 2
    assert res.content == "IPC s. 302 prescribes punishment for murder."
    assert any(e.kind == "reasoning" for e in events)
    assert any(e.kind == "token" for e in events)


@pytest.mark.asyncio
async def test_chaos_04_stream_true_empty_falls_back_to_stream_false_json() -> None:
    """Scenario 4: stream=True empty on attempts 1 & 2 -> attempt 3 stream=False JSON succeeds."""
    bodies: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        bodies.append(body)
        if body.get("stream") is True:
            return httpx.Response(
                200,
                content=_sse_bytes([{"choices": [{"delta": {}, "finish_reason": "stop"}]}]),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "Non-streaming JSON answer."},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
            headers={"content-type": "application/json"},
        )

    settings = PreviewSettings(api_key="k", base_url="https://integrate.api.nvidia.com/v1")
    client = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    res = await client.stream_completion(
        [{"role": "user", "content": "IPC 302"}],
        None,
        remaining_budget_s=30.0,
        on_event=lambda _e: None,
    )
    assert len(bodies) == 3
    assert bodies[0]["stream"] is True and "stream_options" in bodies[0] and "chat_template_kwargs" in bodies[0]
    assert bodies[1]["stream"] is True and "stream_options" not in bodies[1] and "chat_template_kwargs" not in bodies[1]
    assert bodies[2]["stream"] is False
    assert res.content == "Non-streaming JSON answer."
    assert res.usage == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    assert res.finish_reason == "stop"


@pytest.mark.asyncio
async def test_chaos_05_context_length_400_after_parallel_tools_compacts_and_recovers() -> None:
    """Scenario 5: Context length 400 after parallel tools -> compacted context recovery succeeds."""
    backend = _build_chaos_backend()
    mcp = create_mcp(backend=backend)
    bridge = FastMCPBridge(mcp)
    calls: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(
                200,
                content=_tool_call_sse(
                    [
                        ("tc1", "get_provision", {"act": "IPC", "ref": "302"}),
                        ("tc2", "get_judgment", {"identifier": "2017 INSC 801"}),
                    ]
                ),
                headers={"content-type": "text/event-stream"},
            )
        if len(calls) == 2:
            return httpx.Response(
                400,
                json={"error": {"message": "This model's maximum context length is 8192 tokens. Please reduce the length."}},
            )
        assert "tools" not in body
        assert len(body["messages"]) <= 6  # old history dropped
        assert all("Prior turn " not in str(m.get("content", "")) for m in body["messages"])
        return httpx.Response(
            200,
            content=_text_sse("IPC s. 302 punishes murder [[act: IPC, ref: s. 302]]."),
            headers={"content-type": "text/event-stream"},
        )

    settings = PreviewSettings(api_key="k", base_url="https://example.test/v1", turn_budget_s=60.0)
    llm = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    req = PreviewTurnRequest(
        message="Explain IPC 302",
        history=[HistoryTurn(role="user", content="Prior turn " * 500)],
    )
    events = [ev async for ev in run_preview_turn(req, settings, bridge, llm, rid="c5")]
    assert any(e.get("type") == "status" and e.get("msg") == "retrying" for e in events)
    assert not any(e.get("type") == "error" for e in events)
    cites = next(e["citations"] for e in events if e["type"] == "citations")
    assert {"act": "IPC", "ref": "s. 302"} in cites
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_chaos_06_unsupported_stream_options_or_chat_template_kwargs_stripped() -> None:
    """Scenario 6: HTTP 400 mentioning stream_options / chat_template_kwargs strips vendor flags & succeeds."""
    bodies: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        bodies.append(body)
        if len(bodies) == 1:
            return httpx.Response(
                400,
                text='{"error": "Extra inputs are not permitted: stream_options, chat_template_kwargs"}',
            )
        assert "stream_options" not in body
        assert "chat_template_kwargs" not in body
        return httpx.Response(
            200,
            content=_text_sse("Stripped unsupported vendor flags cleanly."),
            headers={"content-type": "text/event-stream"},
        )

    settings = PreviewSettings(api_key="k", base_url="https://integrate.api.nvidia.com/v1")
    client = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    res = await client.stream_completion(
        [{"role": "user", "content": "hi"}],
        None,
        remaining_budget_s=30.0,
        on_event=lambda _e: None,
    )
    assert len(bodies) == 2
    assert res.content == "Stripped unsupported vendor flags cleanly."


@pytest.mark.asyncio
async def test_chaos_07_429_with_retry_after_backs_off_and_succeeds() -> None:
    """Scenario 7: 429 with Retry-After header backs off cleanly (capped) and succeeds."""
    calls = {"n": 0}

    def _handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="rate limited", headers={"Retry-After": "0.05"})
        return httpx.Response(
            200,
            content=_text_sse("Succeeded after 429 Retry-After."),
            headers={"content-type": "text/event-stream"},
        )

    settings = PreviewSettings(api_key="k", base_url="https://example.test/v1")
    client = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    res = await client.stream_completion(
        [{"role": "user", "content": "hi"}],
        None,
        remaining_budget_s=20.0,
        on_event=lambda _e: None,
    )
    assert calls["n"] == 2
    assert res.content == "Succeeded after 429 Retry-After."
    err = UpstreamStatusError(400, "maximum context length exceeded")
    assert err.is_context_length_error() is True


@pytest.mark.asyncio
async def test_chaos_08_one_slow_tool_times_out_while_sibling_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 8: One slow tool hits per-tool timeout in parallel batch -> sibling still synthesized."""
    backend = _build_chaos_backend()
    mcp = create_mcp(backend=backend)
    orig_call_tool = mcp.call_tool

    async def _slow_search(name: str, args: dict[str, Any], **kwargs: Any):
        if name == "search_statutes":
            await asyncio.sleep(1.2)
        return await orig_call_tool(name, args, **kwargs)

    monkeypatch.setattr(mcp, "call_tool", _slow_search)
    bridge = FastMCPBridge(mcp)

    turn = {"n": 0}

    def _handler(_request: httpx.Request) -> httpx.Response:
        turn["n"] += 1
        if turn["n"] == 1:
            return httpx.Response(
                200,
                content=_tool_call_sse(
                    [
                        ("tc_fast", "get_provision", {"act": "IPC", "ref": "302"}),
                        ("tc_slow", "search_statutes", {"query": "murder"}),
                    ]
                ),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            content=_text_sse("Punishment for murder is under [[act: IPC, ref: s. 302]]."),
            headers={"content-type": "text/event-stream"},
        )

    settings = PreviewSettings(
        api_key="k",
        base_url="https://example.test/v1",
        per_tool_timeout_s=0.45,
        turn_budget_s=60.0,
    )
    llm = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="Explain IPC 302"),
            settings,
            bridge,
            llm,
            rid="c8",
        )
    ]
    tool_results = [e for e in events if e["type"] == "tool_result"]
    assert len(tool_results) == 2
    slow_res = next(r for r in tool_results if r["name"] == "search_statutes")
    fast_res = next(r for r in tool_results if r["name"] == "get_provision")
    assert slow_res["is_error"] is True
    assert slow_res["raw_json"]["error"]["code"] == "tool_timeout"
    assert fast_res["is_error"] is False
    cites = next(e["citations"] for e in events if e["type"] == "citations")
    assert {"act": "IPC", "ref": "s. 302"} in cites
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_chaos_09_unknown_tool_call_self_corrects() -> None:
    """Scenario 9: Unknown/hallucinated tool call -> self-corrected cleanly on next round."""
    backend = _build_chaos_backend()
    bridge = FastMCPBridge(create_mcp(backend=backend))
    bodies: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content.decode("utf-8")))
        if len(bodies) == 1:
            return httpx.Response(
                200,
                content=_tool_call_sse([("tc_bad", "hallucinated_law_tool", {"q": "302"})]),
                headers={"content-type": "text/event-stream"},
            )
        if len(bodies) == 2:
            tool_err = next(m for m in bodies[1]["messages"] if m.get("role") == "tool")
            assert "unknown_tool" in tool_err["content"]
            return httpx.Response(
                200,
                content=_tool_call_sse([("tc_good", "get_provision", {"act": "IPC", "ref": "302"})]),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            content=_text_sse("IPC s. 302 prescribes death or life imprisonment [[act: IPC, ref: s. 302]]."),
            headers={"content-type": "text/event-stream"},
        )

    settings = PreviewSettings(api_key="k", base_url="https://example.test/v1", turn_budget_s=60.0)
    llm = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="Explain IPC 302"),
            settings,
            bridge,
            llm,
            rid="c9",
        )
    ]
    assert not any(e.get("type") == "error" for e in events)
    cites = next(e["citations"] for e in events if e["type"] == "citations")
    assert {"act": "IPC", "ref": "s. 302"} in cites
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_chaos_10_reflection_failure_preserves_leg2_answer() -> None:
    """Scenario 10: Reflection fails -> Leg-2 answer preserved cleanly."""
    backend = _build_chaos_backend()
    bridge = FastMCPBridge(create_mcp(backend=backend))
    turn = {"n": 0}

    def _handler(_request: httpx.Request) -> httpx.Response:
        turn["n"] += 1
        if turn["n"] == 1:
            return httpx.Response(
                200,
                content=_tool_call_sse([("tc1", "get_provision", {"act": "IPC", "ref": "302"})]),
                headers={"content-type": "text/event-stream"},
            )
        if turn["n"] == 2:
            # Uncited Leg 2 answer triggers reflection
            return httpx.Response(
                200,
                content=_text_sse("Murder is punishable with death or life imprisonment."),
                headers={"content-type": "text/event-stream"},
            )
        # Reflection fails with 503
        return httpx.Response(503, text="reflection upstream down")

    settings = PreviewSettings(api_key="k", base_url="https://example.test/v1", turn_budget_s=60.0)
    llm = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="Explain IPC 302"),
            settings,
            bridge,
            llm,
            rid="c10",
        )
    ]
    assert not any(e.get("type") == "error" for e in events)
    corr = next(e for e in events if e["type"] == "correction")
    assert "Murder is punishable with death or life imprisonment." in corr["content"]
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_chaos_11_midstream_drop_after_120_chars_preserves_partial_verified_answer() -> None:
    """Scenario 11: Mid-stream drop after >=120 chars -> partial verified answer preserved cleanly."""
    backend = _build_chaos_backend()
    bridge = FastMCPBridge(create_mcp(backend=backend))
    long_partial = (
        "## Punishment for Murder\n\n"
        "Under the Indian Penal Code, whoever commits murder shall be punished with death "
        "or imprisonment for life and fine [[act: IPC, ref: s. 302]]. "
        "Additionally, the Bharatiya Nyaya Sanhita continues this offence."
    )
    assert len(long_partial) >= 120
    turn = {"n": 0}

    class _DropAfter120(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield f"data: {json.dumps({'choices': [{'delta': {'content': long_partial}}]})}\n\n".encode()
            raise httpx.ReadError("upstream socket reset")

    async def _handler(_request: httpx.Request) -> httpx.Response:
        turn["n"] += 1
        if turn["n"] == 1:
            return httpx.Response(
                200,
                content=_tool_call_sse([("tc1", "get_provision", {"act": "IPC", "ref": "302"})]),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            stream=_DropAfter120(),
            headers={"content-type": "text/event-stream"},
        )

    settings = PreviewSettings(api_key="k", base_url="https://example.test/v1", turn_budget_s=60.0)
    llm = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="Explain IPC 302"),
            settings,
            bridge,
            llm,
            rid="c11",
        )
    ]
    assert not any(e.get("type") == "error" for e in events)
    corr = next(e for e in events if e["type"] == "correction")
    assert TRUNCATION_NOTE.strip() in corr["content"]
    assert "not legal advice" in corr["content"].lower()
    cites = next(e["citations"] for e in events if e["type"] == "citations")
    assert {"act": "IPC", "ref": "s. 302"} in cites
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_chaos_12_total_llm_outage_after_tools_delivers_grounded_corpus_fallback() -> None:
    """Scenario 12: Total LLM outage after tools succeeded -> deterministic grounded corpus summary."""
    backend = _build_chaos_backend()
    bridge = FastMCPBridge(create_mcp(backend=backend))
    turn = {"n": 0}

    def _handler(_request: httpx.Request) -> httpx.Response:
        turn["n"] += 1
        if turn["n"] == 1:
            return httpx.Response(
                200,
                content=_tool_call_sse(
                    [
                        ("tc1", "get_provision", {"act": "ITAct", "ref": "66A"}),
                        ("tc2", "get_judgment", {"identifier": "2017 INSC 801"}),
                    ]
                ),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(503, text="complete upstream outage")

    settings = PreviewSettings(api_key="k", base_url="https://example.test/v1", turn_budget_s=60.0)
    llm = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="Explain IT Act 66A and Puttaswamy"),
            settings,
            bridge,
            llm,
            rid="c12",
        )
    ]
    assert any(e.get("type") == "status" and e.get("msg") == "fallback" for e in events)
    assert not any(e.get("type") == "error" for e in events)
    corr = next(e for e in events if e["type"] == "correction")
    assert "<corpus_text" not in corr["content"].lower()
    assert "struck_down" in corr["content"]
    assert "Shreya Singhal" in corr["content"]
    assert "not legal advice" in corr["content"].lower()
    cites = next(e["citations"] for e in events if e["type"] == "citations")
    assert {"act": "ITAct", "ref": "66A"} in cites
    assert {"act": "SC", "ref": "2017 INSC 801"} in cites
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_chaos_13_total_llm_outage_before_any_tool_emits_graceful_error() -> None:
    """Scenario 13: Total LLM outage before any tool -> graceful final error after bounded retries."""
    backend = _build_chaos_backend()
    bridge = FastMCPBridge(create_mcp(backend=backend))
    calls = {"n": 0}

    def _handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, text="service unavailable")

    settings = PreviewSettings(api_key="k", base_url="https://example.test/v1", turn_budget_s=60.0)
    llm = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="Explain IPC 302"),
            settings,
            bridge,
            llm,
            rid="c13",
        )
    ]
    assert calls["n"] >= 3
    err = next(e for e in events if e["type"] == "error")
    assert err["message"] == "agent_error"
    assert err["rid"] == "c13"
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_chaos_reasoning_leak_restores_answer_like_suppressed_chunks() -> None:
    """Extra guard: suppressed reasoning-leak chunk that looks like a formatted answer is restored."""
    prefix = "Under IPC s. 302, whoever commits murder is punished with death or life imprisonment. " * 3
    answer_chunk = prefix + "## Key Provision\n\nMurder punishment [[act: IPC, ref: s. 302]]."
    assert len(prefix) >= 200

    def _handler(_request: httpx.Request) -> httpx.Response:
        sse = _sse_bytes(
            [
                {"choices": [{"delta": {"reasoning_content": prefix}}]},
                {"choices": [{"delta": {"content": answer_chunk}}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ]
        )
        return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

    settings = PreviewSettings(api_key="k", base_url="https://integrate.api.nvidia.com/v1")
    client = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    res = await client.stream_completion(
        [{"role": "user", "content": "IPC 302"}],
        None,
        remaining_budget_s=20.0,
        on_event=lambda _e: None,
    )
    assert "## Key Provision" in res.content
    assert "[[act: IPC, ref: s. 302]]" in res.content


@pytest.mark.asyncio
async def test_chaos_aggregate_context_budgeting_compacts_history_while_keeping_raw_payloads() -> None:
    """Aggregate tool chars and max_context_chars compact oldest history while raw_tool_payloads stays full."""
    backend = _build_chaos_backend()
    bridge = FastMCPBridge(create_mcp(backend=backend), max_tool_chars=16_000)
    seen_bodies: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            return httpx.Response(
                200,
                content=_tool_call_sse(
                    [
                        ("tc1", "get_provision", {"act": "IPC", "ref": "302"}),
                        ("tc2", "get_judgment", {"identifier": "2017 INSC 801"}),
                        ("tc3", "get_judgment", {"identifier": "AIR 1973 SC 1461"}),
                    ]
                ),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            content=_text_sse("Grounded under [[act: IPC, ref: s. 302]] and [[act: SC, ref: 2017 INSC 801]]."),
            headers={"content-type": "text/event-stream"},
        )

    settings = PreviewSettings(
        api_key="k",
        base_url="https://example.test/v1",
        max_total_tool_chars=9_000,
        max_context_chars=12_000,
        turn_budget_s=60.0,
    )
    llm = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    req = PreviewTurnRequest(
        message="Explain IPC 302 and Puttaswamy",
        history=[
            HistoryTurn(role="user", content="Very old history turn " * 400),
            HistoryTurn(role="assistant", content="Very old assistant reply " * 400),
        ],
    )
    events = [ev async for ev in run_preview_turn(req, settings, bridge, llm, rid="c_budget")]
    leg2_msgs = seen_bodies[1]["messages"]
    assert all("Very old history turn" not in str(m.get("content", "")) for m in leg2_msgs)
    cites = next(e["citations"] for e in events if e["type"] == "citations")
    assert {"act": "IPC", "ref": "s. 302"} in cites
    assert {"act": "SC", "ref": "2017 INSC 801"} in cites
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_regression_verbatim_reasoning_leak_not_restored_triggers_retry() -> None:
    """Pure long reasoning_content (>=200 chars) without answer tokens must NOT be restored as the answer."""
    backend = _build_chaos_backend()
    bridge = FastMCPBridge(create_mcp(backend=backend))
    turn = {"n": 0}
    thinking_monologue = "Let me carefully review the sections and plan my legal explanation step by step. " * 4
    assert len(thinking_monologue) >= 200

    async def _handler(_request: httpx.Request) -> httpx.Response:
        turn["n"] += 1
        if turn["n"] == 1:
            return httpx.Response(
                200,
                content=_tool_call_sse([("tc1", "get_provision", {"act": "IPC", "ref": "302"})]),
                headers={"content-type": "text/event-stream"},
            )
        if turn["n"] == 2:
            return httpx.Response(
                200,
                content=_sse_bytes(
                    [
                        {"choices": [{"delta": {"reasoning_content": thinking_monologue}}]},
                        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                    ]
                ),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            content=_text_sse(
                "## Murder Punishment\n\nSection 302 prescribes death or life imprisonment [[act: IPC, ref: s. 302]]."
            ),
            headers={"content-type": "text/event-stream"},
        )

    settings = PreviewSettings(api_key="k", base_url="https://example.test/v1", turn_budget_s=60.0)
    llm = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="Explain IPC 302"),
            settings,
            bridge,
            llm,
            rid="reg_reasoning",
        )
    ]
    assert turn["n"] >= 3
    assert not any(e.get("type") == "error" for e in events)
    emitted_text = "".join(e.get("content", "") for e in events if e.get("type") in ("token", "correction"))
    assert "plan my legal explanation step by step" not in emitted_text
    assert "[[act: IPC, ref: s. 302]]" in emitted_text
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_regression_short_partial_token_identical_recovery_emits_correction() -> None:
    """When Leg 2 emits <120 chars before dropping and recovery returns text, emit unconditional correction."""
    backend = _build_chaos_backend()
    bridge = FastMCPBridge(create_mcp(backend=backend))
    turn = {"n": 0}
    short_partial = "Murder under IPC s. 302 is punishable"
    assert len(short_partial) < 120

    class _DropAfterShort(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield f"data: {json.dumps({'choices': [{'delta': {'content': short_partial}}]})}\n\n".encode()
            raise httpx.ReadError("upstream socket dropped")

    async def _handler(_request: httpx.Request) -> httpx.Response:
        turn["n"] += 1
        if turn["n"] == 1:
            return httpx.Response(
                200,
                content=_tool_call_sse([("tc1", "get_provision", {"act": "IPC", "ref": "302"})]),
                headers={"content-type": "text/event-stream"},
            )
        if turn["n"] == 2:
            return httpx.Response(200, stream=_DropAfterShort(), headers={"content-type": "text/event-stream"})
        return httpx.Response(
            200,
            content=_text_sse(
                "Murder under IPC s. 302 is punishable with death or imprisonment for life [[act: IPC, ref: s. 302]]."
            ),
            headers={"content-type": "text/event-stream"},
        )

    settings = PreviewSettings(api_key="k", base_url="https://example.test/v1", turn_budget_s=60.0)
    llm = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="Explain IPC 302"),
            settings,
            bridge,
            llm,
            rid="reg_short_corr",
        )
    ]
    corr = next((e for e in events if e.get("type") == "correction"), None)
    assert corr is not None
    assert corr["content"].startswith("Murder under IPC s. 302 is punishable with death")
    assert events[-1] == {"type": "done"}


def test_regression_parse_retry_after_http_date() -> None:
    """_parse_retry_after parses HTTP-date strings, numeric floats, and rejects garbage."""
    future_date = format_datetime(datetime.now(UTC) + timedelta(seconds=2), usegmt=True)
    parsed = _parse_retry_after(future_date)
    assert parsed is not None
    assert 0.0 < parsed <= 3.5

    past_date = format_datetime(datetime.now(UTC) - timedelta(seconds=10), usegmt=True)
    assert _parse_retry_after(past_date) == 0.0
    assert _parse_retry_after("1.5") == 1.5
    assert _parse_retry_after("not-a-date") is None


def test_regression_judgment_marker_skips_square_brackets_and_fallback_respects_budget() -> None:
    """_judgment_marker skips square-bracket citations and fallback respects max_total_chars."""
    from nyaya.preview.mcp_bridge import ToolCallRecord

    assert (
        _judgment_marker(
            {"court_code": "SCI", "reporter_citations": ["[2020] 1 SCR 100", "2017 INSC 801"]}
        )
        == "[[act: SC, ref: 2017 INSC 801]]"
    )
    assert _judgment_marker({"court_code": "SCI", "reporter_citations": ["[2020] 1 SCR 100"]}) == ""

    huge_rows = [
        ToolCallRecord(
            id=f"tc_{i}",
            name="get_provision",
            args={"act": "IPC", "ref": str(i)},
            raw_json={"act": "IPC", "section": f"s. {i}", "title": "Offence", "text": "Long statutory body " * 40},
            raw_text="",
            model_text="",
            summary="Long statutory body " * 20,
            is_error=False,
            duration_ms=1.0,
            jsonrpc_request={},
            jsonrpc_response={},
        )
        for i in range(1, 15)
    ]
    capped = build_grounded_corpus_fallback(huge_rows, "Explain IPC provisions", max_total_chars=1200)
    assert "Additional retrieved records omitted for brevity." in capped
    assert "s. 14" not in capped
    assert "IPC" in capped
    assert len(capped) < 1600


@pytest.mark.asyncio
async def test_regression_call_tool_logged_zero_timeout_fails_immediately() -> None:
    """timeout_s <= 0 must raise TimeoutError inside call_tool_logged rather than running unbounded."""
    backend = _build_chaos_backend()
    bridge = FastMCPBridge(create_mcp(backend=backend))
    rec = await bridge.call_tool_logged("tc_zero", "get_provision", {"act": "IPC", "ref": "302"}, timeout_s=0.0)
    assert rec.is_error is True
    assert rec.raw_json["error"]["code"] == "tool_timeout"


def test_effective_tool_timeout_defaults_scaling_and_turn_cap() -> None:
    """effective_tool_timeout_s scales PDF/audit tools and respects remaining turn budget."""
    defaults = PreviewSettings()
    assert defaults.turn_budget_s == 120.0
    assert defaults.per_tool_timeout_s == 45.0
    assert effective_tool_timeout_s("search_statutes", defaults, 120.0) == 45.0
    assert effective_tool_timeout_s("get_judgment", defaults, 120.0) == 75.0
    assert effective_tool_timeout_s("get_judgments_batch", defaults, 120.0) == 75.0
    assert effective_tool_timeout_s("verify_citations", defaults, 120.0) == 60.0

    # Proportional scaling when per_tool_timeout_s is lowered (e.g. 0.15s in chaos tests)
    scaled = PreviewSettings(per_tool_timeout_s=0.15)
    assert effective_tool_timeout_s("search_statutes", scaled, 60.0) == 0.1
    assert effective_tool_timeout_s("get_judgment", scaled, 60.0) == 0.2
    assert effective_tool_timeout_s("verify_citations", scaled, 60.0) == 0.2

    # Tight turn-budget cap: reserve 25s for synthesis (floor 5s), or exact remainder when <5s
    assert effective_tool_timeout_s("get_judgment", defaults, 40.0) == 15.0
    assert effective_tool_timeout_s("get_judgment", defaults, 27.0) == 5.0
    assert effective_tool_timeout_s("search_statutes", defaults, 3.0) == 3.0


@pytest.mark.asyncio
async def test_chaos_progressive_tool_result_streaming_and_order_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fast tool_result yields before slow sibling finishes; model_messages preserves valid_calls order."""
    backend = _build_chaos_backend()
    mcp = create_mcp(backend=backend)
    orig_call_tool = mcp.call_tool
    allow_slow_finish = asyncio.Event()
    slow_started = asyncio.Event()

    async def _gated_call(name: str, args: dict[str, Any], **kwargs: Any):
        if name == "search_statutes":
            slow_started.set()
            await asyncio.wait_for(allow_slow_finish.wait(), timeout=5.0)
        return await orig_call_tool(name, args, **kwargs)

    monkeypatch.setattr(mcp, "call_tool", _gated_call)
    bridge = FastMCPBridge(mcp)

    seen_bodies: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            return httpx.Response(
                200,
                content=_tool_call_sse(
                    [
                        ("tc_slow", "search_statutes", {"query": "murder"}),
                        ("tc_fast", "get_provision", {"act": "IPC", "ref": "302"}),
                    ]
                ),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            content=_text_sse("IPC s. 302 punishes murder [[act: IPC, ref: s. 302]]."),
            headers={"content-type": "text/event-stream"},
        )

    settings = PreviewSettings(api_key="k", base_url="https://example.test/v1", turn_budget_s=60.0)
    llm = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    events: list[dict[str, Any]] = []
    async for ev in run_preview_turn(
        PreviewTurnRequest(message="Explain IPC 302"),
        settings,
        bridge,
        llm,
        rid="c_stream",
    ):
        events.append(ev)
        if ev["type"] == "tool_result" and ev["id"] == "tc_fast":
            assert slow_started.is_set()
            assert not allow_slow_finish.is_set()
            allow_slow_finish.set()

    tool_results = [e for e in events if e["type"] == "tool_result"]
    assert [r["id"] for r in tool_results] == ["tc_fast", "tc_slow"]
    leg2_tool_msgs = [m for m in seen_bodies[1]["messages"] if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in leg2_tool_msgs] == ["tc_slow", "tc_fast"]
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_chaos_progressive_tool_streaming_cancels_pending_tasks_on_early_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing the preview generator early cancels any still-pending tool tasks cleanly."""
    backend = _build_chaos_backend()
    mcp = create_mcp(backend=backend)
    orig_call_tool = mcp.call_tool
    slow_cancelled = asyncio.Event()

    async def _cancellable_slow(name: str, args: dict[str, Any], **kwargs: Any):
        if name == "search_statutes":
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                slow_cancelled.set()
                raise
        return await orig_call_tool(name, args, **kwargs)

    monkeypatch.setattr(mcp, "call_tool", _cancellable_slow)
    bridge = FastMCPBridge(mcp)

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_tool_call_sse(
                [
                    ("tc_slow", "search_statutes", {"query": "murder"}),
                    ("tc_fast", "get_provision", {"act": "IPC", "ref": "302"}),
                ]
            ),
            headers={"content-type": "text/event-stream"},
        )

    settings = PreviewSettings(api_key="k", base_url="https://example.test/v1", turn_budget_s=60.0)
    llm = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    gen = run_preview_turn(
        PreviewTurnRequest(message="Explain IPC 302"),
        settings,
        bridge,
        llm,
        rid="c_cancel",
    )
    try:
        async for ev in gen:
            if ev["type"] == "tool_result" and ev["id"] == "tc_fast":
                break
    finally:
        await gen.aclose()

    assert slow_cancelled.is_set()
