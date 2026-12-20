"""Regression tests for the public-edge hardening (W1/W11)."""

from __future__ import annotations

import asyncio

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from nyaya.concurrency import ConcurrencyLimitMiddleware
from nyaya.http_app import _HealthSnapshotCache
from nyaya.ratelimit import RateLimitMiddleware, _get_remote_address


def _scope(*, client: tuple[str, int] | None, headers: dict[str, str] | None = None) -> dict:
    return {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(k.encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": client,
        "query_string": b"",
        "root_path": "",
        "scheme": "http",
    }


def test_xff_is_ignored_without_an_explicit_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NYAYA_TRUSTED_PROXY_HOPS", raising=False)
    monkeypatch.delenv("NYAYA_TRUST_PROXY_HEADERS", raising=False)
    from nyaya.config import get_rate_limit_settings

    get_rate_limit_settings.cache_clear()
    request = Request(_scope(client=("203.0.113.9", 5000), headers={"x-forwarded-for": "198.51.100.1"}))
    assert _get_remote_address(request) == "203.0.113.9"
    get_rate_limit_settings.cache_clear()


def test_xff_short_chain_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from nyaya.config import get_rate_limit_settings

    get_rate_limit_settings.cache_clear()
    request = Request(_scope(client=("127.0.0.1", 5000), headers={"x-forwarded-for": "203.0.113.9"}))
    # One element present, two hops expected: never clamp to the attacker value.
    assert _get_remote_address(request, trusted_proxy_hops=2) == "127.0.0.1"
    get_rate_limit_settings.cache_clear()


def test_xff_from_untrusted_peer_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    from nyaya.config import get_rate_limit_settings

    get_rate_limit_settings.cache_clear()
    request = Request(
        _scope(client=("198.51.100.9", 5000), headers={"x-forwarded-for": "203.0.113.9"})
    )
    assert (
        _get_remote_address(
            request,
            trusted_proxy_hops=1,
            trust_proxy_headers=True,
            trusted_proxy_cidrs=("10.0.0.0/8",),
        )
        == "198.51.100.9"
    )
    get_rate_limit_settings.cache_clear()


def test_xff_from_trusted_peer_uses_right_most_hop(monkeypatch: pytest.MonkeyPatch) -> None:
    from nyaya.config import get_rate_limit_settings

    get_rate_limit_settings.cache_clear()
    request = Request(
        _scope(
            client=("127.0.0.1", 5000),
            headers={"x-forwarded-for": "203.0.113.5, 198.51.100.1"},
        )
    )
    assert _get_remote_address(request, trusted_proxy_hops=1, trust_proxy_headers=True) == "198.51.100.1"
    assert _get_remote_address(request, trusted_proxy_hops=2, trust_proxy_headers=True) == "203.0.113.5"
    get_rate_limit_settings.cache_clear()


async def _asgi_status(
    app,
    path: str,
    *,
    host: str,
    origin: str | None = None,
    method: str = "GET",
) -> int:
    headers = [(b"host", host.encode())]
    if origin:
        headers.append((b"origin", origin.encode()))
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "headers": headers,
        "query_string": b"",
        "root_path": "",
        # Simulate the deployed bind (0.0.0.0): FastMCP must not trust the
        # listener address as an allowed host in that case.
        "server": ("0.0.0.0", 8000),
        "client": ("198.51.100.9", 5000),
        "scheme": "https",
    }
    await app(scope, receive, send)
    return next(m for m in sent if m["type"] == "http.response.start")["status"]


@pytest.mark.asyncio
async def test_evil_host_is_rejected_with_421() -> None:
    from nyaya.http_app import create_http_app
    from tests.test_tools_contract import _build_rich_memory_backend

    app = create_http_app(backend=_build_rich_memory_backend())
    assert await _asgi_status(app, "/health", host="evil.example") == 421
    assert await _asgi_status(app, "/health", host="nyaya.parag.tech") == 200


@pytest.mark.asyncio
async def test_cross_origin_post_is_rejected() -> None:
    from nyaya.http_app import create_http_app
    from tests.test_tools_contract import _build_rich_memory_backend

    app = create_http_app(backend=_build_rich_memory_backend())
    assert (
        await _asgi_status(
            app,
            "/preview/turn",
            host="nyaya.parag.tech",
            origin="https://evil.example",
            method="POST",
        )
        == 403
    )


def test_testserver_host_is_allowed() -> None:
    from nyaya.http_app import create_http_app
    from tests.test_tools_contract import _build_rich_memory_backend

    app = create_http_app(backend=_build_rich_memory_backend())
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200


def test_heavy_judgment_reads_use_a_small_bucket() -> None:
    async def ok(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/api/judgments", ok), Route("/api/acts", ok)])
    app.add_middleware(
        RateLimitMiddleware,
        read_per_min=100,
        mcp_per_min=100,
        analytics_per_min=100,
        chat_per_min=100,
        heavy_per_min=1,
        health_per_min=100,
        backend=None,
    )
    with TestClient(app) as client:
        assert client.get("/api/judgments?tier=high_court").status_code == 200
        assert client.get("/api/judgments?tier=high_court").status_code == 429
        # Supreme Court reads stay on the cheap read bucket.
        assert client.get("/api/judgments?tier=sc").status_code == 200


@pytest.mark.asyncio
async def test_health_snapshot_single_flight() -> None:
    calls = 0

    def collect() -> tuple[dict, dict]:
        nonlocal calls
        calls += 1
        return {"judgments": 1}, {"sqlite_core": "ok"}

    cache = _HealthSnapshotCache(ttl_s=60)
    results = await asyncio.gather(*(cache.get(collect) for _ in range(50)))
    assert all(result == ({"judgments": 1}, {"sqlite_core": "ok"}, "healthy") for result in results)
    assert calls == 1


@pytest.mark.asyncio
async def test_concurrency_limit_rejects_instead_of_queueing() -> None:
    gate = asyncio.Event()

    async def slow(_request: Request) -> JSONResponse:
        await gate.wait()
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/api/slow", slow)])
    app.add_middleware(
        ConcurrencyLimitMiddleware,
        global_limit=10,
        general_per_ip=1,
        chat_per_ip=1,
        mcp_per_ip=1,
    )

    messages: list[list[dict]] = [[], []]

    async def call(index: int) -> None:
        sent: list[dict] = messages[index]

        async def receive() -> dict:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/slow",
            "raw_path": b"/api/slow",
            "headers": [(b"host", b"testserver")],
            "query_string": b"",
            "root_path": "",
            "client": ("198.51.100.9", 5000),
            "scheme": "http",
        }
        await app(scope, receive, send)

    first = asyncio.create_task(call(0))
    await asyncio.sleep(0.05)
    await call(1)
    gate.set()
    await first

    statuses = sorted(
        message["status"]
        for sent in messages
        for message in sent
        if message["type"] == "http.response.start"
    )
    assert statuses == [200, 429]


def test_direct_bind_refused_without_explicit_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """F4: binding 0.0.0.0 with no trusted proxy must be an explicit opt-in."""
    from nyaya.cli import main
    from nyaya.config import get_rate_limit_settings, get_settings

    monkeypatch.delenv("NYAYA_ALLOW_DIRECT_EXPOSURE", raising=False)
    monkeypatch.setenv("NYAYA_TRUSTED_PROXY_HOPS", "0")
    get_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    try:
        assert main(["--transport", "http", "--host", "0.0.0.0"]) == 2
    finally:
        get_settings.cache_clear()
        get_rate_limit_settings.cache_clear()


@pytest.mark.asyncio
async def test_loopback_exemption_is_health_only() -> None:
    """F36: a loopback peer without XFF is still rate limited off /health."""
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    from nyaya.ratelimit import RateLimitMiddleware

    async def ok(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/api/acts", ok), Route("/health", ok)])
    app.add_middleware(
        RateLimitMiddleware,
        read_per_min=1,
        health_per_min=1,
        mcp_per_min=1,
        analytics_per_min=1,
        chat_per_min=1,
        heavy_per_min=1,
        trusted_proxy_hops=0,
    )

    async def call(path: str) -> int:
        sent: list[dict] = []

        async def receive() -> dict:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
            "headers": [(b"host", b"testserver")],
            "query_string": b"",
            "root_path": "",
            "client": ("127.0.0.1", 5000),
            "server": ("127.0.0.1", 8000),
            "scheme": "http",
        }
        await app(scope, receive, send)
        return next(m for m in sent if m["type"] == "http.response.start")["status"]

    assert await call("/api/acts") == 200
    assert await call("/api/acts") == 429  # not exempt even though peer is loopback
    assert await call("/health") == 200
    assert await call("/health") == 200  # health probes stay exempt
