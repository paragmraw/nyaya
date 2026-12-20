"""Rate-limiting and streaming body-size-cap middleware for the Nyaya v2.2 ASGI app.

Hardened against:
1. Spoofed left-most ``X-Forwarded-For`` headers (parses right-to-left using
   ``trusted_proxy_hops``, defaulting to 0 outside Railway / 1 when
   ``RAILWAY_ENVIRONMENT`` is set; honoured only when ``trust_proxy_headers``
   is truthy, ``trusted_proxy_hops > 0``, and the peer matches
   ``trusted_proxy_cidrs``).
2. Unbounded in-memory IP counter growth (``InMemoryBackend`` uses an LRU
   ``OrderedDict`` capped at ``max_keys`` with expired-window eviction).
3. Malformed/negative ``Content-Length`` headers (returns ``400`` instead of ``500``).
4. Chunked-transfer body-size bypasses (``BodySizeLimitMiddleware`` counts
   streamed ``http.request`` bytes even when ``Content-Length`` is omitted).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import threading
import time
from collections import OrderedDict
from typing import Any, NamedTuple, Protocol

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import _redact_url, get_rate_limit_settings, get_settings

log = logging.getLogger("nyaya.ratelimit")

_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
DEFAULT_MAX_KEYS = 50_000


def _peer_is_trusted(peer: str, cidrs: tuple[str, ...]) -> bool:
    """Return True when the socket peer is inside a configured proxy network."""
    if not cidrs:
        # Explicit opt-in with no CIDR allowlist: trust the peer because the
        # operator enabled proxy-header trust and configured a hop count; safe
        # by default because hops default to 0 and trust_proxy_headers defaults
        # to False outside Railway.
        return True
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    for cidr in cidrs:
        try:
            if address in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            continue
    return False


def _resolve_proxy_trust(
    *,
    trusted_proxy_hops: int | None = None,
    trust_proxy_headers: bool | None = None,
    trusted_proxy_cidrs: tuple[str, ...] | None = None,
) -> tuple[int, bool, tuple[str, ...]]:
    """Resolve effective ``(hops, trust_headers, cidrs)`` from overrides or settings."""
    settings = get_rate_limit_settings()
    hops = (
        settings.trusted_proxy_hops
        if trusted_proxy_hops is None
        else max(0, int(trusted_proxy_hops))
    )
    trust_headers = (
        settings.trust_proxy_headers
        if trust_proxy_headers is None
        else bool(trust_proxy_headers)
    )
    cidrs = (
        settings.trusted_proxy_cidrs
        if trusted_proxy_cidrs is None
        else tuple(trusted_proxy_cidrs)
    )
    return hops, trust_headers, cidrs


def _get_remote_address(
    request: Request,
    *,
    trusted_proxy_hops: int | None = None,
    trust_proxy_headers: bool | None = None,
    trusted_proxy_cidrs: tuple[str, ...] | None = None,
) -> str:
    """Extract the client IP, honouring X-Forwarded-For only from a trusted proxy.

    Defaults are fail-safe: hops=0 and trust_proxy_headers=False mean the header
    is ignored and the socket peer is the key. Proxy headers are honoured only
    when ``trust_proxy_headers`` is truthy AND ``trusted_proxy_hops > 0`` AND the
    immediate peer is in ``trusted_proxy_cidrs`` (when configured) AND the header
    carries at least ``hops`` entries. A shorter chain is ignored instead of
    clamping to the attacker-controlled left-most element.
    """
    hops, trust_headers, cidrs = _resolve_proxy_trust(
        trusted_proxy_hops=trusted_proxy_hops,
        trust_proxy_headers=trust_proxy_headers,
        trusted_proxy_cidrs=trusted_proxy_cidrs,
    )
    peer = request.client.host if request.client else "unknown"

    if hops <= 0 or not trust_headers:
        return peer

    raw_headers = request.headers.getlist("x-forwarded-for")
    if not raw_headers:
        return peer
    parts = [p.strip() for hdr in raw_headers for p in hdr.split(",") if p.strip()]
    if len(parts) < hops:
        return peer
    if not _peer_is_trusted(peer, cidrs):
        log.warning(
            "Ignoring X-Forwarded-For from untrusted peer %s (not in trusted proxy CIDRs)",
            peer,
        )
        return peer
    candidate = parts[len(parts) - hops]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return peer


class RateLimitDecision(NamedTuple):
    """Outcome of a rate-limit check."""

    limited: bool
    retry_after_s: float


class RateLimitBackend(Protocol):
    """Abstract rate-limit counter backend."""

    needs_thread: bool

    def is_limited(self, key: str, limit: int, window_seconds: float = 60.0) -> bool: ...

    def check(self, key: str, limit: int, window_seconds: float = 60.0) -> RateLimitDecision: ...


class InMemoryBackend:
    """Per-worker in-memory fixed-window counter with bounded LRU eviction."""

    needs_thread = False

    def __init__(self, max_keys: int = DEFAULT_MAX_KEYS) -> None:
        self.max_keys = max(1, int(max_keys))
        self._lock = threading.Lock()
        self._counts: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _evict_if_needed(self, now: float, window_seconds: float) -> None:
        if len(self._counts) < self.max_keys:
            return
        # First pass: drop expired windows from oldest side
        expired_keys: list[str] = []
        for k, v in self._counts.items():
            if now - float(v["window"]) > window_seconds:
                expired_keys.append(k)
            if len(self._counts) - len(expired_keys) < self.max_keys:
                break
        for k in expired_keys:
            self._counts.pop(k, None)
        # Second pass: strict LRU eviction of oldest keys
        while len(self._counts) >= self.max_keys:
            self._counts.popitem(last=False)

    def _check_inner(
        self,
        key: str,
        limit: int,
        window_seconds: float,
    ) -> RateLimitDecision:
        now = time.time()
        with self._lock:
            entry = self._counts.get(key)
            if entry is None:
                self._evict_if_needed(now, window_seconds)
                entry = {"count": 0, "window": now}
                self._counts[key] = entry
            else:
                self._counts.move_to_end(key)
                if now - float(entry["window"]) > window_seconds:
                    entry["count"] = 0
                    entry["window"] = now

            if int(entry["count"]) >= limit:
                retry_after = max(0.0, float(entry["window"]) + window_seconds - now)
                return RateLimitDecision(True, retry_after)
            entry["count"] = int(entry["count"]) + 1
            return RateLimitDecision(False, 0.0)

    def is_limited(self, key: str, limit: int, window_seconds: float = 60.0) -> bool:
        return self._check_inner(key, limit, window_seconds).limited

    def check(self, key: str, limit: int, window_seconds: float = 60.0) -> RateLimitDecision:
        return self._check_inner(key, limit, window_seconds)


class RedisBackend:
    """Redis-backed fixed-window counter (strict global limits across workers)."""

    needs_thread = True

    def __init__(self, redis_url: str) -> None:
        import redis  # type: ignore[import-untyped]

        self._redis = redis.from_url(redis_url, decode_responses=True)

    def _check_inner(self, key: str, limit: int, window_seconds: float) -> RateLimitDecision:
        now = int(time.time())
        win_s = max(1, int(window_seconds))
        window_index = now // win_s
        window_start = window_index * win_s
        window_key = f"rl:{key}:{window_index}"
        pipe = self._redis.pipeline()
        pipe.incr(window_key)
        pipe.expire(window_key, win_s + 1)
        count, _ = pipe.execute()
        if int(count) > limit:
            retry_after = max(0.0, window_start + win_s - now)
            return RateLimitDecision(True, retry_after)
        return RateLimitDecision(False, 0.0)

    def is_limited(self, key: str, limit: int, window_seconds: float = 60.0) -> bool:
        return self._check_inner(key, limit, window_seconds).limited

    def check(self, key: str, limit: int, window_seconds: float = 60.0) -> RateLimitDecision:
        return self._check_inner(key, limit, window_seconds)


def _create_backend() -> RateLimitBackend:
    """Create a rate-limit backend based on settings."""
    settings = get_settings()
    if settings.redis_url:
        try:
            backend = RedisBackend(settings.redis_url)
            log.info("Rate limiting: Redis backend enabled (%s)", _redact_url(settings.redis_url))
            return backend
        except ImportError:
            log.warning(
                "REDIS_URL is set but the 'redis' package is not installed. "
                "Falling back to in-memory rate limiting."
            )
    return InMemoryBackend()


class RateLimitMiddleware:
    """Per-IP fixed-window rate limiter with pluggable backend (pure ASGI)."""

    def __init__(
        self,
        app: ASGIApp,
        read_per_min: int = 120,
        mcp_per_min: int = 30,
        analytics_per_min: int = 20,
        chat_per_min: int = 15,
        heavy_per_min: int = 20,
        health_per_min: int = 120,
        trusted_proxy_hops: int | None = None,
        trust_proxy_headers: bool | None = None,
        trusted_proxy_cidrs: tuple[str, ...] | None = None,
        backend: RateLimitBackend | None = None,
    ) -> None:
        self.app = app
        self.read_per_min = read_per_min
        self.mcp_per_min = mcp_per_min
        self.analytics_per_min = analytics_per_min
        self.chat_per_min = chat_per_min
        self.heavy_per_min = heavy_per_min
        self.health_per_min = health_per_min
        self.trusted_proxy_hops = trusted_proxy_hops
        self.trust_proxy_headers = trust_proxy_headers
        self.trusted_proxy_cidrs = trusted_proxy_cidrs
        self._backend = backend or InMemoryBackend()
        self._fallback = InMemoryBackend()
        self._redis_failed = False

    def _is_mcp_request(self, request: Request) -> bool:
        return (
            "/mcp" in request.url.path
            or request.url.path in ("/api/audit-brief", "/api/mcp-preview/call")
        ) and request.method == "POST"

    def _is_analytics_request(self, request: Request) -> bool:
        return request.url.path.startswith("/api/analytics")

    def _is_heavy_request(self, request: Request) -> bool:
        """Cold-tier judgment reads are charged to the heavy bucket."""
        if request.url.path != "/api/judgments":
            return False
        tier = (request.query_params.get("tier") or "supreme_court").strip().lower()
        return tier in {"hc", "high_court", "tribunal", "district", "district_court", "all"}

    def _is_chat_request(self, request: Request) -> bool:
        return request.url.path.startswith("/preview") and request.method == "POST"

    def _is_health_request(self, request: Request) -> bool:
        return request.url.path == "/health"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        ip = _get_remote_address(
            request,
            trusted_proxy_hops=self.trusted_proxy_hops,
            trust_proxy_headers=self.trust_proxy_headers,
            trusted_proxy_cidrs=self.trusted_proxy_cidrs,
        )

        # Only the internal health probe is exempt from rate limiting. A bare
        # loopback peer used to exempt every path, which silently disabled all
        # per-IP limits whenever a same-host proxy omitted X-Forwarded-For.
        if (
            self._is_health_request(request)
            and not request.headers.get("x-forwarded-for")
            and ip in _LOOPBACK
        ):
            await self.app(scope, receive, send)
            return

        if self._is_health_request(request):
            bucket = "health"
            limit = self.health_per_min
        elif self._is_chat_request(request):
            bucket = "chat"
            limit = self.chat_per_min
        elif self._is_analytics_request(request):
            bucket = "analytics"
            limit = self.analytics_per_min
        elif self._is_heavy_request(request):
            bucket = "heavy"
            limit = self.heavy_per_min
        elif self._is_mcp_request(request):
            bucket = "mcp"
            limit = self.mcp_per_min
        else:
            bucket = "read"
            limit = self.read_per_min

        key = f"{ip}:{bucket}"
        backend = self._fallback if self._redis_failed else self._backend
        try:
            decision: RateLimitDecision
            if backend.needs_thread:
                decision = await asyncio.to_thread(backend.check, key, limit)
            else:
                decision = backend.check(key, limit)
        except Exception:
            if not self._redis_failed:
                log.warning(
                    "Rate-limit backend failed (likely Redis unreachable). "
                    "Falling back to in-memory rate limiting.",
                    exc_info=True,
                )
                self._redis_failed = True
            decision = self._fallback.check(key, limit)

        if decision.limited:
            response = Response(
                content=(
                    '{"message": "rate_limited", '
                    '"detail": "too many requests; retry after the interval in Retry-After"}'
                ),
                status_code=429,
                media_type="application/json",
                headers={"Retry-After": str(max(1, math.ceil(decision.retry_after_s)))},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


class _BodyTooLargeError(BaseException):
    """Internal sentinel raised when streamed request body exceeds max_bytes."""


class BodySizeLimitMiddleware:
    """Reject requests with a body larger than ``max_bytes`` (pure ASGI).

    1. Validates ``Content-Length`` if present (non-numeric or negative -> 400;
       above ``max_bytes`` -> 413).
    2. Wraps ``receive`` to count streamed ``http.request`` bytes so chunked
       requests without ``Content-Length`` cannot bypass the cap.
    """

    def __init__(self, app: ASGIApp, max_bytes: int = 1_048_576) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_length = next(
            (
                v.decode("latin-1")
                for k, v in (scope.get("headers") or [])
                if k.lower() == b"content-length"
            ),
            None,
        )
        if content_length is not None:
            try:
                parsed_len = int(content_length.strip())
            except ValueError:
                bad_resp = Response(
                    content=(
                        '{"message": "invalid_content_length", '
                        '"detail": "Content-Length must be a non-negative integer"}'
                    ),
                    status_code=400,
                    media_type="application/json",
                )
                await bad_resp(scope, receive, send)
                return
            if parsed_len < 0:
                bad_resp = Response(
                    content=(
                        '{"message": "invalid_content_length", '
                        '"detail": "Content-Length must be a non-negative integer"}'
                    ),
                    status_code=400,
                    media_type="application/json",
                )
                await bad_resp(scope, receive, send)
                return
            if parsed_len > self.max_bytes:
                too_large = Response(
                    content=(
                        '{"message": "request_too_large", '
                        '"detail": "request body exceeds the size limit"}'
                    ),
                    status_code=413,
                    media_type="application/json",
                )
                await too_large(scope, receive, send)
                return

        seen_bytes = 0
        response_started = False

        async def counting_receive() -> Message:
            nonlocal seen_bytes
            message = await receive()
            if message["type"] == "http.request":
                chunk = message.get("body", b"") or b""
                seen_bytes += len(chunk)
                if seen_bytes > self.max_bytes:
                    raise _BodyTooLargeError()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, tracking_send)
        except _BodyTooLargeError:
            if not response_started:
                too_large = Response(
                    content=(
                        '{"message": "request_too_large", '
                        '"detail": "request body exceeds the size limit"}'
                    ),
                    status_code=413,
                    media_type="application/json",
                )
                await too_large(scope, receive, send)


MaxBodySizeMiddleware = BodySizeLimitMiddleware


def register_rate_limiting(app: Any) -> None:
    """Wire the rate-limit and body-size middleware into the Starlette app."""
    settings = get_rate_limit_settings()
    backend = _create_backend()

    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.body_size_max_bytes)
    app.add_middleware(
        RateLimitMiddleware,
        read_per_min=settings.read_per_min,
        mcp_per_min=settings.mcp_per_min,
        analytics_per_min=settings.analytics_per_min,
        chat_per_min=settings.chat_per_min,
        heavy_per_min=settings.heavy_per_min,
        health_per_min=settings.health_per_min,
        trusted_proxy_hops=settings.trusted_proxy_hops,
        trust_proxy_headers=settings.trust_proxy_headers,
        trusted_proxy_cidrs=settings.trusted_proxy_cidrs,
        backend=backend,
    )

    log.info(
        "Rate limiting enabled: %d req/min/IP (reads), %d req/min/IP (MCP), "
        "%d req/min/IP (analytics), %d req/min/IP (heavy), %d req/min/IP (chat), "
        "%d req/min/IP (health), %d byte body cap",
        settings.read_per_min,
        settings.mcp_per_min,
        settings.analytics_per_min,
        settings.heavy_per_min,
        settings.chat_per_min,
        settings.health_per_min,
        settings.body_size_max_bytes,
    )
