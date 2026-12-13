"""Regression tests for pagination/input bounds in retrieval, tools and REST (F9/F18/F27/F56/F57/F60/F75)."""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from nyaya import storage
from nyaya.config import Settings
from nyaya.exceptions import InvalidFilter
from nyaya.limits import MAX_OFFSET
from nyaya.models import JudgmentSearchQuery, StatuteSearchQuery
from nyaya.retrieval import decode_cursor, encode_cursor
from nyaya.retrieval.lexical_engine import (
    _CANDIDATE_WINDOW,
    _bounded_fetch_window,
    _cap_query_tokens,
)
from nyaya.server import create_http_app
from nyaya.storage.sqlite_store import SqliteStore
from nyaya.tools.browse_statute import browse_statute
from nyaya.tools.cross_reference import cross_reference
from nyaya.tools.search_judgments import search_judgments
from nyaya.tools.search_statutes import search_statutes
from nyaya.tools.trace_precedent import trace_precedent
from tests.test_tools_contract import _build_rich_memory_backend


def _make_settings(root: Path, cache: Path) -> Settings:
    return Settings(
        data_dir=root,
        cache_dir=cache,
        bucket_endpoint=None,
        bucket_name=None,
        bucket_access_key_id=None,
        bucket_secret_access_key=None,
        bucket_region="auto",
        bucket_url_style="vhost",
        manifest_url=None,
        commercial_safe_only=False,
        offline_only=True,
        duckdb_ext_dir=None,
        log_level="INFO",
        port=8000,
        redis_url=None,
        trusted_proxy_hops=1,
    )


# ---------------------------------------------------------------------------
# Tool-layer bounds (4xx before any parsing/retrieval)
# ---------------------------------------------------------------------------


def test_search_statutes_rejects_oversized_offset() -> None:
    with pytest.raises(InvalidFilter):
        search_statutes("court", offset=MAX_OFFSET + 1)
    with pytest.raises(InvalidFilter):
        search_statutes("court", offset=-1)


def test_search_judgments_rejects_oversized_offset() -> None:
    with pytest.raises(InvalidFilter):
        search_judgments("murder", offset=MAX_OFFSET + 1)
    with pytest.raises(InvalidFilter):
        search_judgments("murder", year_from=1800)


def test_citation_tools_reject_oversized_inputs() -> None:
    with pytest.raises(InvalidFilter):
        cross_reference("IPC", ref="3" * 1000)
    with pytest.raises(InvalidFilter):
        trace_precedent("X" * 1000)
    with pytest.raises(InvalidFilter):
        browse_statute(query="a" * 5000)
    with pytest.raises(InvalidFilter):
        browse_statute(offset=MAX_OFFSET + 1)


# ---------------------------------------------------------------------------
# Cursor / fetch-window bounds
# ---------------------------------------------------------------------------


def test_decode_cursor_clamps_offset_and_length() -> None:
    assert decode_cursor(encode_cursor(10**9)) <= MAX_OFFSET
    assert decode_cursor(encode_cursor(-5)) == 0
    assert decode_cursor("A" * (256 + 1), default_offset=7) == 7
    assert decode_cursor(None, default_offset=10**9) <= MAX_OFFSET


def test_candidate_helpers_are_bounded() -> None:
    assert _bounded_fetch_window(10**9) <= _CANDIDATE_WINDOW
    assert _bounded_fetch_window(10) <= _CANDIDATE_WINDOW
    long_query = " ".join(f"token{i}" for i in range(1000))
    capped = _cap_query_tokens(long_query)
    assert len(capped.split()) <= 32


def test_sqlite_statute_fetch_size_ignores_client_offset(
    mini_corpus_paths: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nyaya.retrieval import build_retrieval_engine

    settings = _make_settings(mini_corpus_paths["root"], tmp_path / "cache")
    sqlite = SqliteStore(mini_corpus_paths["sqlite"])
    engine = build_retrieval_engine(settings, sqlite)
    captured: dict[str, object] = {}

    def spy(query: str, **kwargs: object) -> list[object]:
        captured.update(kwargs)
        return []

    monkeypatch.setattr(sqlite, "search_statutes_fts", spy)
    try:
        engine.search_statutes(
            StatuteSearchQuery(query="court", limit=10, offset=MAX_OFFSET)
        )
    finally:
        engine.close()
        sqlite.close()

    assert captured.get("offset") == 0
    assert int(captured["limit"]) == _bounded_fetch_window(10)
    assert int(captured["limit"]) <= _CANDIDATE_WINDOW


def test_sqlite_judgment_fetch_size_ignores_client_offset(
    mini_corpus_paths: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nyaya.retrieval import build_retrieval_engine

    settings = _make_settings(mini_corpus_paths["root"], tmp_path / "cache")
    sqlite = SqliteStore(mini_corpus_paths["sqlite"])
    engine = build_retrieval_engine(settings, sqlite)
    captured: dict[str, object] = {}

    def spy(query: str | None, **kwargs: object) -> list[object]:
        captured.update(kwargs)
        return []

    monkeypatch.setattr(sqlite, "search_judgments_fts", spy)
    try:
        engine.search_judgments(
            JudgmentSearchQuery(
                query="murder",
                court_tier="supreme_court",
                limit=10,
                offset=MAX_OFFSET,
            )
        )
    finally:
        engine.close()
        sqlite.close()

    assert int(captured["limit"]) == _bounded_fetch_window(10)
    assert int(captured["limit"]) <= _CANDIDATE_WINDOW


# ---------------------------------------------------------------------------
# REST-layer bounds
# ---------------------------------------------------------------------------


def _test_app():
    backend = _build_rich_memory_backend()
    storage.set_backend(backend)
    return create_http_app(backend=backend)


def test_rest_judgments_rejects_oversized_q_offset_and_year() -> None:
    app = _test_app()
    with TestClient(app) as client:
        assert client.get("/api/judgments?q=" + "a" * 5000).status_code == 400
        assert client.get(f"/api/judgments?offset={MAX_OFFSET + 1}").status_code == 400
        assert client.get("/api/judgments?year_from=1800").status_code == 400


def test_rest_acts_rejects_oversized_q() -> None:
    app = _test_app()
    with TestClient(app) as client:
        assert client.get("/api/acts?q=" + "a" * 5000).status_code == 400


def test_rest_audit_brief_rejects_oversized_citation_and_quote() -> None:
    app = _test_app()
    with TestClient(app) as client:
        citation_resp = client.post(
            "/api/audit-brief",
            json={"citations": ["x" * 5000]},
        )
        assert citation_resp.status_code == 400

        quote_resp = client.post(
            "/api/audit-brief",
            json={
                "verify_quotes": [
                    {"citation": "IPC s.302", "quote": "x" * 5000},
                ]
            },
        )
        assert quote_resp.status_code == 422
