"""Hermetic unit tests for ``nyaya.storage.lance_store`` (native Rust FTS)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import lancedb
import pytest

from nyaya.config import Settings
from nyaya.exceptions import StorageUnavailable
from nyaya.storage import _build_lance, build_lance_storage_options
from nyaya.storage.lance_store import LanceStore


@pytest.fixture
def lance_store(mini_corpus_paths: dict[str, Path]) -> LanceStore:
    return LanceStore(local_dir=mini_corpus_paths["lancedb"], offline_only=True)


def test_lance_native_fts_search_across_3_tables(lance_store: LanceStore) -> None:
    sc_hits = lance_store.search_sc("basic structure Constitution", limit=5)
    assert len(sc_hits) >= 1
    assert sc_hits[0]["case_id"] == "sc:1973:kesavananda"

    hc_hits = lance_store.search_hc("anticipatory bail 438", court_code="7_26", limit=5)
    assert len(hc_hits) == 1
    assert hc_hits[0]["case_id"] == "hc:2024:dhc:1234"

    state_hits = lance_store.search_state_regulators("material disclosures Regulation 30", limit=5)
    assert len(state_hits) >= 1
    assert state_reg_match(state_hits, "SEBI-LODR")

    mh_hits = lance_store.search_state_regulators(
        "promoter agreement for sale",
        jurisdiction="Maharashtra",
        limit=5,
    )
    assert len(mh_hits) >= 1
    assert state_reg_match(mh_hits, "MH-MOFA")


def state_reg_match(hits: list[dict], short_name: str) -> bool:
    return any(h.get("short_name") == short_name for h in hits)


def test_lance_commercial_safe_only_excludes_ildc(lance_store: LanceStore) -> None:
    unfiltered = lance_store.search_sc("ILDC non-commercial", commercial_safe_only=False, limit=5)
    assert any(h["case_id"] == "ildc:2020:001" for h in unfiltered)

    filtered = lance_store.search_sc("ILDC non-commercial", commercial_safe_only=True, limit=5)
    assert not any(h["case_id"] == "ildc:2020:001" for h in filtered)


def test_lance_sql_escape_handles_quotes_safely(lance_store: LanceStore) -> None:
    # Single quote in filter must not crash LanceDB filter parser
    hits = lance_store.search_hc("bail", court_code="7' OR '1'='1", limit=5)
    assert hits == []


def test_lance_unavailable_raises_storage_unavailable(tmp_path: Path) -> None:
    missing = LanceStore(local_dir=tmp_path / "does_not_exist", offline_only=True)
    with pytest.raises(StorageUnavailable):
        missing.search_sc("privacy")


def _settings(tmp_path: Path, *, url_style: str = "vhost", offline_only: bool = False) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        cache_dir=tmp_path / "cache",
        bucket_endpoint="https://t3.storageapi.dev",
        bucket_name="nyaya-prod-bucket",
        bucket_access_key_id="tid_abc",
        bucket_secret_access_key="tsec_xyz",
        bucket_region="auto",
        bucket_url_style="vhost" if url_style == "vhost" else "path",
        manifest_url=None,
        commercial_safe_only=False,
        offline_only=offline_only,
        duckdb_ext_dir=None,
        log_level="INFO",
        port=8000,
        redis_url=None,
        trusted_proxy_hops=1,
    )


def test_build_lance_s3_bucket_connection_and_storage_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_vhost = _settings(tmp_path, url_style="vhost")
    settings_vhost.data_dir.mkdir(parents=True)  # Note: no lancedb/ subdir

    opts_vhost = build_lance_storage_options(settings_vhost)
    assert opts_vhost["aws_endpoint"] == "https://nyaya-prod-bucket.t3.storageapi.dev"
    assert opts_vhost["aws_access_key_id"] == "tid_abc"
    assert opts_vhost["aws_secret_access_key"] == "tsec_xyz"
    assert opts_vhost["aws_region"] == "auto"
    assert opts_vhost["aws_virtual_hosted_style_request"] == "true"

    opts_path = build_lance_storage_options(_settings(tmp_path, url_style="path"))
    assert opts_path["aws_endpoint"] == "https://t3.storageapi.dev"
    assert opts_path["aws_virtual_hosted_style_request"] == "false"

    store = _build_lance(settings_vhost)
    assert store.bucket_uri == "s3://nyaya-prod-bucket/lancedb"
    assert store.is_available() is True

    connect_calls: list[tuple[str, dict[str, Any] | None]] = []

    class _FakeDB:
        def list_tables(self) -> Any:
            return SimpleNamespace(tables=["sc_chunks", "hc_hot_chunks", "state_acts_regulators"])

    def _fake_connect(uri: str, **kwargs: Any) -> _FakeDB:
        connect_calls.append((uri, kwargs.get("storage_options")))
        return _FakeDB()

    monkeypatch.setattr(lancedb, "connect", _fake_connect)
    health = store.health()
    assert health["status"] == "ok"
    assert "sc_chunks" in health["tables"]
    assert connect_calls == [("s3://nyaya-prod-bucket/lancedb", opts_vhost)]


def test_lance_health_states(tmp_path: Path, lance_store: LanceStore) -> None:
    assert LanceStore(local_dir=tmp_path / "missing").health() == {"status": "unconfigured"}
    assert LanceStore(
        local_dir=tmp_path / "missing",
        bucket_uri="s3://nyaya-prod-bucket/lancedb",
        offline_only=True,
    ).health() == {"status": "unavailable"}

    h_ok = lance_store.health()
    assert h_ok["status"] == "ok"
    assert set(h_ok["tables"]) >= {"sc_chunks", "hc_hot_chunks", "state_acts_regulators"}


def test_lance_store_table_bucket_uris_and_local_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pyarrow as pa

    local_dir = tmp_path / "lancedb"
    local_dir.mkdir(parents=True)
    local_db = lancedb.connect(str(local_dir))
    local_db.create_table(
        "sc_chunks",
        data=pa.table({"case_id": ["sc:1"], "text": ["local text"]}),
        mode="overwrite",
    )

    connect_calls: list[str] = []

    class _FakeRemoteTable:
        def __init__(self, name: str, uri: str) -> None:
            self.name = name
            self.uri = uri

    class _FakeRemoteDB:
        def __init__(self, uri: str) -> None:
            self.uri = uri

        def open_table(self, name: str) -> _FakeRemoteTable:
            return _FakeRemoteTable(name, self.uri)

    real_connect = lancedb.connect

    def _patched_connect(uri: str, **kwargs: Any) -> Any:
        connect_calls.append(str(uri))
        if str(uri).startswith("s3://"):
            return _FakeRemoteDB(str(uri))
        return real_connect(uri, **kwargs)

    monkeypatch.setattr(lancedb, "connect", _patched_connect)

    store = LanceStore(
        local_dir=local_dir,
        bucket_uri="s3://nyaya-prod-bucket/releases/v2/lancedb",
        table_bucket_uris={
            "sc_chunks": "s3://nyaya-prod-bucket/releases/v1/lancedb",
            "cad_debates": "s3://nyaya-prod-bucket/releases/v1/lancedb",
        },
        offline_only=False,
    )
    # Local sc_chunks.lance takes precedence over table_bucket_uris
    sc_tbl = store._open_table("sc_chunks")
    assert not isinstance(sc_tbl, _FakeRemoteTable)

    # Missing locally, present in table_bucket_uris -> uses v1 URI and caches in _extra_dbs
    cad_tbl = store._open_table("cad_debates")
    assert isinstance(cad_tbl, _FakeRemoteTable)
    assert cad_tbl.uri == "s3://nyaya-prod-bucket/releases/v1/lancedb"
    assert "s3://nyaya-prod-bucket/releases/v1/lancedb" in store._extra_dbs

    store.close()
    assert store._extra_dbs == {}


def test_build_lance_resolves_manifest_prefix_and_table_uris(tmp_path: Path) -> None:
    from nyaya.storage.manifest import CorpusManifest

    settings = _settings(tmp_path, url_style="vhost")
    manifest = CorpusManifest(
        release_tag="v2026.12.07",
        lancedb_prefix="releases/v2026.12.07/lancedb",
        lancedb_tables={
            "sc_chunks": "releases/v2026.12.07/lancedb",
            "cad_debates": "releases/v2026.12.01/lancedb",
        },
    )
    store = _build_lance(settings, manifest=manifest)
    assert store.bucket_uri == "s3://nyaya-prod-bucket/releases/v2026.12.07/lancedb"
    assert store.table_bucket_uris == {
        "sc_chunks": "s3://nyaya-prod-bucket/releases/v2026.12.07/lancedb",
        "cad_debates": "s3://nyaya-prod-bucket/releases/v2026.12.01/lancedb",
    }


def test_hybrid_search_logs_warning_on_vector_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """M3: vector search failures must log a warning instead of silently degrading to BM25."""
    import logging

    import pyarrow as pa

    from nyaya.retrieval.hybrid import HashedNgramEmbeddingProvider
    from nyaya.storage.lance_store import CORE_PROVISIONS_TABLE

    local_dir = tmp_path / "lancedb_warn"
    db = lancedb.connect(str(local_dir))
    schema = pa.schema(
        [
            pa.field("doc_id", pa.string()),
            pa.field("text", pa.string()),
            pa.field("commercial_safe", pa.bool_()),
            pa.field("vector", pa.list_(pa.float32(), 384)),
        ]
    )
    rows = [
        {
            "doc_id": "constitution:art:21",
            "text": "Protection of life and personal liberty.",
            "commercial_safe": True,
            "vector": [0.0] * 384,
        }
    ]
    tbl = db.create_table(CORE_PROVISIONS_TABLE, data=rows, schema=schema, mode="overwrite")
    tbl.create_fts_index("text", replace=True)

    store = LanceStore(
        local_dir=local_dir,
        offline_only=True,
        embedding_provider=HashedNgramEmbeddingProvider(),
    )

    def _dim_mismatch(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        raise RuntimeError("dimension mismatch: expected 384, got 256")

    monkeypatch.setattr(store, "_vector_query", _dim_mismatch)
    try:
        with caplog.at_level(logging.WARNING, logger="nyaya.storage.lance_store"):
            hits = store.hybrid_search(CORE_PROVISIONS_TABLE, "personal liberty", limit=5)
        assert any(r["doc_id"] == "constitution:art:21" for r in hits)
        assert any(
            "falling back to BM25" in rec.message and "dimension mismatch" in rec.message
            for rec in caplog.records
        )
    finally:
        store.close()

