"""Tests for nyaya.preview.agent: dual-buffer grounding, parallel tool dispatch, reflection, and errors."""

from __future__ import annotations

import json
from typing import Any

import pytest


@pytest.fixture
def mini_mcp():
    from nyaya.mcp_app import create_mcp
    from tests.test_tools_contract import _build_rich_memory_backend

    return create_mcp(backend=_build_rich_memory_backend())


class _ScriptedLLM:
    def __init__(self, turns: list[Any]) -> None:
        self._turns = list(turns)
        self.calls: list[list[dict[str, Any]]] = []

    async def stream_completion(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        *,
        remaining_budget_s: float,
        on_event: Any,
    ) -> Any:
        from nyaya.preview.llm_client import StreamChunkEvent

        self.calls.append(messages)
        spec = self._turns.pop(0)
        if callable(spec):
            spec = spec(messages, tools, remaining_budget_s)
        if isinstance(spec, Exception):
            raise spec
        if spec.content and not spec.tool_calls:
            on_event(StreamChunkEvent(kind="token", text=spec.content))
        return spec


@pytest.mark.asyncio
async def test_agent_dual_buffer_grounds_citation_past_16k_and_emits_raw_json(
    mini_mcp, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nyaya.preview.agent import run_preview_turn
    from nyaya.preview.config import PreviewSettings, PreviewTurnRequest
    from nyaya.preview.llm_client import StreamTurnResult
    from nyaya.preview.mcp_bridge import FastMCPBridge

    bridge = FastMCPBridge(mini_mcp, max_tool_chars=16_000)

    # Inject a huge payload (>16k chars) where IPC s. 302 sits near the end (hit 25)
    # so prune_for_model drops it from model context, while raw_tool_payloads keeps it!
    huge_hits = [
        {
            "act": "BNS",
            "ref": f"s. {i + 1}",
            "title": f"Section {i + 1}",
            "snippet": f'<corpus_text doc_id="bns:{i}">' + ("padding text " * 60) + "</corpus_text>",
        }
        for i in range(25)
    ]
    huge_hits.append(
        {
            "act": "IPC",
            "ref": "s. 302",
            "title": "Punishment for murder",
            "snippet": '<corpus_text doc_id="ipc:302">Whoever commits murder shall be punished.</corpus_text>',
        }
    )
    huge_payload = {"total": 26, "returned": 26, "results": huge_hits}
    assert len(json.dumps(huge_payload)) > 16_000

    orig_call = bridge.call_tool_logged

    async def _mock_call(tc_id, name, args, **kwargs):
        rec = await orig_call(tc_id, name, args, **kwargs)
        from dataclasses import replace

        from nyaya.preview.mcp_bridge import prune_for_model, wrap_corpus_for_model

        raw_text = json.dumps(huge_payload)
        return replace(
            rec,
            raw_json=huge_payload,
            raw_text=raw_text,
            model_text=wrap_corpus_for_model(prune_for_model(raw_text, name, max_chars=16_000)),
        )

    monkeypatch.setattr(bridge, "call_tool_logged", _mock_call)

    fake_llm = _ScriptedLLM(
        [
            StreamTurnResult(
                content="Searching statutes.",
                tool_calls=[{"id": "tc1", "name": "search_statutes", "args": {"query": "murder"}}],
                invalid_tool_calls=[],
                chunks=1,
            ),
            StreamTurnResult(
                content="Murder is punished under [[act: IPC, ref: s. 302]].",
                tool_calls=[],
                invalid_tool_calls=[],
                chunks=1,
            ),
        ]
    )

    settings = PreviewSettings(api_key="k", turn_budget_s=90.0)
    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="Explain punishment for murder under IPC 302"),
            settings,
            bridge,
            fake_llm,
            rid="r1",
        )
    ]
    tr = next(e for e in events if e["type"] == "tool_result")
    assert tr["duration_ms"] >= 0
    assert isinstance(tr["raw_json"], dict)
    assert tr["jsonrpc_request"]["method"] == "tools/call"
    assert tr["jsonrpc_response"]["result"]["isError"] is False

    cites_ev = next(e for e in events if e["type"] == "citations")
    assert {"act": "IPC", "ref": "s. 302"} in cites_ev["citations"]
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_agent_empty_stream_raises_empty_response_error_event(mini_mcp) -> None:
    from nyaya.preview.agent import run_preview_turn
    from nyaya.preview.config import PreviewSettings, PreviewTurnRequest
    from nyaya.preview.llm_client import StreamTurnResult
    from nyaya.preview.mcp_bridge import FastMCPBridge

    empty_llm = _ScriptedLLM(
        [
            StreamTurnResult(content="", tool_calls=[], invalid_tool_calls=[], chunks=0),
            StreamTurnResult(content="", tool_calls=[], invalid_tool_calls=[], chunks=0),
            StreamTurnResult(content="", tool_calls=[], invalid_tool_calls=[], chunks=0),
        ]
    )
    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="Explain IPC section 420"),
            PreviewSettings(api_key="k"),
            FastMCPBridge(mini_mcp),
            empty_llm,
            rid="r2",
        )
    ]
    assert len(empty_llm.calls) == 3
    assert sum(1 for e in events if e.get("type") == "status" and e.get("msg") == "retrying") == 2
    err = next(e for e in events if e["type"] == "error")
    assert err["message"] == "empty_response"
    assert err["rid"] == "r2"
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_agent_reflection_triggers_once_when_uncited_and_budget_allows(mini_mcp) -> None:
    from nyaya.preview.agent import run_preview_turn
    from nyaya.preview.config import PreviewSettings, PreviewTurnRequest
    from nyaya.preview.llm_client import StreamTurnResult
    from nyaya.preview.mcp_bridge import FastMCPBridge

    reflect_llm = _ScriptedLLM(
        [
            # Leg 1: tool call
            StreamTurnResult(
                content="",
                tool_calls=[{"id": "tc1", "name": "search_statutes", "args": {"query": "murder"}}],
                invalid_tool_calls=[],
                chunks=1,
            ),
            # Leg 2: uncited answer -> triggers reflection!
            StreamTurnResult(
                content="Murder is an offence.",
                tool_calls=[],
                invalid_tool_calls=[],
                chunks=1,
            ),
            # Reflection Leg 3: second tool call
            StreamTurnResult(
                content="",
                tool_calls=[{"id": "tc2", "name": "get_provision", "args": {"act": "IPC", "ref": "302"}}],
                invalid_tool_calls=[],
                chunks=1,
            ),
            # Leg 4: cited answer
            StreamTurnResult(
                content="Murder is covered by [[act: IPC, ref: s. 302]].",
                tool_calls=[],
                invalid_tool_calls=[],
                chunks=1,
            ),
        ]
    )

    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="What is IPC section 302?"),
            PreviewSettings(api_key="k", turn_budget_s=90.0),
            FastMCPBridge(mini_mcp),
            reflect_llm,
            rid="r3",
        )
    ]
    assert sum(1 for e in events if e["type"] == "tool_start") == 2
    # Leg 2 streamed live tokens, while reflection Leg 4 did NOT emit duplicate/concatenated tokens.
    token_texts = [e["content"] for e in events if e["type"] == "token"]
    assert token_texts == ["Murder is an offence."]
    corr = [e for e in events if e["type"] == "correction"]
    assert len(corr) == 1
    assert "Murder is covered by [[act: IPC, ref: s. 302]]." in corr[0]["content"]
    cites = next(e for e in events if e["type"] == "citations")
    assert {"act": "IPC", "ref": "s. 302"} in cites["citations"]
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_agent_reflection_always_emits_correction_even_when_unchanged(mini_mcp) -> None:
    from nyaya.preview.agent import DISCLAIMER, run_preview_turn
    from nyaya.preview.config import PreviewSettings, PreviewTurnRequest
    from nyaya.preview.llm_client import StreamTurnResult
    from nyaya.preview.mcp_bridge import FastMCPBridge

    unchanged_reflection = f"No exact citation found.\n\n*{DISCLAIMER}*"
    reflect_llm = _ScriptedLLM(
        [
            StreamTurnResult(
                content="",
                tool_calls=[{"id": "tc1", "name": "search_statutes", "args": {"query": "murder"}}],
                invalid_tool_calls=[],
                chunks=1,
            ),
            StreamTurnResult(content="Initial uncited draft.", tool_calls=[], invalid_tool_calls=[], chunks=1),
            StreamTurnResult(
                content=unchanged_reflection,
                tool_calls=[],
                invalid_tool_calls=[],
                chunks=1,
            ),
        ]
    )
    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="What is IPC section 302?"),
            PreviewSettings(api_key="k", turn_budget_s=90.0),
            FastMCPBridge(mini_mcp),
            reflect_llm,
            rid="r_refl_same",
        )
    ]
    assert [e["content"] for e in events if e["type"] == "token"] == ["Initial uncited draft."]
    corr = [e for e in events if e["type"] == "correction"]
    assert len(corr) == 1
    assert corr[0]["content"].startswith(unchanged_reflection)
    assert "verify the information independently" in corr[0]["content"]


@pytest.mark.asyncio
async def test_agent_handles_mixed_valid_and_invalid_tool_calls_and_scrubs_errors(mini_mcp) -> None:
    import httpx

    from nyaya.preview.agent import run_preview_turn
    from nyaya.preview.config import PreviewSettings, PreviewTurnRequest
    from nyaya.preview.llm_client import StreamTurnResult
    from nyaya.preview.mcp_bridge import FastMCPBridge

    mixed_llm = _ScriptedLLM(
        [
            StreamTurnResult(
                content="",
                tool_calls=[{"id": "tc_ok", "name": "get_provision", "args": {"act": "IPC", "ref": "302"}}],
                invalid_tool_calls=[
                    {
                        "id": "tc_bad",
                        "name": "search_statutes",
                        "raw_args": "{bad json",
                        "error": "Expecting property name",
                    }
                ],
                chunks=1,
            ),
            StreamTurnResult(
                content="IPC s. 302 punishes murder [[act: IPC, ref: s. 302]].",
                tool_calls=[],
                invalid_tool_calls=[],
                chunks=1,
            ),
        ]
    )
    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="Explain IPC 302"),
            PreviewSettings(api_key="k"),
            FastMCPBridge(mini_mcp),
            mixed_llm,
            rid="r_mixed",
        )
    ]
    second_call_msgs = mixed_llm.calls[1]
    tool_msgs = [m for m in second_call_msgs if m.get("role") == "tool"]
    assert {m["tool_call_id"] for m in tool_msgs} == {"tc_ok", "tc_bad"}
    bad_msg = next(m for m in tool_msgs if m["tool_call_id"] == "tc_bad")
    assert "invalid_tool_arguments" in bad_msg["content"]
    assert events[-1] == {"type": "done"}

    secret_err = httpx.ConnectError("Failed connecting to https://user:supersecret@api.example.com/v1?api_key=xyz")
    secret_llm = _ScriptedLLM([secret_err, secret_err, secret_err])
    err_events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="Explain IPC 302"),
            PreviewSettings(api_key="k"),
            FastMCPBridge(mini_mcp),
            secret_llm,
            rid="r_secret",
        )
    ]
    assert len(secret_llm.calls) == 3
    err = next(e for e in err_events if e["type"] == "error")
    assert "supersecret" not in err["detail"]
    assert "api_key=xyz" not in err["detail"]
    assert "***@api.example.com" in err["detail"]


@pytest.mark.asyncio
async def test_agent_tier1_greeting_fast_path_skips_llm(mini_mcp) -> None:
    from nyaya.preview.agent import run_preview_turn
    from nyaya.preview.config import PreviewSettings, PreviewTurnRequest
    from nyaya.preview.mcp_bridge import FastMCPBridge

    class _ExplodingLLM:
        async def stream_completion(self, *args, **kwargs):  # pragma: no cover
            raise AssertionError("LLM should not be called on Tier-1 greeting")

    events = [
        ev
        async for ev in run_preview_turn(
            PreviewTurnRequest(message="hello!"),
            PreviewSettings(api_key="k"),
            FastMCPBridge(mini_mcp),
            _ExplodingLLM(),
            rid="r4",
        )
    ]
    assert any(e["type"] == "token" and "Nyaya" in e["content"] for e in events)
    assert events[-1] == {"type": "done"}
