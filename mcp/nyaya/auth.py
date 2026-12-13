"""Operator API-key authentication for capability-gated HTTP endpoints.

The hosted product is public by default. Expensive or credential-spending
capabilities (preview LLM turns, live docket queries) and an optional fully
private API mode can require an operator-issued key. The key is never embedded
in the static SPA; private mode is an explicit operator choice.

Accepted headers: ``X-Nyaya-API-Key`` or ``Authorization: Bearer <key>``.
Comparison is constant-time. The authenticated state is exposed to tool code
through a context variable so capability checks do not need to thread a request
object through FastMCP.
"""

from __future__ import annotations

import hmac
import logging
from contextvars import ContextVar

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import get_settings

log = logging.getLogger("nyaya.auth")

operator_authenticated: ContextVar[bool] = ContextVar(
    "operator_authenticated", default=False
)
is_http_request: ContextVar[bool] = ContextVar("is_http_request", default=False)

# API paths protected when NYAYA_REQUIRE_API_KEY=1. Static SPA assets stay
# public so the front door and its documentation remain reachable.
_PROTECTED_PREFIXES = ("/api/", "/mcp", "/preview/")
_PROTECTED_EXACT = {"/api", "/mcp"}


def _is_protected_path(path: str) -> bool:
    if path in _PROTECTED_EXACT:
        return True
    return any(path.startswith(prefix) for prefix in _PROTECTED_PREFIXES)


def _supplied_key(request: Request) -> str | None:
    header = request.headers.get("x-nyaya-api-key")
    if header and header.strip():
        return header.strip()
    authorization = request.headers.get("authorization") or ""
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return None


def _unauthorized(message: str, *, status_code: int = 401) -> JSONResponse:
    return JSONResponse(
        {
            "message": message,
            "detail": (
                "This capability requires an operator API key."
                if status_code == 401
                else "Operator authentication is not configured on this server."
            ),
        },
        status_code=status_code,
    )


class OperatorAuthMiddleware:
    """Authenticate operator-key requests and expose the result to tools."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        settings = get_settings()
        configured = settings.operator_api_key
        supplied = _supplied_key(request)
        authenticated = bool(
            configured and supplied and hmac.compare_digest(configured, supplied)
        )
        auth_token = operator_authenticated.set(authenticated)
        http_token = is_http_request.set(True)
        try:
            path = request.url.path
            preview_private = path == "/preview/turn" and not settings.preview_public
            needs_key = (settings.require_api_key and _is_protected_path(path)) or preview_private
            if needs_key:
                if not configured:
                    response = _unauthorized(
                        "operator_auth_unconfigured", status_code=503
                    )
                    await response(scope, receive, send)
                    return
                if not authenticated:
                    response = _unauthorized("unauthorized")
                    await response(scope, receive, send)
                    return
            await self.app(scope, receive, send)
        finally:
            operator_authenticated.reset(auth_token)
            is_http_request.reset(http_token)
