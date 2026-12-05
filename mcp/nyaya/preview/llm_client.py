"""Model-agnostic async SSE client for OpenAI-compatible /chat/completions APIs."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from .config import PreviewSettings, is_nvidia_provider, scrub_url_secrets

log = logging.getLogger("nyaya.preview.llm")

REASONING_LEAK_MIN_CHARS = 200
MIN_RETRY_REMAINING_BUDGET_S = 20.0


class UpstreamStatusError(RuntimeError):
    """Error raised when the upstream LLM returns a non-2xx HTTP status."""

    def __init__(self, status_code: int, detail: str = "") -> None:
        self.status_code = status_code
        self.code = "upstream_rate_limit" if status_code == 429 else "agent_error"
        self.detail = scrub_url_secrets(detail) if detail else f"Upstream LLM HTTP {status_code}"
        super().__init__(self.detail)


@dataclass(frozen=True)
class StreamChunkEvent:
    """Normalized incremental chunk emitted during an LLM completion stream."""

    kind: Literal["token", "reasoning", "usage"]
    text: str = ""
    usage: dict[str, int] | None = None


@dataclass
class StreamTurnResult:
    """Final accumulated outcome of one streaming LLM call."""

    content: str
    tool_calls: list[dict[str, Any]]
    invalid_tool_calls: list[dict[str, str]]
    usage: dict[str, int] | None = None
    chunks: int = 0


@dataclass
class _ToolCallBuf:
    id: str = ""
    name: str = ""
    arguments: list[str] = field(default_factory=list)


class ToolCallAccumulator:
    """Accumulate OpenAI ``delta.tool_calls`` fragments keyed by ``index``."""

    def __init__(self) -> None:
        self._buffers: dict[int, _ToolCallBuf] = {}
        self._id_to_index: dict[str, int] = {}
        self._last_missing_idx: int | None = None
        self._next_synthetic_idx: int = 0

    def _alloc_index_for_missing(self, tc_id: str | None) -> int:
        if tc_id:
            existing = self._id_to_index.get(tc_id)
            if existing is not None:
                self._last_missing_idx = existing
                return existing
            while self._next_synthetic_idx in self._buffers:
                self._next_synthetic_idx += 1
            idx = self._next_synthetic_idx
            self._next_synthetic_idx += 1
            self._id_to_index[tc_id] = idx
            self._last_missing_idx = idx
            return idx
        if self._last_missing_idx is not None:
            return self._last_missing_idx
        while self._next_synthetic_idx in self._buffers:
            self._next_synthetic_idx += 1
        idx = self._next_synthetic_idx
        self._next_synthetic_idx += 1
        self._last_missing_idx = idx
        return idx

    def feed(self, delta_tool_calls: list[dict[str, Any]]) -> None:
        for raw in delta_tool_calls:
            if not isinstance(raw, dict):
                continue
            raw_id = raw.get("id")
            tc_id = raw_id if isinstance(raw_id, str) and raw_id else None
            idx = raw.get("index")
            if idx is None:
                index = self._alloc_index_for_missing(tc_id)
            else:
                if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
                    continue
                index = idx
                if tc_id:
                    self._id_to_index[tc_id] = index

            buf = self._buffers.setdefault(index, _ToolCallBuf())
            if tc_id:
                buf.id = tc_id
            fn = raw.get("function")
            if isinstance(fn, dict):
                name = fn.get("name")
                if isinstance(name, str) and name:
                    if not buf.name:
                        buf.name = name
                    elif name == buf.name:
                        pass
                    elif name.startswith(buf.name):
                        buf.name = name
                    else:
                        buf.name += name
                args_part = fn.get("arguments")
                if isinstance(args_part, str) and args_part:
                    buf.arguments.append(args_part)

    def finalize(self) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        calls: list[dict[str, Any]] = []
        invalid: list[dict[str, str]] = []
        for idx in sorted(self._buffers):
            buf = self._buffers[idx]
            tc_id = buf.id or f"tc_{idx}"
            raw_args = "".join(buf.arguments).strip()
            if not raw_args:
                calls.append({"id": tc_id, "name": buf.name, "args": {}})
                continue
            try:
                parsed = json.loads(raw_args)
            except (json.JSONDecodeError, TypeError) as exc:
                invalid.append(
                    {
                        "id": tc_id,
                        "name": buf.name,
                        "raw_args": raw_args,
                        "error": str(exc),
                    }
                )
                continue
            if not isinstance(parsed, dict):
                invalid.append(
                    {
                        "id": tc_id,
                        "name": buf.name,
                        "raw_args": raw_args,
                        "error": "tool arguments must decode to a JSON object",
                    }
                )
                continue
            calls.append({"id": tc_id, "name": buf.name, "args": parsed})
        return calls, invalid


def provider_extra_body(settings: PreviewSettings) -> dict[str, Any]:
    """Return provider-specific extra request body parameters (NVIDIA thinking flag)."""
    if is_nvidia_provider(settings.base_url) and not settings.thinking:
        return {"chat_template_kwargs": {"enable_thinking": False}}
    return {}


def _is_reasoning_leak(text: str, reasoning_buf: str) -> bool:
    if not reasoning_buf or len(text) < REASONING_LEAK_MIN_CHARS:
        return False
    return text[:REASONING_LEAK_MIN_CHARS] in reasoning_buf


def _normalize_usage(raw_usage: Any) -> dict[str, int] | None:
    if not isinstance(raw_usage, dict):
        return None
    out: dict[str, int] = {}
    for src, dst in (
        ("prompt_tokens", "input_tokens"),
        ("input_tokens", "input_tokens"),
        ("completion_tokens", "output_tokens"),
        ("output_tokens", "output_tokens"),
        ("total_tokens", "total_tokens"),
    ):
        val = raw_usage.get(src)
        if isinstance(val, int):
            out[dst] = val
    return out or None


class OpenAICompatClient:
    """Async streaming client for any OpenAI-compatible ``/chat/completions`` endpoint."""

    def __init__(
        self,
        settings: PreviewSettings,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=None)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def stream_completion(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        *,
        remaining_budget_s: float,
        on_event: Callable[[StreamChunkEvent], None],
    ) -> StreamTurnResult:
        """Stream one chat completion turn, enforcing ``remaining_budget_s`` strictly."""
        if remaining_budget_s <= 0:
            raise TimeoutError("turn budget exhausted")

        deadline = time.monotonic() + remaining_budget_s
        url = f"{self.settings.base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.api_key or ''}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        payload: dict[str, Any] = {
            "model": self.settings.model,
            "messages": messages,
            "temperature": self.settings.temperature,
            "max_tokens": self.settings.max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
            **provider_extra_body(self.settings),
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        for attempt in range(2):
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("turn budget exhausted")
            attempt_timeout = min(self.settings.timeout_s, rem)
            try:
                return await self._run_attempt(
                    url=url,
                    headers=headers,
                    payload=payload,
                    attempt_timeout=attempt_timeout,
                    on_event=on_event,
                )
            except _AttemptFailed as err:
                cause = err.cause
                retryable = isinstance(cause, (TimeoutError, httpx.TransportError)) or (
                    isinstance(cause, UpstreamStatusError)
                    and cause.status_code in {429, 500, 502, 503, 504}
                )
                rem_after = deadline - time.monotonic()
                if (
                    attempt == 0
                    and retryable
                    and not err.yielded_any
                    and rem_after >= MIN_RETRY_REMAINING_BUDGET_S
                ):
                    backoff = min(1.0, 0.2 + random.uniform(0.0, 0.25))
                    log.warning(
                        "upstream LLM attempt 1 failed pre-chunk (%s); retrying in %.2fs",
                        scrub_url_secrets(str(cause)),
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                    continue
                raise cause from err

        raise RuntimeError("unreachable")  # pragma: no cover

    async def _run_attempt(
        self,
        *,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        attempt_timeout: float,
        on_event: Callable[[StreamChunkEvent], None],
    ) -> StreamTurnResult:
        state = {"yielded": False}
        try:
            async with asyncio.timeout(attempt_timeout):
                return await self._stream_once(
                    url=url,
                    headers=headers,
                    payload=payload,
                    on_event=on_event,
                    state=state,
                )
        except (TimeoutError, httpx.TransportError, UpstreamStatusError) as exc:
            raise _AttemptFailed(cause=exc, yielded_any=state["yielded"]) from exc

    async def _stream_once(
        self,
        *,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        on_event: Callable[[StreamChunkEvent], None],
        state: dict[str, bool],
    ) -> StreamTurnResult:
        content_parts: list[str] = []
        reasoning_buf = ""
        usage_map: dict[str, int] | None = None
        acc = ToolCallAccumulator()
        chunks = 0

        async with self._client.stream("POST", url, headers=headers, json=payload) as resp:
            if resp.status_code >= 400:
                raw_err = (await resp.aread()).decode("utf-8", errors="replace")[:300]
                raise UpstreamStatusError(
                    resp.status_code,
                    f"HTTP {resp.status_code}: {raw_err}" if raw_err else f"HTTP {resp.status_code}",
                )

            async for line in resp.aiter_lines():
                stripped = line.strip()
                if not stripped or not stripped.startswith("data:"):
                    continue
                data_str = stripped[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if not isinstance(chunk, dict):
                    continue

                chunks += 1
                norm_usage = _normalize_usage(chunk.get("usage"))
                if norm_usage:
                    usage_map = norm_usage
                    on_event(StreamChunkEvent(kind="usage", usage=norm_usage))

                choices = chunk.get("choices")
                if not isinstance(choices, list) or not choices:
                    continue
                delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
                if not isinstance(delta, dict):
                    continue

                reasoning = delta.get("reasoning_content")
                if not isinstance(reasoning, str):
                    reasoning = delta.get("reasoning") if isinstance(delta.get("reasoning"), str) else ""
                if reasoning:
                    if len(reasoning) >= REASONING_LEAK_MIN_CHARS and reasoning_buf.endswith(reasoning):
                        log.warning("suppressed duplicate reasoning flush (%d chars)", len(reasoning))
                    else:
                        reasoning_buf += reasoning
                        state["yielded"] = True
                        on_event(StreamChunkEvent(kind="reasoning", text=reasoning))

                text = delta.get("content")
                if isinstance(text, str) and text:
                    if _is_reasoning_leak(text, reasoning_buf):
                        log.warning(
                            "suppressed reasoning-leak content chunk (%d chars); routed to reasoning",
                            len(text),
                        )
                        on_event(StreamChunkEvent(kind="reasoning", text=text))
                    else:
                        state["yielded"] = True
                        content_parts.append(text)
                        on_event(StreamChunkEvent(kind="token", text=text))

                raw_tcs = delta.get("tool_calls")
                if isinstance(raw_tcs, list) and raw_tcs:
                    state["yielded"] = True
                    acc.feed(raw_tcs)

        calls, invalid = acc.finalize()
        return StreamTurnResult(
            content="".join(content_parts),
            tool_calls=calls,
            invalid_tool_calls=invalid,
            usage=usage_map,
            chunks=chunks,
        )


class _AttemptFailed(Exception):
    def __init__(self, *, cause: Exception, yielded_any: bool) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.yielded_any = yielded_any
