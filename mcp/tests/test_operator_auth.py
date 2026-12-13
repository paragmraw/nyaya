"""Operator API-key capability gate (W13 foundation)."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from nyaya.config import get_rate_limit_settings, get_settings


@pytest.fixture(autouse=True)
def _clear_settings() -> None:
    get_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    yield
    get_settings.cache_clear()
    get_rate_limit_settings.cache_clear()


def _app():
    from nyaya.http_app import create_http_app
    from tests.test_tools_contract import _build_rich_memory_backend

    return create_http_app(backend=_build_rich_memory_backend())


def test_private_mode_requires_key_for_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NYAYA_OPERATOR_API_KEY", "s3cret")
    monkeypatch.setenv("NYAYA_REQUIRE_API_KEY", "1")
    app = _app()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/api/tools").status_code == 401
        assert client.get("/api/tools", headers={"X-Nyaya-API-Key": "wrong"}).status_code == 401
        ok = client.get("/api/tools", headers={"X-Nyaya-API-Key": "s3cret"})
        assert ok.status_code == 200
        ok_bearer = client.get("/api/tools", headers={"Authorization": "Bearer s3cret"})
        assert ok_bearer.status_code == 200


def test_private_mode_without_key_configured_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NYAYA_OPERATOR_API_KEY", raising=False)
    monkeypatch.setenv("NYAYA_REQUIRE_API_KEY", "1")
    app = _app()
    with TestClient(app) as client:
        assert client.get("/api/tools").status_code == 503


def test_preview_can_be_made_private(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NYAYA_OPERATOR_API_KEY", "s3cret")
    monkeypatch.setenv("NYAYA_PREVIEW_PUBLIC", "0")
    app = _app()
    with TestClient(app) as client:
        assert client.post("/preview/turn", json={"message": "hi"}).status_code == 401
        assert (
            client.post(
                "/preview/turn",
                json={"message": "hi"},
                headers={"X-Nyaya-API-Key": "s3cret"},
            ).status_code
            == 503  # authenticated, but no preview AI key configured in tests
        )
