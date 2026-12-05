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

from ..config import _redact_url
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


def _sse(event: str, payload: Any) -> bytes:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n".encode()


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
) -> AsyncIterator[bytes]:
    keepalive = settings.sse_keepalive_s
    if keepalive <= 0:
        try:
            async with contextlib.aclosing(
                run_preview_turn(req, settings, bridge, llm, rid=rid)
            ) as stream:
                async for ev in stream:
                    ev_copy = dict(ev)
                    ev_type = str(ev_copy.pop("type", "message"))
                    yield _sse(ev_type, ev_copy)
        finally:
            await llm.aclose()
        return

    queue: asyncio.Queue[Any] = asyncio.Queue()
    sentinel = object()

    async def _produce() -> None:
        try:
            async for ev in run_preview_turn(req, settings, bridge, llm, rid=rid):
                await queue.put(ev)
        except Exception as exc:
            await queue.put(exc)
        finally:
            await queue.put(sentinel)

    producer = asyncio.create_task(_produce())
    try:
        while True:
            try:
                async with asyncio.timeout(keepalive):
                    item = await queue.get()
            except TimeoutError:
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
                yield _sse(ev_type, ev_copy)
    finally:
        if not producer.done():
            producer.cancel()
        try:
            await producer
        except BaseException:
            pass
        await llm.aclose()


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

    bridge = get_cached_bridge(request.app, mcp, max_tool_chars=settings.max_tool_chars)
    llm = _make_llm_client(settings)

    return StreamingResponse(
        _stream_with_keepalive(req, settings, bridge, llm, rid=rid),
        media_type="text/event-stream",
        headers={**_SSE_HEADERS, "X-Request-ID": rid},
    )


def register(app: Any, mcp_instance: Any) -> None:
    """Mount ``GET /preview/health`` and ``POST /preview/turn`` unconditionally on ``app``."""
    app.state.mcp = mcp_instance
    get_cached_bridge(app, mcp_instance)
    app.router.add_route("/preview/health", _preview_health, methods=["GET"])
    app.router.add_route("/preview/turn", _preview_turn, methods=["POST"])
