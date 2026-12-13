"""Starlette HTTP/SSE routes for the native FastMCP preview (GET /preview/health, POST /preview/turn)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any, Literal

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from ..config import _redact_url, get_rate_limit_settings
from ..ratelimit import _get_remote_address
from .agent import run_preview_turn
from .config import (
    PreviewHealthResponse,
    PreviewSettings,
    PreviewTurnRequest,
    get_preview_settings,
    scrub_url_secrets,
)
from .llm_client import OpenAICompatClient
from .mcp_bridge import FastMCPBridge, get_cached_bridge

log = logging.getLogger("nyaya.preview.routes")

_SSE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}

PREVIEW_QUEUE_MAXSIZE = 64
PREVIEW_IP_CONCURRENCY = 1
MAX_CONCURRENT_PREVIEW_TURNS = 16
MAX_SSE_EVENT_CHARS = 65_536


def _sse(event: str, payload: Any) -> bytes:
    try:
        encoded = json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        encoded = json.dumps({"truncated": True, "original_chars": 0})
    if len(encoded) > MAX_SSE_EVENT_CHARS:
        # A single event is bounded; never stream a full multi-MB tool result.
        encoded = json.dumps(
            {
                "truncated": True,
                "original_chars": len(encoded),
                "preview": encoded[:4096],
            },
            ensure_ascii=False,
        )
    return f"event: {event}\ndata: {encoded}\n\n".encode()


def _make_llm_client(settings: PreviewSettings) -> OpenAICompatClient:
    return OpenAICompatClient(settings)


def _error_json(code: str, detail: str, rid: str, *, status_code: int) -> JSONResponse:
    return JSONResponse(
        {"message": code, "detail": detail, "rid": rid},
        status_code=status_code,
    )


async def _preview_health(request: Request) -> JSONResponse:
    """GET /preview/health -> O(1) runtime readiness probe (always HTTP 200)."""
    settings = get_preview_settings()
    mcp = getattr(request.app.state, "mcp", None)
    tools_loaded = 0
    if mcp is not None:
        try:
            tools_loaded = len(await mcp.list_tools())
        except Exception:
            tools_loaded = 0

    status: Literal["healthy", "degraded"]
    reason: str | None = None
    if not settings.ai_enabled:
        status = "degraded"
        reason = (
            "Preview AI key is not configured; Direct MCP Runner and Brief Citation Auditor remain active."
        )
    elif tools_loaded <= 0:
        status = "degraded"
        reason = "No MCP tools loaded on preview server."
    else:
        status = "healthy"
        reason = None

    payload = PreviewHealthResponse(
        status=status,
        ai_enabled=settings.ai_enabled,
        model=settings.model,
        provider_base_url=scrub_url_secrets(_redact_url(settings.base_url)),
        is_nvidia_provider=settings.is_nvidia_provider,
        is_nvidia=settings.is_nvidia,
        tools_loaded=tools_loaded,
        reason=reason,
    )
    return JSONResponse(payload.model_dump(mode="json"), status_code=200)


async def _stream_with_keepalive(
    req: PreviewTurnRequest,
    settings: PreviewSettings,
    bridge: FastMCPBridge,
    llm: OpenAICompatClient,
    *,
    rid: str,
    request: Request | None = None,
    on_release: Any = None,
) -> AsyncIterator[bytes]:
    keepalive = settings.sse_keepalive_s
    released = False

    def _release() -> None:
        nonlocal released
        if not released:
            released = True
            if on_release is not None:
                on_release()

    async def _disconnected() -> bool:
        if request is None:
            return False
        try:
            return await request.is_disconnected()
        except Exception:
            return False

    if keepalive <= 0:
        try:
            async with contextlib.aclosing(
                run_preview_turn(req, settings, bridge, llm, rid=rid)
            ) as stream:
                async for ev in stream:
                    if await _disconnected():
                        break
                    ev_copy = dict(ev)
                    ev_type = str(ev_copy.pop("type", "message"))
                    yield _sse(ev_type, ev_copy)
        finally:
            _release()
            await llm.aclose()
        return

    queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=PREVIEW_QUEUE_MAXSIZE)
    sentinel = object()

    async def _produce() -> None:
        try:
            async for ev in run_preview_turn(req, settings, bridge, llm, rid=rid):
                # Awaits when the queue is full: a non-reading client
                # backpressures the producer instead of growing memory.
                await queue.put(ev)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await queue.put(exc)
        finally:
            try:
                await queue.put(sentinel)
            except asyncio.CancelledError:
                pass

    producer = asyncio.create_task(_produce())
    try:
        while True:
            try:
                async with asyncio.timeout(keepalive):
                    item = await queue.get()
            except TimeoutError:
                if await _disconnected():
                    break
                yield _sse("ping", {"ts": int(time.time())})
                continue

            if item is sentinel:
                break
            if isinstance(item, Exception):
                log.error("preview turn failed (rid=%s): %s", rid, item, exc_info=True)
                yield _sse(
                    "error",
                    {"message": "agent_error", "detail": "internal server error", "rid": rid},
                )
                yield _sse("done", {})
                break
            if isinstance(item, dict):
                ev_copy = dict(item)
                ev_type = str(ev_copy.pop("type", "message"))
                if await _disconnected():
                    break
                yield _sse(ev_type, ev_copy)
    finally:
        _release()
        if not producer.done():
            producer.cancel()
        try:
            await producer
        except BaseException:
            pass
        await llm.aclose()


def _client_ip(request: Request) -> str:
    """Client identity for preview admission, using the same trusted-proxy rules.

    Using the raw socket peer here would collapse every caller behind the
    Railway edge into one slot, so the per-IP limit must share the rate
    limiter's proxy-aware address extraction.
    """
    settings = get_rate_limit_settings()
    return _get_remote_address(
        request,
        trusted_proxy_hops=settings.trusted_proxy_hops,
        trust_proxy_headers=settings.trust_proxy_headers,
        trusted_proxy_cidrs=settings.trusted_proxy_cidrs,
    )


def _acquire_preview_slot(request: Request) -> str | None:
    """Reserve a per-IP and global preview turn slot.

    Returns ``None`` on success, ``"ip"`` when the caller already has an active
    turn, or ``"global"`` when the server-wide cap is reached.
    """
    state = request.app.state
    active_ips: set[str] = getattr(state, "_preview_active_ips", None) or set()
    state._preview_active_ips = active_ips
    active_count = int(getattr(state, "_preview_active_count", 0))
    ip = _client_ip(request)
    if ip in active_ips:
        return "ip"
    if active_count >= MAX_CONCURRENT_PREVIEW_TURNS:
        return "global"
    active_ips.add(ip)
    state._preview_active_count = active_count + 1
    return None


def _release_preview_slot(request: Request) -> None:
    state = request.app.state
    active_ips: set[str] = getattr(state, "_preview_active_ips", None) or set()
    active_ips.discard(_client_ip(request))
    state._preview_active_ips = active_ips
    state._preview_active_count = max(0, int(getattr(state, "_preview_active_count", 0)) - 1)


async def _preview_turn(request: Request) -> Response:
    """POST /preview/turn -> stream SSE v2 events or return unified error JSON."""
    rid = getattr(getattr(request, "state", None), "request_id", None) or uuid.uuid4().hex

    try:
        raw_body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return _error_json(
            "validation_error",
            "Request body must be valid JSON.",
            rid,
            status_code=422,
        )

    if not isinstance(raw_body, dict):
        return _error_json(
            "validation_error",
            "Request body must be a JSON object.",
            rid,
            status_code=422,
        )

    try:
        req = PreviewTurnRequest.model_validate(raw_body)
    except ValidationError as exc:
        errs = exc.errors()
        detail = str(errs[0].get("msg", "Invalid request")) if errs else str(exc)
        return _error_json("validation_error", detail, rid, status_code=422)

    settings = get_preview_settings()
    if not settings.ai_enabled:
        return _error_json(
            "preview_ai_unconfigured",
            "AI Preview is not configured on this server. Use Direct MCP Runner or Brief Citation Auditor tabs.",
            rid,
            status_code=503,
        )

    mcp = getattr(request.app.state, "mcp", None)
    if mcp is None:
        return _error_json(
            "agent_unavailable",
            "MCP server is not registered on app.state.",
            rid,
            status_code=503,
        )

    slot_error = _acquire_preview_slot(request)
    if slot_error == "ip":
        return _error_json(
            "preview_concurrency_limit",
            "A preview turn is already active for this client; wait for it to finish.",
            rid,
            status_code=429,
        )
    if slot_error == "global":
        return _error_json(
            "preview_capacity",
            "The preview service is at capacity; retry shortly.",
            rid,
            status_code=503,
        )

    try:
        bridge = get_cached_bridge(
            request.app, mcp, max_tool_chars=settings.max_tool_chars
        )
        llm = _make_llm_client(settings)
        return StreamingResponse(
            _stream_with_keepalive(
                req,
                settings,
                bridge,
                llm,
                rid=rid,
                request=request,
                on_release=lambda: _release_preview_slot(request),
            ),
            media_type="text/event-stream",
            headers={**_SSE_HEADERS, "X-Request-ID": rid},
        )
    except Exception:
        # The stream generator owns the slot release once it starts; release it
        # here if setup fails before the response is handed to Starlette.
        _release_preview_slot(request)
        raise


def register(app: Any, mcp_instance: Any) -> None:
    """Mount ``GET /preview/health`` and ``POST /preview/turn`` unconditionally on ``app``."""
    app.state.mcp = mcp_instance
    get_cached_bridge(app, mcp_instance)
    app.router.add_route("/preview/health", _preview_health, methods=["GET"])
    app.router.add_route("/preview/turn", _preview_turn, methods=["POST"])
