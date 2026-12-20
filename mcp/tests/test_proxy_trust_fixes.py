"""Unit tests for H9 proxy-header trust hardening in ratelimit and security_headers."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Message, Scope

from nyaya.config import get_rate_limit_settings, get_settings
from nyaya.ratelimit import InMemoryBackend, RateLimitMiddleware, _get_remote_address
from nyaya.security_headers import SecurityHeadersMiddleware, _is_https_request


@pytest.fixture(autouse=True)
def _reset_proxy_env(monkeypatch: pytest.MonkeyPatch):
    for key in (
        "RAILWAY_ENVIRONMENT",
        "NYAYA_TRUSTED_PROXY_HOPS",
        "NYAYA_TRUST_PROXY_HEADERS",
        "NYAYA_TRUSTED_PROXY_CIDRS",
    ):
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    yield
    get_settings.cache_clear()
    get_rate_limit_settings.cache_clear()


def _make_scope(
    *,
    peer: str | None = "127.0.0.1",
    scheme: str = "http",
    path: str = "/api/test",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Scope:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": headers or [],
        "client": (peer, 50000) if peer is not None else None,
        "server": ("127.0.0.1", 8000),
    }


async def _run_asgi(app: Any, scope: Scope) -> tuple[int, dict[str, str]]:
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start["headers"]}
    return start["status"], headers


def _ok_app() -> Starlette:
    async def ok(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    return Starlette(routes=[Route("/api/test", ok)])


@pytest.mark.asyncio
async def test_trust_headers_zero_with_hops_one_ignores_xff_and_xfp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NYAYA_TRUST_PROXY_HEADERS", "0")
    monkeypatch.setenv("NYAYA_TRUSTED_PROXY_HOPS", "1")
    get_rate_limit_settings.cache_clear()

    scope = _make_scope(
        peer="127.0.0.1",
        headers=[
            (b"x-forwarded-for", b"203.0.113.42"),
            (b"x-forwarded-proto", b"https"),
        ],
    )
    assert _get_remote_address(Request(scope)) == "127.0.0.1"
    assert _is_https_request(scope, 1) is False

    app = _ok_app()
    app.add_middleware(SecurityHeadersMiddleware)
    status, headers = await _run_asgi(app, scope)
    assert status == 200
    assert "strict-transport-security" not in headers

    rl_app = _ok_app()
    rl_app.add_middleware(RateLimitMiddleware, read_per_min=1, backend=InMemoryBackend())
    s1, _ = await _run_asgi(
        rl_app,
        _make_scope(peer="10.0.0.2", headers=[(b"x-forwarded-for", b"203.0.113.1")]),
    )
    s2, _ = await _run_asgi(
        rl_app,
        _make_scope(peer="10.0.0.2", headers=[(b"x-forwarded-for", b"203.0.113.2")]),
    )
    assert s1 == 200
    assert s2 == 429


@pytest.mark.asyncio
async def test_trust_headers_one_with_hops_zero_ignores_xff_and_xfp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NYAYA_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("NYAYA_TRUSTED_PROXY_HOPS", "0")
    get_rate_limit_settings.cache_clear()

    scope = _make_scope(
        peer="127.0.0.1",
        headers=[
            (b"x-forwarded-for", b"203.0.113.42"),
            (b"x-forwarded-proto", b"https"),
        ],
    )
    assert _get_remote_address(Request(scope)) == "127.0.0.1"
    assert _is_https_request(scope, 0) is False

    app = _ok_app()
    app.add_middleware(SecurityHeadersMiddleware)
    status, headers = await _run_asgi(app, scope)
    assert status == 200
    assert "strict-transport-security" not in headers


@pytest.mark.asyncio
async def test_untrusted_peer_cidr_ignores_spoofed_headers_and_logs_only_when_present(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("NYAYA_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("NYAYA_TRUSTED_PROXY_HOPS", "1")
    monkeypatch.setenv("NYAYA_TRUSTED_PROXY_CIDRS", "10.0.0.0/8,127.0.0.0/8")
    get_rate_limit_settings.cache_clear()

    caplog.set_level(logging.WARNING)
    plain_scope = _make_scope(peer="198.51.100.99", headers=[])
    assert _get_remote_address(Request(plain_scope)) == "198.51.100.99"
    assert _is_https_request(plain_scope, 1) is False
    assert caplog.records == []

    spoofed_scope = _make_scope(
        peer="198.51.100.99",
        headers=[
            (b"x-forwarded-for", b"203.0.113.42"),
            (b"x-forwarded-proto", b"https"),
        ],
    )
    assert _get_remote_address(Request(spoofed_scope)) == "198.51.100.99"
    assert _is_https_request(spoofed_scope, 1) is False
    assert any("X-Forwarded-For" in r.message for r in caplog.records)
    assert any("X-Forwarded-Proto" in r.message for r in caplog.records)

    app = _ok_app()
    app.add_middleware(SecurityHeadersMiddleware)
    status, headers = await _run_asgi(app, spoofed_scope)
    assert status == 200
    assert "strict-transport-security" not in headers


@pytest.mark.asyncio
async def test_trusted_peer_cidr_honors_xff_hop_peeling_and_xfp_hsts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NYAYA_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("NYAYA_TRUSTED_PROXY_HOPS", "1")
    monkeypatch.setenv("NYAYA_TRUSTED_PROXY_CIDRS", "10.0.0.0/8")
    get_rate_limit_settings.cache_clear()

    scope_1 = _make_scope(
        peer="10.1.2.3",
        headers=[
            (b"x-forwarded-for", b"192.0.2.10, 198.51.100.20"),
            (b"x-forwarded-proto", b"http, https"),
        ],
    )
    assert _get_remote_address(Request(scope_1)) == "198.51.100.20"
    assert _is_https_request(scope_1, 1) is True

    app = _ok_app()
    app.add_middleware(SecurityHeadersMiddleware)
    status, headers = await _run_asgi(app, scope_1)
    assert status == 200
    assert headers.get("strict-transport-security") == "max-age=31536000; includeSubDomains"

    # Two trusted hops peel one more entry from the right.
    monkeypatch.setenv("NYAYA_TRUSTED_PROXY_HOPS", "2")
    get_rate_limit_settings.cache_clear()
    assert _get_remote_address(Request(scope_1)) == "192.0.2.10"
    assert _is_https_request(scope_1, 2) is False

    # Short chains fail closed instead of clamping to the left-most entry.
    short_scope = _make_scope(
        peer="10.1.2.3",
        headers=[
            (b"x-forwarded-for", b"203.0.113.7"),
            (b"x-forwarded-proto", b"https"),
        ],
    )
    assert _get_remote_address(Request(short_scope)) == "10.1.2.3"
    assert _is_https_request(short_scope, 2) is False

    # Repeated X-Forwarded-Proto headers are concatenated in order before peeling.
    repeated_xfp_scope = _make_scope(
        peer="10.1.2.3",
        headers=[
            (b"x-forwarded-proto", b"https"),
            (b"x-forwarded-proto", b"http"),
        ],
    )
    assert _is_https_request(repeated_xfp_scope, 1) is False
    assert _is_https_request(repeated_xfp_scope, 2) is True


@pytest.mark.asyncio
async def test_railway_default_enables_one_hop_and_respects_explicit_disable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    get_settings.cache_clear()
    get_rate_limit_settings.cache_clear()

    s = get_settings()
    rl = get_rate_limit_settings()
    assert s.trusted_proxy_hops == 1
    assert s.trust_proxy_headers is True
    assert rl.trusted_proxy_hops == 1
    assert rl.trust_proxy_headers is True

    # Peer in Railway/CGNAT range is trusted by default.
    trusted_scope = _make_scope(
        peer="100.64.0.10",
        headers=[
            (b"x-forwarded-for", b"203.0.113.55"),
            (b"x-forwarded-proto", b"https"),
        ],
    )
    assert _get_remote_address(Request(trusted_scope)) == "203.0.113.55"
    app = _ok_app()
    app.add_middleware(SecurityHeadersMiddleware)
    _, headers = await _run_asgi(app, trusted_scope)
    assert "max-age=31536000" in headers.get("strict-transport-security", "")

    # Public peer outside DEFAULT_TRUSTED_PROXY_CIDRS is still ignored.
    public_scope = _make_scope(
        peer="198.51.100.77",
        headers=[
            (b"x-forwarded-for", b"203.0.113.55"),
            (b"x-forwarded-proto", b"https"),
        ],
    )
    assert _get_remote_address(Request(public_scope)) == "198.51.100.77"
    _, pub_headers = await _run_asgi(app, public_scope)
    assert "strict-transport-security" not in pub_headers

    # Explicit NYAYA_TRUST_PROXY_HEADERS=0 overrides Railway's default even with hops=1.
    monkeypatch.setenv("NYAYA_TRUST_PROXY_HEADERS", "0")
    get_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    assert get_rate_limit_settings().trusted_proxy_hops == 1
    assert get_rate_limit_settings().trust_proxy_headers is False
    assert _get_remote_address(Request(trusted_scope)) == "100.64.0.10"
    _, off_headers = await _run_asgi(app, trusted_scope)
    assert "strict-transport-security" not in off_headers


@pytest.mark.asyncio
async def test_native_https_scheme_and_explicit_empty_cidrs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Direct HTTPS scheme emits HSTS even when proxy headers are disabled.
    monkeypatch.setenv("NYAYA_TRUST_PROXY_HEADERS", "0")
    monkeypatch.setenv("NYAYA_TRUSTED_PROXY_HOPS", "0")
    get_rate_limit_settings.cache_clear()
    https_scope = _make_scope(peer="198.51.100.9", scheme="https")
    assert _is_https_request(https_scope, 0) is True

    app = _ok_app()
    app.add_middleware(SecurityHeadersMiddleware)
    _, headers = await _run_asgi(app, https_scope)
    assert "max-age=31536000" in headers.get("strict-transport-security", "")

    # Explicit empty CIDR allowlist opts out of peer CIDR matching when headers are trusted.
    monkeypatch.setenv("NYAYA_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("NYAYA_TRUSTED_PROXY_HOPS", "1")
    monkeypatch.setenv("NYAYA_TRUSTED_PROXY_CIDRS", "")
    get_rate_limit_settings.cache_clear()
    scope = _make_scope(
        peer="198.51.100.9",
        headers=[
            (b"x-forwarded-for", b"203.0.113.8"),
            (b"x-forwarded-proto", b"https"),
        ],
    )
    assert _get_remote_address(Request(scope)) == "203.0.113.8"
    assert _is_https_request(scope, 1) is True


@pytest.mark.asyncio
async def test_security_headers_middleware_explicit_kwargs_override_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NYAYA_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("NYAYA_TRUSTED_PROXY_HOPS", "1")
    monkeypatch.setenv("NYAYA_TRUSTED_PROXY_CIDRS", "10.0.0.0/8")
    get_rate_limit_settings.cache_clear()

    scope = _make_scope(peer="10.0.0.1", headers=[(b"x-forwarded-proto", b"https")])
    app_off = _ok_app()
    app_off.add_middleware(
        SecurityHeadersMiddleware,
        trusted_proxy_hops=1,
        trust_proxy_headers=False,
    )
    _, h_off = await _run_asgi(app_off, scope)
    assert "strict-transport-security" not in h_off

    app_cidr = _ok_app()
    app_cidr.add_middleware(
        SecurityHeadersMiddleware,
        trusted_proxy_hops=1,
        trust_proxy_headers=True,
        trusted_proxy_cidrs=("192.168.0.0/16",),
    )
    _, h_cidr = await _run_asgi(app_cidr, scope)
    assert "strict-transport-security" not in h_cidr
