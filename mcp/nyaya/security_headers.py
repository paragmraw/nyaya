"""Security headers middleware for the Nyaya v2.2 ASGI app.

Sets standard security headers on every HTTP response:
- Content-Security-Policy
- X-Frame-Options: DENY
- X-Content-Type-Options: nosniff
- Referrer-Policy: strict-origin-when-cross-origin
- Permissions-Policy: camera=(), microphone=(), geolocation=()
- Cross-Origin-Opener-Policy: same-origin
- Cross-Origin-Resource-Policy: same-origin
- Strict-Transport-Security: HSTS over HTTPS or trusted X-Forwarded-Proto=https
"""

from __future__ import annotations

import logging

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .ratelimit import (
    BodySizeLimitMiddleware as MaxBodySizeMiddleware,
)
from .ratelimit import (
    _peer_is_trusted,
    _resolve_proxy_trust,
)

log = logging.getLogger("nyaya.security_headers")

__all__ = ["MaxBodySizeMiddleware", "SecurityHeadersMiddleware"]

_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

_SECURITY_HEADERS = {
    "Content-Security-Policy": _CSP,
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def _is_https_request(
    scope: Scope,
    trusted_proxy_hops: int,
    *,
    trust_proxy_headers: bool | None = None,
    trusted_proxy_cidrs: tuple[str, ...] | None = None,
) -> bool:
    if scope.get("scheme") == "https":
        return True
    hops, trust_headers, cidrs = _resolve_proxy_trust(
        trusted_proxy_hops=trusted_proxy_hops,
        trust_proxy_headers=trust_proxy_headers,
        trusted_proxy_cidrs=trusted_proxy_cidrs,
    )
    if hops <= 0 or not trust_headers:
        return False
    raw_protos = [
        v.decode("latin-1")
        for k, v in (scope.get("headers") or [])
        if k.lower() == b"x-forwarded-proto"
    ]
    if not raw_protos:
        return False
    protos = [p.strip().lower() for raw in raw_protos for p in raw.split(",") if p.strip()]
    if len(protos) < hops:
        return False
    client = scope.get("client")
    peer = client[0] if client else "unknown"
    if not _peer_is_trusted(peer, cidrs):
        log.warning(
            "Ignoring X-Forwarded-Proto from untrusted peer %s (not in trusted proxy CIDRs)",
            peer,
        )
        return False
    return protos[len(protos) - hops] == "https"


class SecurityHeadersMiddleware:
    """Add security headers to every HTTP response (pure ASGI)."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        trusted_proxy_hops: int | None = None,
        trust_proxy_headers: bool | None = None,
        trusted_proxy_cidrs: tuple[str, ...] | None = None,
    ) -> None:
        self.app = app
        self.trusted_proxy_hops = trusted_proxy_hops
        self.trust_proxy_headers = trust_proxy_headers
        self.trusted_proxy_cidrs = trusted_proxy_cidrs

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        hops, trust_headers, cidrs = _resolve_proxy_trust(
            trusted_proxy_hops=self.trusted_proxy_hops,
            trust_proxy_headers=self.trust_proxy_headers,
            trusted_proxy_cidrs=self.trusted_proxy_cidrs,
        )
        is_https = _is_https_request(
            scope,
            hops,
            trust_proxy_headers=trust_headers,
            trusted_proxy_cidrs=cidrs,
        )

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for key, value in _SECURITY_HEADERS.items():
                    headers.setdefault(key, value)
                if is_https:
                    headers.setdefault(
                        "Strict-Transport-Security",
                        "max-age=31536000; includeSubDomains",
                    )
            await send(message)

        await self.app(scope, receive, send_with_headers)
