"""Tests for nyaya.preview.llm_client: ToolCallAccumulator and OpenAICompatClient."""

from __future__ import annotations

import asyncio

import httpx
import pytest


@pytest.mark.asyncio
async def test_tool_call_accumulator_merges_parallel_split_chunks() -> None:
    from nyaya.preview.llm_client import ToolCallAccumulator

    acc = ToolCallAccumulator()
    acc.feed([{"index": 0, "id": "c0", "function": {"name": "compare_provisions", "arguments": '{"sou'}}])
    acc.feed([{"index": 1, "id": "c1", "function": {"name": "search_judgments", "arguments": '{"query":'}}])
    acc.feed([{"index": 0, "function": {"arguments": 'rce": "IPC s. 420"}'}}])
    acc.feed([{"index": 1, "function": {"arguments": ' "65B(4)"}'}}])
    acc.feed([{"index": 2, "id": "c2", "function": {"name": "get_provision", "arguments": "{bad json"}}])
    calls, invalid = acc.finalize()
    assert calls == [
        {"id": "c0", "name": "compare_provisions", "args": {"source": "IPC s. 420"}},
        {"id": "c1", "name": "search_judgments", "args": {"query": "65B(4)"}},
    ]
    assert len(invalid) == 1
    assert invalid[0]["name"] == "get_provision"


@pytest.mark.asyncio
async def test_openai_client_respects_remaining_budget_and_no_midstream_retry() -> None:
    from nyaya.preview.config import PreviewSettings
    from nyaya.preview.llm_client import OpenAICompatClient, UpstreamStatusError

    settings = PreviewSettings(
        api_key="test-key",
        base_url="https://example.test/v1",
        model="test-model",
        timeout_s=5.0,
        turn_budget_s=90.0,
    )
    attempts = {"n": 0}

    def _retry_once_handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(503, text="overloaded")
        sse = (
            'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})

    client = OpenAICompatClient(
        settings,
        client=httpx.AsyncClient(transport=httpx.MockTransport(_retry_once_handler)),
    )
    res = await client.stream_completion(
        [{"role": "user", "content": "hi"}],
        None,
        remaining_budget_s=30.0,
        on_event=lambda _ev: None,
    )
    assert attempts["n"] == 2
    assert res.content == "hello"

    # Mid-stream error after a chunk is yielded must NOT retry
    mid_attempts = {"n": 0}

    class _MidFailStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
            raise httpx.ReadError("connection reset")

    async def _midstream_fail(_request: httpx.Request) -> httpx.Response:
        mid_attempts["n"] += 1
        return httpx.Response(200, stream=_MidFailStream(), headers={"content-type": "text/event-stream"})

    mid_client = OpenAICompatClient(
        settings,
        client=httpx.AsyncClient(transport=httpx.MockTransport(_midstream_fail)),
    )
    with pytest.raises(httpx.TransportError):
        await mid_client.stream_completion(
            [{"role": "user", "content": "hi"}],
            None,
            remaining_budget_s=40.0,
            on_event=lambda _ev: None,
        )
    assert mid_attempts["n"] == 1

    # 429 exhausted after 3 bounded attempts maps to UpstreamStatusError(code="upstream_rate_limit")
    rl_attempts = {"n": 0}

    def _always_429(_request: httpx.Request) -> httpx.Response:
        rl_attempts["n"] += 1
        return httpx.Response(429, text="rate limited", headers={"Retry-After": "0.05"})

    rl_client = OpenAICompatClient(
        settings,
        client=httpx.AsyncClient(transport=httpx.MockTransport(_always_429)),
    )
    with pytest.raises(UpstreamStatusError) as exc_info:
        await rl_client.stream_completion(
            [{"role": "user", "content": "hi"}],
            None,
            remaining_budget_s=10.0,
            on_event=lambda _ev: None,
        )
    assert exc_info.value.code == "upstream_rate_limit"
    assert rl_attempts["n"] == 3

    # Hung stream respects remaining_budget_s
    async def _slow_hang(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1.0)
        return httpx.Response(200, content=b"data: [DONE]\n\n")

    hung_client = OpenAICompatClient(
        settings,
        client=httpx.AsyncClient(transport=httpx.MockTransport(_slow_hang)),
    )
    with pytest.raises(TimeoutError):
        await hung_client.stream_completion(
            [{"role": "user", "content": "hi"}],
            None,
            remaining_budget_s=0.05,
            on_event=lambda _ev: None,
        )


def test_provider_extra_body_isolates_nvidia_thinking_flag() -> None:
    from nyaya.preview.config import PreviewSettings
    from nyaya.preview.llm_client import provider_extra_body

    nv = PreviewSettings(api_key="k", base_url="https://integrate.api.nvidia.com/v1", thinking=False)
    assert provider_extra_body(nv) == {"chat_template_kwargs": {"enable_thinking": False}}

    oai = PreviewSettings(api_key="k", base_url="https://api.openai.com/v1", thinking=False)
    assert provider_extra_body(oai) == {}


@pytest.mark.asyncio
async def test_reasoning_leak_content_is_routed_to_reasoning_events() -> None:
    from nyaya.preview.config import PreviewSettings
    from nyaya.preview.llm_client import OpenAICompatClient, StreamChunkEvent

    reasoning_block = "Let me check IPC 302 carefully. " * 10
    assert len(reasoning_block) >= 200
    import json

    sse = (
        f"data: {json.dumps({'choices': [{'delta': {'reasoning_content': reasoning_block}}]})}\n\n"
        f"data: {json.dumps({'choices': [{'delta': {'content': reasoning_block}}]})}\n\n"
        f"data: {json.dumps({'choices': [{'delta': {'content': 'Actual answer.'}}]})}\n\n"
        "data: [DONE]\n\n"
    )

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})

    settings = PreviewSettings(api_key="k", base_url="https://integrate.api.nvidia.com/v1")
    client = OpenAICompatClient(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    events: list[StreamChunkEvent] = []
    res = await client.stream_completion(
        [{"role": "user", "content": "hi"}],
        None,
        remaining_budget_s=30.0,
        on_event=events.append,
    )
    assert res.content == "Actual answer."
    assert sum(1 for e in events if e.kind == "reasoning") == 2
    assert [e.text for e in events if e.kind == "token"] == ["Actual answer."]


def test_tool_call_accumulator_edge_cases() -> None:
    from nyaya.preview.llm_client import ToolCallAccumulator

    acc = ToolCallAccumulator()
    # Reject bool and negative index
    acc.feed([{"index": True, "id": "bad_bool", "function": {"name": "search_statutes", "arguments": "{}"}}])
    acc.feed([{"index": -1, "id": "bad_neg", "function": {"name": "search_statutes", "arguments": "{}"}}])
    # Disambiguate missing-index chunks by distinct id, preserve repeated identical names,
    # and attach id-less continuation chunks to the active missing-index call.
    acc.feed([{"id": "call_a", "function": {"name": "search_statutes", "arguments": '{"query":'}}])
    acc.feed([{"id": "call_a", "function": {"name": "search_statutes", "arguments": ' "murder"}'}}])
    acc.feed([{"id": "call_b", "function": {"name": "get_provision", "arguments": '{"act": "IPC", '}}])
    acc.feed([{"function": {"name": "get_provision", "arguments": '"ref": "302"}'}}])
    calls, invalid = acc.finalize()
    assert invalid == []
    assert calls == [
        {"id": "call_a", "name": "search_statutes", "args": {"query": "murder"}},
        {"id": "call_b", "name": "get_provision", "args": {"act": "IPC", "ref": "302"}},
    ]
