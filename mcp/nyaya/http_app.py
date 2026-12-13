"""Starlette HTTP/ASGI factory wrapping FastMCP v2.2, REST v2 endpoints, security middleware, and /preview."""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.lifespan import lifespan as lifespan_decorator
from starlette.datastructures import MutableHeaders
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from . import config as _config
from . import preview as _preview
from . import rest as _rest
from . import storage as _storage
from .auth import OperatorAuthMiddleware
from .concurrency import register_concurrency_limits
from .mcp_app import create_mcp
from .ratelimit import (
    BodySizeLimitMiddleware,
    MaxBodySizeMiddleware,
    RateLimitMiddleware,
    register_rate_limiting,
)
from .security_headers import SecurityHeadersMiddleware
from .storage.protocols import CorpusBackend

__all__ = [
    "BodySizeLimitMiddleware",
    "MaxBodySizeMiddleware",
    "RateLimitMiddleware",
    "RequestIdMiddleware",
    "SecurityHeadersMiddleware",
    "_CachedStaticFiles",
    "create_http_app",
]

log = logging.getLogger("nyaya.http")

# CORS origins are configured through NYAYA_ALLOWED_ORIGINS (see config.py);
# the FastMCP Host/Origin guard uses the same list.


class RequestIdMiddleware:
    """Generate a UUID per request for log correlation and expose it as X-Request-ID (pure ASGI)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = str(uuid.uuid4())
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        await self.app(scope, receive, send_with_request_id)


class _CachedStaticFiles(StaticFiles):
    """StaticFiles with content-addressed caching semantics for Next.js static export."""

    _IMMUTABLE_PREFIX = "_next/static/"
    _IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
    _NO_CACHE = "no-cache"

    async def get_response(self, path: str, scope: Scope) -> Any:
        response = await super().get_response(path, scope)
        normalized = path.replace("\\", "/").lstrip("/")
        if normalized.startswith(self._IMMUTABLE_PREFIX):
            response.headers["Cache-Control"] = self._IMMUTABLE_CACHE_CONTROL
        else:
            response.headers["Cache-Control"] = self._NO_CACHE
        return response


class _HealthSnapshotCache:
    """Single-flight, short-TTL cache for the expensive ``/health`` snapshot.

    The health payload aggregates SQLite COUNT queries and cold-tier probes
    (LanceDB ``list_tables``/``count_rows``). That must never run once per
    request on a public endpoint. A stale snapshot is served while a refresh is
    in flight, so a burst of probes cannot stampede the backend.
    """

    def __init__(self, ttl_s: float = 15.0) -> None:
        self.ttl_s = max(1.0, float(ttl_s))
        self._value: tuple[dict[str, Any], dict[str, Any], str] | None = None
        self._refreshed_at = 0.0
        self._key: tuple[int, ...] | None = None
        self._lock = asyncio.Lock()

    async def get(
        self,
        collect: Callable[[], tuple[dict[str, Any], dict[str, Any]]],
        *,
        force: bool = False,
        key: tuple[int, ...] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], str]:
        if key is not None and key != self._key:
            # The storage backend was rebound (tests, corpus reload, or a
            # runtime switch); the previous snapshot no longer describes it.
            force = True
        now = time.monotonic()
        if self._value is not None and not force and now - self._refreshed_at < self.ttl_s:
            return self._value
        if self._value is not None and self._lock.locked():
            return self._value
        async with self._lock:
            now = time.monotonic()
            if (
                self._value is not None
                and not force
                and now - self._refreshed_at < self.ttl_s
            ):
                return self._value
            try:
                counts, backends = await asyncio.to_thread(collect)
                status = "healthy"
            except Exception:
                log.warning("health snapshot collection failed", exc_info=True)
                counts = {}
                backends = {
                    "sqlite_core": "unavailable",
                    **_storage.get_cold_tier_statuses(),
                }
                status = "degraded"
            self._value = (counts, backends, status)
            self._refreshed_at = time.monotonic()
            if key is not None:
                self._key = key
            return self._value


def create_http_app(
    backend: CorpusBackend | None = None,
    *,
    mcp: FastMCP | None = None,
) -> tuple[FastMCP, Any] | Any:
    """Build the production Starlette ASGI application (and store ``mcp`` on ``app.state.mcp``)."""

    health_cache = _HealthSnapshotCache()

    def _collect_health() -> tuple[dict[str, Any], dict[str, Any]]:
        st = _storage.get_backend().corpus_status()
        if hasattr(st, "counts"):
            enriched = _storage.enrich_corpus_status(st)
            c: dict[str, Any] = (
                enriched.counts.model_dump(mode="json")
                if hasattr(enriched.counts, "model_dump")
                else dict(enriched.counts)
            )
            b: dict[str, Any] = dict(enriched.tiers)
            return c, b
        if isinstance(st, dict):
            c = dict(st.get("counts", st))
            b = dict(st.get("tiers", {"sqlite_core": "ok"}))
            b.setdefault("sqlite_core", "ok")
            for k, v in _storage.get_cold_tier_statuses().items():
                b.setdefault(k, v)
            return c, b
        return {}, {"sqlite_core": "ok", **_storage.get_cold_tier_statuses()}

    def _health_cache_key() -> tuple[int, ...]:
        """Identity of the storage objects the snapshot describes."""
        return (
            id(_storage.get_backend()),
            id(_storage.get_analytics()),
            id(_storage.get_retrieval()),
        )

    @lifespan_decorator
    async def _http_lifespan(_server: FastMCP) -> AsyncIterator[dict[str, Any]]:
        if backend is not None:
            _storage.set_backend(backend)

        async def _warmup_storage() -> None:
            def _warm() -> None:
                settings = _config.get_settings()
                analytics = _storage.get_analytics()
                if (
                    settings.has_bucket_config
                    and not settings.offline_only
                    and hasattr(analytics, "_connect")
                ):
                    lock = getattr(analytics, "_lock", None)
                    if lock is not None:
                        with lock:
                            analytics._connect(require_httpfs=True)
                    else:
                        analytics._connect(require_httpfs=True)
                _storage.get_retrieval()

            try:
                await asyncio.to_thread(_warm)
                log.info("storage cold-tier warm-up completed")
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("storage cold-tier warm-up failed (will retry on first request)", exc_info=True)

        async def _warm_health_snapshot() -> None:
            # Resolving the storage key can lazily load the remote manifest;
            # never let that run on the event loop (F31).
            try:
                key = await asyncio.to_thread(_health_cache_key)
            except Exception:
                log.warning("health cache key resolution failed", exc_info=True)
                key = None
            await health_cache.get(_collect_health, key=key)

        warmup_task = asyncio.create_task(_warmup_storage())
        health_warmup_task = asyncio.create_task(_warm_health_snapshot())
        try:
            yield {}
        finally:
            for task in (warmup_task, health_warmup_task):
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        pass
                elif not task.cancelled():
                    task.exception()
            await _storage.aclose_all()

    mcp_instance = mcp or create_mcp(backend=backend, lifespan=_http_lifespan)

    @mcp_instance.custom_route("/health", methods=["GET"])
    async def health(_request: Request) -> JSONResponse:
        # The key getter may trigger lazy storage/manifest initialization, so
        # resolve it in a worker thread rather than on the ASGI event loop.
        try:
            key = await asyncio.to_thread(_health_cache_key)
        except Exception:
            log.warning("health cache key resolution failed", exc_info=True)
            key = None
        counts, backends, status = await health_cache.get(_collect_health, key=key)
        return JSONResponse(
            {
                "status": status,
                "service": "nyaya",
                "version": __version__,
                "backends": backends,
                "counts": counts,
            }
        )

    settings = _config.get_settings()
    app = mcp_instance.http_app(
        stateless_http=True,
        path="/mcp",
        host_origin_protection=True,
        allowed_hosts=list(settings.allowed_hosts),
        allowed_origins=list(settings.allowed_origins),
    )

    # Middleware order (innermost -> outermost):
    # OperatorAuth -> BodySizeLimit -> RateLimit -> Concurrency ->
    # RequestDeadline -> RequestId -> SecurityHeaders -> CORS
    #
    # OperatorAuth is registered before register_rate_limiting so that the
    # rate limiter wraps it: a rejected API-key guess consumes the same per-IP
    # budget as a normal request instead of bypassing the limiter with an
    # unthrottled 401 (F12).
    app.add_middleware(OperatorAuthMiddleware)
    register_rate_limiting(app)
    register_concurrency_limits(app)
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.allowed_origins),
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "Accept",
            "Authorization",
            "X-Nyaya-API-Key",
        ],
        expose_headers=["X-Request-ID"],
        allow_credentials=False,
    )

    _rest.register(app, mcp_instance)
    _preview.register(app, mcp_instance)

    async def _removed_chat_route(_request: Request) -> JSONResponse:
        return JSONResponse(
            {"error": "not_found", "detail": "This route has been removed."},
            status_code=404,
        )

    # The legacy /chat/* studio routes were removed. Without an explicit route,
    # the SPA static mount answers POST with 405 (method not allowed) instead of
    # 404, which misleads clients into thinking the path still exists.
    app.router.add_route(
        "/chat/{rest:path}",
        _removed_chat_route,
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    )

    web_out = _config.WEB_OUT
    if web_out == "web/out" and not os.path.isdir(web_out) and os.path.isdir("/app/web/out"):
        web_out = "/app/web/out"
    if os.path.isdir(web_out):
        app.mount("/", _CachedStaticFiles(directory=web_out, html=True), name="web")

    return app
