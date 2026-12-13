"""Model-agnostic async SSE client for OpenAI-compatible /chat/completions APIs."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import httpx

from .config import PreviewSettings, is_nvidia_provider, scrub_url_secrets

log = logging.getLogger("nyaya.preview.llm")

REASONING_LEAK_MIN_CHARS = 200
MIN_RETRY_REMAINING_BUDGET_S = 8.0

# Hard byte caps for untrusted upstream bodies. The configured LLM endpoint is
# operator-supplied but its response is treated as untrusted input.
MAX_UPSTREAM_BODY_BYTES = 8 * 1024 * 1024  # total JSON/SSE body
MAX_SSE_LINE_BYTES = 64 * 1024  # one SSE `data:` line
MAX_ERROR_BODY_BYTES = 64 * 1024  # 4xx/5xx detail body
MAX_CONTENT_BYTES = 4 * 1024 * 1024  # accumulated answer text
MAX_REASONING_BYTES = 4 * 1024 * 1024  # accumulated reasoning text
MAX_TOOL_ARGUMENT_BYTES = 1 * 1024 * 1024  # accumulated tool-call arguments


async def _read_bounded(resp: httpx.Response, *, max_bytes: int) -> bytes:
    """Read a response body, aborting once ``max_bytes`` is exceeded."""
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            raise UpstreamStatusError(
                502, f"Upstream response exceeded the {max_bytes}-byte safety cap."
            )
        buf.extend(chunk)
    return bytes(buf)


async def _read_prefix(resp: httpx.Response, *, max_bytes: int) -> bytes:
    """Read at most ``max_bytes`` of a response body and stop (no full buffering)."""
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        if not chunk:
            continue
        remaining = max_bytes - len(buf)
        if remaining <= 0:
            break
        buf.extend(chunk[:remaining])
        if len(buf) >= max_bytes:
            break
    return bytes(buf)


async def _iter_bounded_lines(resp: httpx.Response) -> Any:
    """Yield decoded lines with a per-line and aggregate byte ceiling."""
    buf = bytearray()
    total = 0
    async for chunk in resp.aiter_bytes():
        if not chunk:
            continue
        total += len(chunk)
        if total > MAX_UPSTREAM_BODY_BYTES:
            raise UpstreamStatusError(
                502,
                f"Upstream stream exceeded the {MAX_UPSTREAM_BODY_BYTES}-byte safety cap.",
            )
        buf.extend(chunk)
        while True:
            idx = buf.find(b"\n")
            if idx < 0:
                if len(buf) > MAX_SSE_LINE_BYTES:
                    raise UpstreamStatusError(
                        502,
                        f"Upstream SSE line exceeded the {MAX_SSE_LINE_BYTES}-byte cap.",
                    )
                break
            line = bytes(buf[:idx])
            del buf[: idx + 1]
            if len(line) > MAX_SSE_LINE_BYTES:
                raise UpstreamStatusError(
                    502,
                    f"Upstream SSE line exceeded the {MAX_SSE_LINE_BYTES}-byte cap.",
                )
            yield line.decode("utf-8", errors="replace").rstrip("\r")
    if buf:
        if len(buf) > MAX_SSE_LINE_BYTES:
            raise UpstreamStatusError(
                502, f"Upstream SSE line exceeded the {MAX_SSE_LINE_BYTES}-byte cap."
            )
        yield buf.decode("utf-8", errors="replace").rstrip("\r")

_CONTEXT_LENGTH_PHRASES = (
    "context length",
    "maximum context",
    "too many tokens",
    "token limit",
    "reduce the length",
    "context_length_exceeded",
)
_UNSUPPORTED_PARAM_PHRASES = (
    "stream_options",
    "stream_usage",
    "chat_template_kwargs",
)


def _parse_retry_after(raw: str | None) -> float | None:
    if not raw or not raw.strip():
        return None
    cleaned = raw.strip()
    try:
        val = float(cleaned)
    except ValueError:
        try:
            dt = parsedate_to_datetime(cleaned)
        except (TypeError, ValueError):
            return None
        return max(0.0, dt.timestamp() - time.time())
    if not math.isfinite(val) or val < 0:
        return None
    return val


class UpstreamStatusError(RuntimeError):
    """Error raised when the upstream LLM returns a non-2xx HTTP status or inline error."""

    def __init__(
        self,
        status_code: int,
        detail: str = "",
        *,
        retry_after_s: float | None = None,
    ) -> None:
        self.status_code = status_code
        self.code = "upstream_rate_limit" if status_code == 429 else "agent_error"
        self.detail = scrub_url_secrets(detail) if detail else f"Upstream LLM HTTP {status_code}"
        self.retry_after_s = retry_after_s
        super().__init__(self.detail)

    def is_context_length_error(self) -> bool:
        """Return True when the upstream error indicates prompt/context overflow."""
        low = self.detail.lower()
        return any(phrase in low for phrase in _CONTEXT_LENGTH_PHRASES)

    def is_unsupported_param_error(self) -> bool:
        """Return True when HTTP 400/422 rejects vendor streaming or thinking flags."""
        if self.status_code not in {400, 422}:
            return False
        low = self.detail.lower()
        return any(phrase in low for phrase in _UNSUPPORTED_PARAM_PHRASES)


@dataclass(frozen=True)
class StreamChunkEvent:
    """Normalized incremental chunk emitted during an LLM completion stream."""

    kind: Literal["token", "reasoning", "usage"]
    text: str = ""
    usage: dict[str, int] | None = None


@dataclass
class StreamTurnResult:
    """Final accumulated outcome of one streaming or JSON LLM call."""

    content: str
    tool_calls: list[dict[str, Any]]
    invalid_tool_calls: list[dict[str, str]]
    usage: dict[str, int] | None = None
    chunks: int = 0
    finish_reason: str | None = None
    reasoning: str = ""
    inline_error: str | None = None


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
        self._arg_bytes = 0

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
                    self._arg_bytes += len(args_part.encode("utf-8", errors="replace"))
                    if self._arg_bytes > MAX_TOOL_ARGUMENT_BYTES:
                        raise UpstreamStatusError(
                            502,
                            "Upstream tool-call arguments exceeded the "
                            f"{MAX_TOOL_ARGUMENT_BYTES}-byte safety cap.",
                        )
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


def _looks_like_answer(text: str, reasoning_buf: str = "") -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.startswith("<think>") and (
        "</think>" not in stripped or stripped.endswith("</think>")
    ):
        return False
    # If text literally starts with/duplicates already-streamed reasoning prose,
    # only restore it when it carries clear structured answer markers and is not
    # a pure verbatim copy of reasoning_buf.
    if reasoning_buf and stripped[:REASONING_LEAK_MIN_CHARS] in reasoning_buf:
        return ("## " in stripped or "[[act:" in stripped) and stripped not in reasoning_buf
    return "##" in stripped or "[[act:" in stripped or len(stripped) >= 80


def _extract_inline_error(chunk: dict[str, Any]) -> tuple[int, str] | None:
    """Extract ``(status_code, message)`` from an inline SSE or JSON error payload."""
    err = chunk.get("error")
    is_obj_error = chunk.get("object") == "error"
    if not err and not is_obj_error:
        return None
    if isinstance(err, dict):
        msg = str(err.get("message") or err.get("detail") or err.get("error") or json.dumps(err))
        raw_code = err.get("code") or err.get("status") or err.get("status_code")
    elif err:
        msg = str(err)
        raw_code = chunk.get("code") or chunk.get("status") or chunk.get("status_code")
    else:
        msg = str(chunk.get("message") or chunk.get("detail") or json.dumps(chunk))
        raw_code = chunk.get("code") or chunk.get("status") or chunk.get("status_code")

    status_code: int | None = None
    if isinstance(raw_code, int) and not isinstance(raw_code, bool) and 400 <= raw_code < 600:
        status_code = raw_code
    elif isinstance(raw_code, str) and raw_code.isdigit() and 400 <= int(raw_code) < 600:
        status_code = int(raw_code)

    if status_code is None:
        low = msg.lower()
        if any(phrase in low for phrase in _CONTEXT_LENGTH_PHRASES):
            status_code = 400
        elif "rate limit" in low or "too many requests" in low or "429" in low:
            status_code = 429
        else:
            status_code = 502
    return status_code, msg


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
        timeout_s = max(1.0, float(settings.timeout_s))
        # Explicit per-phase timeouts: never inherit httpx's "wait forever".
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=min(10.0, timeout_s),
                read=timeout_s,
                write=min(30.0, timeout_s),
                pool=5.0,
            )
        )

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
        stream: bool = True,
        include_stream_options: bool = True,
        include_provider_extras: bool = True,
    ) -> StreamTurnResult:
        """Stream or fetch one chat completion turn, enforcing ``remaining_budget_s`` strictly."""
        if remaining_budget_s <= 0:
            raise TimeoutError("turn budget exhausted")

        deadline = time.monotonic() + remaining_budget_s
        url = f"{self.settings.base_url.rstrip('/')}/chat/completions"

        use_stream = stream
        use_stream_options = include_stream_options
        use_provider_extras = include_provider_extras

        for attempt in range(3):
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("turn budget exhausted")
            attempt_timeout = min(self.settings.timeout_s, rem)

            headers = {
                "Authorization": f"Bearer {self.settings.api_key or ''}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream" if use_stream else "application/json",
            }
            payload: dict[str, Any] = {
                "model": self.settings.model,
                "messages": messages,
                "temperature": self.settings.temperature,
                "max_tokens": self.settings.max_tokens,
                "stream": use_stream,
            }
            if use_stream and use_stream_options:
                payload["stream_options"] = {"include_usage": True}
            if use_provider_extras:
                payload.update(provider_extra_body(self.settings))
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"

            try:
                result = await self._run_attempt(
                    url=url,
                    headers=headers,
                    payload=payload,
                    attempt_timeout=attempt_timeout,
                    on_event=on_event,
                )
            except _AttemptFailed as err:
                cause = err.cause
                yielded_output = err.yielded_tokens or err.yielded_tool_calls
                unsupported_param = (
                    isinstance(cause, UpstreamStatusError)
                    and cause.is_unsupported_param_error()
                    and (use_stream_options or use_provider_extras)
                )
                retryable = (
                    isinstance(cause, (TimeoutError, httpx.TransportError))
                    or (
                        isinstance(cause, UpstreamStatusError)
                        and cause.status_code in {429, 500, 502, 503, 504}
                    )
                    or unsupported_param
                )
                rem_after = deadline - time.monotonic()
                if (
                    attempt < 2
                    and retryable
                    and not yielded_output
                    and rem_after >= MIN_RETRY_REMAINING_BUDGET_S
                ):
                    if unsupported_param:
                        use_stream_options = False
                        use_provider_extras = False
                        backoff = 0.05
                    elif (
                        isinstance(cause, UpstreamStatusError)
                        and cause.status_code == 429
                        and cause.retry_after_s is not None
                    ):
                        backoff = max(0.0, min(cause.retry_after_s, rem_after - 5.0, 6.0))
                    else:
                        base = 0.4 if attempt == 0 else 1.2
                        backoff = max(0.0, min(base + random.uniform(0.0, 0.2), rem_after - 5.0))
                    log.warning(
                        "upstream LLM attempt %d failed pre-output (%s); retrying in %.2fs",
                        attempt + 1,
                        scrub_url_secrets(str(cause)),
                        backoff,
                    )
                    if backoff > 0:
                        await asyncio.sleep(backoff)
                    continue
                raise cause from err

            is_empty = (
                not result.content.strip()
                and not result.tool_calls
                and not result.invalid_tool_calls
            )
            rem_after = deadline - time.monotonic()
            if is_empty and attempt < 2 and rem_after >= MIN_RETRY_REMAINING_BUDGET_S:
                if attempt == 0:
                    use_stream_options = False
                    use_provider_extras = False
                else:
                    use_stream = False
                    use_stream_options = False
                    use_provider_extras = False
                base = 0.4 if attempt == 0 else 1.2
                backoff = max(0.0, min(base + random.uniform(0.0, 0.2), rem_after - 5.0))
                log.warning(
                    "upstream LLM attempt %d returned empty stream (model=%s, finish_reason=%s, "
                    "chunks=%d, reasoning_chars=%d); retrying (stream=%s) in %.2fs",
                    attempt + 1,
                    self.settings.model,
                    result.finish_reason,
                    result.chunks,
                    len(result.reasoning),
                    use_stream,
                    backoff,
                )
                if backoff > 0:
                    await asyncio.sleep(backoff)
                continue
            return result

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
        state = {
            "yielded_tokens": False,
            "yielded_reasoning": False,
            "yielded_tool_calls": False,
        }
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
            raise _AttemptFailed(
                cause=exc,
                yielded_tokens=state["yielded_tokens"],
                yielded_reasoning=state["yielded_reasoning"],
                yielded_tool_calls=state["yielded_tool_calls"],
            ) from exc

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
        suppressed_chunks: list[str] = []
        content_bytes = 0
        reasoning_bytes = 0
        reasoning_buf = ""
        usage_map: dict[str, int] | None = None
        finish_reason: str | None = None
        acc = ToolCallAccumulator()
        chunks = 0

        async with self._client.stream("POST", url, headers=headers, json=payload) as resp:
            if resp.status_code >= 400:
                raw_err = (
                    await _read_prefix(resp, max_bytes=MAX_ERROR_BODY_BYTES)
                ).decode("utf-8", errors="replace")[:600]
                retry_after = (
                    _parse_retry_after(resp.headers.get("retry-after"))
                    if resp.status_code == 429
                    else None
                )
                raise UpstreamStatusError(
                    resp.status_code,
                    f"HTTP {resp.status_code}: {raw_err}" if raw_err else f"HTTP {resp.status_code}",
                    retry_after_s=retry_after,
                )

            content_type = (resp.headers.get("content-type") or "").lower()
            is_json_response = (
                "application/json" in content_type and "text/event-stream" not in content_type
            ) or (not payload.get("stream", True) and "text/event-stream" not in content_type)

            if is_json_response:
                raw_body = (
                    await _read_bounded(resp, max_bytes=MAX_UPSTREAM_BODY_BYTES)
                ).decode("utf-8", errors="replace")
                try:
                    data = json.loads(raw_body)
                except json.JSONDecodeError as exc:
                    raise UpstreamStatusError(502, f"Upstream returned invalid JSON: {exc}") from exc
                if not isinstance(data, dict):
                    raise UpstreamStatusError(502, "Upstream JSON response is not an object")
                inline_err = _extract_inline_error(data)
                if inline_err is not None:
                    err_code, err_msg = inline_err
                    raise UpstreamStatusError(err_code, f"Inline response error: {err_msg}")

                chunks = 1
                norm_usage = _normalize_usage(data.get("usage"))
                if norm_usage:
                    usage_map = norm_usage
                    on_event(StreamChunkEvent(kind="usage", usage=norm_usage))

                choices = data.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    fr = choices[0].get("finish_reason")
                    if isinstance(fr, str) and fr:
                        finish_reason = fr
                    msg = choices[0].get("message")
                    if isinstance(msg, dict):
                        reasoning = msg.get("reasoning_content")
                        if not isinstance(reasoning, str):
                            reasoning = (
                                msg.get("reasoning") if isinstance(msg.get("reasoning"), str) else ""
                            )
                        if reasoning and len(
                            reasoning.encode("utf-8", errors="replace")
                        ) > MAX_REASONING_BYTES:
                            raise UpstreamStatusError(
                                502, "Upstream reasoning content exceeded the safety cap."
                            )
                        if reasoning:
                            reasoning_buf = reasoning
                            state["yielded_reasoning"] = True
                            on_event(StreamChunkEvent(kind="reasoning", text=reasoning))

                        text = msg.get("content")
                        if isinstance(text, str) and text:
                            if len(
                                text.encode("utf-8", errors="replace")
                            ) > MAX_CONTENT_BYTES:
                                raise UpstreamStatusError(
                                    502, "Upstream content exceeded the safety cap."
                                )
                            if _is_reasoning_leak(text, reasoning_buf) and not _looks_like_answer(
                                text, reasoning_buf
                            ):
                                suppressed_chunks.append(text)
                                on_event(StreamChunkEvent(kind="reasoning", text=text))
                            else:
                                if text.strip():
                                    state["yielded_tokens"] = True
                                content_parts.append(text)
                                on_event(StreamChunkEvent(kind="token", text=text))

                        raw_tcs = msg.get("tool_calls")
                        if isinstance(raw_tcs, list) and raw_tcs:
                            used_indices = {
                                tc["index"]
                                for tc in raw_tcs
                                if isinstance(tc, dict)
                                and isinstance(tc.get("index"), int)
                                and not isinstance(tc.get("index"), bool)
                            }
                            next_free = 0
                            indexed_tcs: list[dict[str, Any]] = []
                            for tc in raw_tcs:
                                if not isinstance(tc, dict):
                                    continue
                                if "index" in tc:
                                    indexed_tcs.append(tc)
                                else:
                                    while next_free in used_indices:
                                        next_free += 1
                                    indexed_tcs.append({"index": next_free, **tc})
                                    used_indices.add(next_free)
                            state["yielded_tool_calls"] = True
                            acc.feed(indexed_tcs)
            else:
                async for line in _iter_bounded_lines(resp):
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

                    inline_err = _extract_inline_error(chunk)
                    if inline_err is not None:
                        err_code, err_msg = inline_err
                        raise UpstreamStatusError(err_code, f"Inline stream error: {err_msg}")

                    chunks += 1
                    norm_usage = _normalize_usage(chunk.get("usage"))
                    if norm_usage:
                        usage_map = norm_usage
                        on_event(StreamChunkEvent(kind="usage", usage=norm_usage))

                    choices = chunk.get("choices")
                    if not isinstance(choices, list) or not choices:
                        continue
                    first_choice = choices[0] if isinstance(choices[0], dict) else None
                    if first_choice is None:
                        continue
                    fr = first_choice.get("finish_reason")
                    if isinstance(fr, str) and fr:
                        finish_reason = fr
                    delta = first_choice.get("delta")
                    if not isinstance(delta, dict):
                        delta = first_choice.get("message")
                    if not isinstance(delta, dict):
                        continue

                    reasoning = delta.get("reasoning_content")
                    if not isinstance(reasoning, str):
                        reasoning = (
                            delta.get("reasoning") if isinstance(delta.get("reasoning"), str) else ""
                        )
                    if reasoning:
                        if (
                            len(reasoning) >= REASONING_LEAK_MIN_CHARS
                            and reasoning_buf.endswith(reasoning)
                        ):
                            log.warning(
                                "suppressed duplicate reasoning flush (%d chars)", len(reasoning)
                            )
                        else:
                            reasoning_bytes += len(
                                reasoning.encode("utf-8", errors="replace")
                            )
                            if reasoning_bytes > MAX_REASONING_BYTES:
                                raise UpstreamStatusError(
                                    502,
                                    "Upstream reasoning content exceeded the safety cap.",
                                )
                            reasoning_buf += reasoning
                            state["yielded_reasoning"] = True
                            on_event(StreamChunkEvent(kind="reasoning", text=reasoning))

                    text = delta.get("content")
                    if isinstance(text, str) and text:
                        content_bytes += len(text.encode("utf-8", errors="replace"))
                        if content_bytes > MAX_CONTENT_BYTES:
                            raise UpstreamStatusError(
                                502, "Upstream content exceeded the safety cap."
                            )
                        if _is_reasoning_leak(text, reasoning_buf):
                            log.warning(
                                "suppressed reasoning-leak content chunk (%d chars); routed to reasoning",
                                len(text),
                            )
                            suppressed_chunks.append(text)
                            on_event(StreamChunkEvent(kind="reasoning", text=text))
                        else:
                            if text.strip():
                                state["yielded_tokens"] = True
                            content_parts.append(text)
                            on_event(StreamChunkEvent(kind="token", text=text))

                    raw_tcs = delta.get("tool_calls")
                    if isinstance(raw_tcs, list) and raw_tcs:
                        state["yielded_tool_calls"] = True
                        acc.feed(raw_tcs)

        if not "".join(content_parts).strip() and suppressed_chunks:
            suppressed_text = "".join(suppressed_chunks)
            if _looks_like_answer(suppressed_text, reasoning_buf):
                log.warning(
                    "restoring suppressed reasoning-leak chunks as answer (%d chars, finish_reason=%s)",
                    len(suppressed_text),
                    finish_reason,
                )
                content_parts.append(suppressed_text)
                state["yielded_tokens"] = True
                on_event(StreamChunkEvent(kind="token", text=suppressed_text))

        calls, invalid = acc.finalize()
        final_content = "".join(content_parts)
        if not final_content.strip() and not calls and not invalid:
            log.warning(
                "empty LLM completion (model=%s, stream=%s, finish_reason=%s, chunks=%d, reasoning_chars=%d)",
                payload.get("model"),
                payload.get("stream"),
                finish_reason,
                chunks,
                len(reasoning_buf),
            )
        return StreamTurnResult(
            content=final_content,
            tool_calls=calls,
            invalid_tool_calls=invalid,
            usage=usage_map,
            chunks=chunks,
            finish_reason=finish_reason,
            reasoning=reasoning_buf,
        )


class _AttemptFailed(Exception):
    def __init__(
        self,
        *,
        cause: Exception,
        yielded_tokens: bool,
        yielded_reasoning: bool,
        yielded_tool_calls: bool,
    ) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.yielded_tokens = yielded_tokens
        self.yielded_reasoning = yielded_reasoning
        self.yielded_tool_calls = yielded_tool_calls
