"""Admission control and request deadlines for the public ASGI edge.

Rate limits bound requests *per minute*; they do not bound how many requests a
client can hold open at once. A handful of slow tool calls, SSE streams or
half-open uploads can therefore occupy every worker slot of the single-process
service. This module adds:

* a non-blocking in-flight limiter (global and per-IP, by bucket);
* an end-to-end deadline for non-streaming HTTP requests.

Both run inside one uvicorn process; ``REDIS_URL`` rate limiting remains the
cross-replica control when more than one replica is deployed.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import get_rate_limit_settings
from .ratelimit import _get_remote_address

log = logging.getLogger("nyaya.concurrency")

def _too_many(message: str) -> Response:
    return Response(
        content=(
            '{"message": "' + message + '", '
            '"detail": "the server is handling too many concurrent requests; retry shortly"}'
        ),
        status_code=429,
        media_type="application/json",
        headers={"Retry-After": "1"},
    )


class ConcurrencyLimitMiddleware:
    """Bound in-flight HTTP work globally and per client IP.

    The counters are plain integers mutated on the event loop; no lock is
    needed because every increment/decrement happens without an ``await``
    between the read and the write. Exceeding a limit returns ``429`` immediately
    instead of queueing work, which is what a healthcheck and other users need.
    """

    def __init__(
        self,
        app: ASGIApp,
        global_limit: int = 64,
        general_per_ip: int = 8,
        chat_per_ip: int = 1,
        mcp_per_ip: int = 4,
        trusted_proxy_hops: int | None = None,
        trust_proxy_headers: bool | None = None,
        trusted_proxy_cidrs: tuple[str, ...] | None = None,
    ) -> None:
        self.app = app
        self.global_limit = max(1, int(global_limit))
        self.general_per_ip = max(1, int(general_per_ip))
        self.chat_per_ip = max(1, int(chat_per_ip))
        self.mcp_per_ip = max(1, int(mcp_per_ip))
        self.trusted_proxy_hops = trusted_proxy_hops
        self.trust_proxy_headers = trust_proxy_headers
        self.trusted_proxy_cidrs = trusted_proxy_cidrs
        self._inflight = 0
        self._per_ip: dict[str, int] = {}

    @staticmethod
    def _bucket(request: Request) -> str:
        path = request.url.path
        if path == "/health":
            return "health"
        if path == "/preview/turn" and request.method == "POST":
            return "chat"
        if request.method == "POST" and (
            "/mcp" in path or path in ("/api/audit-brief", "/api/mcp-preview/call")
        ):
            return "mcp"
        return "general"

    def _limit_for(self, bucket: str) -> int:
        if bucket == "chat":
            return self.chat_per_ip
        if bucket == "mcp":
            return self.mcp_per_ip
        return self.general_per_ip

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        bucket = self._bucket(request)

        # Health probes must stay answerable even while the service is busy.
        if bucket == "health":
            await self.app(scope, receive, send)
            return

        ip = _get_remote_address(
            request,
            trusted_proxy_hops=self.trusted_proxy_hops,
            trust_proxy_headers=self.trust_proxy_headers,
            trusted_proxy_cidrs=self.trusted_proxy_cidrs,
        )
        key = f"{ip}:{bucket}"
        current = self._per_ip.get(key, 0)

        if self._inflight >= self.global_limit:
            await _too_many("server_busy")(scope, receive, send)
            return
        if current >= self._limit_for(bucket):
            await _too_many("client_concurrency_limit")(scope, receive, send)
            return

        self._inflight += 1
        self._per_ip[key] = current + 1
        try:
            await self.app(scope, receive, send)
        finally:
            self._inflight = max(0, self._inflight - 1)
            remaining = self._per_ip.get(key, 1) - 1
            if remaining <= 0:
                self._per_ip.pop(key, None)
            else:
                self._per_ip[key] = remaining


class RequestDeadlineMiddleware:
    """Apply an end-to-end deadline to non-streaming HTTP requests.

    ``asyncio.to_thread`` work cannot be cancelled, so this is an admission and
    response deadline, not preemption. It frees the connection and makes the
    failure visible instead of letting one request hold a slot forever. SSE
    turns have their own turn budget and are passed through.
    """

    _STREAM_PATHS = frozenset({"/preview/turn"})

    def __init__(self, app: ASGIApp, timeout_s: float = 45.0) -> None:
        self.app = app
        self.timeout_s = max(1.0, float(timeout_s))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        if request.url.path in self._STREAM_PATHS or request.url.path == "/health":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            async with asyncio.timeout(self.timeout_s):
                await self.app(scope, receive, tracking_send)
        except TimeoutError:
            log.warning("request deadline exceeded: %s %s", request.method, request.url.path)
            if not response_started:
                response = Response(
                    content=(
                        '{"message": "request_timeout", '
                        '"detail": "the request exceeded the server deadline"}'
                    ),
                    status_code=504,
                    media_type="application/json",
                )
                await response(scope, receive, send)


def register_concurrency_limits(app: Any) -> None:
    """Wire in-flight admission control and the request deadline."""
    settings = get_rate_limit_settings()
    app.add_middleware(
        ConcurrencyLimitMiddleware,
        global_limit=settings.global_concurrency,
        general_per_ip=settings.general_per_ip,
        chat_per_ip=settings.chat_per_ip,
        mcp_per_ip=settings.mcp_per_ip,
        trusted_proxy_hops=settings.trusted_proxy_hops,
        trust_proxy_headers=settings.trust_proxy_headers,
        trusted_proxy_cidrs=settings.trusted_proxy_cidrs,
    )
    app.add_middleware(
        RequestDeadlineMiddleware,
        timeout_s=settings.request_timeout_s,
    )
