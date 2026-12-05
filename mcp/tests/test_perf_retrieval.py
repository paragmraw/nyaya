"""TDD tests for retrieval/storage performance optimizations:
1. Query embedding LRU cache in nyaya.retrieval.hybrid
2. Thread-safe LanceStore + parallel FTS & vector hybrid_search
3. Parallel multi-tier fan-out & batched metadata enrichment in LexicalRetrievalEngine
"""

from __future__ import annotations

import json
import sys
import threading
import time
from datetime import date as Date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import lancedb
import pytest

from nyaya.config import Settings
from nyaya.exceptions import QueryTooBroad, StorageUnavailable
from nyaya.ingest.builders.lance_fts import build_lance_fts_tables
from nyaya.ingest.builders.sqlite_core import create_mini_ingest_input
from nyaya.models import JudgmentMeta, JudgmentSearchQuery, SourceProvenance, StatuteSearchQuery
from nyaya.retrieval import hybrid as hybrid_mod
from nyaya.retrieval.hybrid import (
    FastEmbedEmbeddingProvider,
    HashedNgramEmbeddingProvider,
    OpenAICompatibleEmbeddingProvider,
)
from nyaya.retrieval.lexical_engine import LexicalRetrievalEngine
from nyaya.storage.lance_store import (
    CAD_DEBATES_TABLE,
    CORE_PROVISIONS_TABLE,
    HC_HOT_CHUNKS_TABLE,
    SC_CHUNKS_TABLE,
    STATE_ACTS_REGULATORS_TABLE,
    TRIBUNAL_CHUNKS_TABLE,
    LanceStore,
)
from nyaya.storage.sqlite_store import SqliteStore
from tests.fixtures.mini_corpus.builder import build_mini_corpus


def _make_settings(data_dir: Path, *, hybrid_search: bool = True) -> Settings:
    return Settings(
        data_dir=data_dir,
        cache_dir=data_dir / "cache",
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
        hybrid_search=hybrid_search,
    )


def _prov(source_id: str = "dattam-sc") -> SourceProvenance:
    return SourceProvenance(
        source_id=source_id,
        source_name="Test Source",
        source_url="https://example.invalid",
        license_spdx="CC-BY-4.0",
        commercial_safe=True,
        terms_status="cleared",
        as_of=Date(2026, 11, 22),
    )


# ---------------------------------------------------------------------------
# 1. Query Embedding LRU Cache (hybrid.py)
# ---------------------------------------------------------------------------


def test_query_embedding_cache_lru_shallow_copy_and_thread_safety() -> None:
    cache_cls = getattr(hybrid_mod, "_QueryEmbeddingCache", None)
    assert cache_cls is not None, "_QueryEmbeddingCache must be defined in nyaya.retrieval.hybrid"

    cache = cache_cls(max_size=2)
    cache.put(("m", "q1"), [1.0, 2.0])
    cache.put(("m", "q2"), [3.0, 4.0])

    # Hit promotes q1 to MRU and returns a shallow copy
    v1 = cache.get(("m", "q1"))
    assert v1 == [1.0, 2.0]
    v1[0] = 999.0
    assert cache.get(("m", "q1")) == [1.0, 2.0]

    # Inserting q3 evicts q2 (LRU), keeping q1 and q3
    cache.put(("m", "q3"), [5.0, 6.0])
    assert cache.get(("m", "q2")) is None
    assert cache.get(("m", "q1")) == [1.0, 2.0]
    assert cache.get(("m", "q3")) == [5.0, 6.0]

    # Concurrent reads & writes do not race or exceed max_size
    errors: list[BaseException] = []

    def _worker(tid: int) -> None:
        try:
            for i in range(50):
                key = ("m", f"k{i % 5}")
                cache.put(key, [float(tid), float(i)])
                got = cache.get(key)
                if got is not None:
                    got.append(0.0)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(t,)) for t in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(cache) <= 2


def test_fastembed_and_openai_embed_query_lru_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Clear module-level cache if present for hermeticity
    mod_cache = getattr(hybrid_mod, "_QUERY_EMBEDDING_CACHE", None)
    if mod_cache is not None:
        mod_cache.clear()

    fe_calls: list[str] = []

    class _FakeTextEmbedding:
        def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5", **kwargs: Any) -> None:
            self.model_name = model_name

        def embed(self, texts: list[str]) -> list[list[float]]:
            return [[3.0, 4.0] for _ in texts]

        def query_embed(self, query: str) -> list[list[float]]:
            fe_calls.append(query)
            return [[3.0, 4.0] if "privacy" in query else [0.0, 5.0]]

    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=_FakeTextEmbedding))

    p1 = FastEmbedEmbeddingProvider(model_name="test/fe-model-a", cache_dir=tmp_path / "fe")
    p2 = FastEmbedEmbeddingProvider(model_name="test/fe-model-a", cache_dir=tmp_path / "fe")
    p_other = FastEmbedEmbeddingProvider(model_name="test/fe-model-b", cache_dir=tmp_path / "fe")

    # Blank inputs skip caching and skip model invocation
    assert p1.embed_query("   ") == [0.0] * p1.dim
    assert p1.embed_query("") == [0.0] * p1.dim
    assert fe_calls == []

    v1 = p1.embed_query("right to privacy")
    v2 = p2.embed_query("  right to privacy  ")
    assert v1 == pytest.approx([0.6, 0.8])
    assert v2 == pytest.approx([0.6, 0.8])
    assert v1 is not v2
    assert len(fe_calls) == 1

    # Different model_name misses cache
    _ = p_other.embed_query("right to privacy")
    assert len(fe_calls) == 2

    # OpenAICompatibleEmbeddingProvider cache keyed by (endpoint, model, cleaned)
    oai_calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        oai_calls.append(f"{request.url}|{body['model']}|{body['input'][0]}")
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.25, 0.75]}]})

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    oai1 = OpenAICompatibleEmbeddingProvider(
        endpoint="https://cache-test.example/v1",
        model="emb-small",
        client=client,
    )
    oai2 = OpenAICompatibleEmbeddingProvider(
        endpoint="https://cache-test.example/v1",
        model="emb-large",
        client=client,
    )

    assert oai1.embed_query("") == [0.0] * oai1.dim
    assert oai1.embed_query("   ") == [0.0] * oai1.dim
    assert oai_calls == []

    ov1 = oai1.embed_query("anticipatory bail")
    ov2 = oai1.embed_query(" anticipatory bail ")
    assert ov1 == [0.25, 0.75]
    assert ov2 == [0.25, 0.75]
    assert ov1 is not ov2
    assert len(oai_calls) == 1

    # Different model misses cache
    _ = oai2.embed_query("anticipatory bail")
    assert len(oai_calls) == 2


# ---------------------------------------------------------------------------
# 2. Thread-Safe LanceStore & Parallel FTS + Vector in hybrid_search()
# ---------------------------------------------------------------------------


def test_lance_store_thread_safe_connect_open_table_and_close_recreate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    lance_dir = tmp_path / "lance"
    lance_dir.mkdir()

    connect_count = 0
    open_count = 0
    call_lock = threading.Lock()

    class _FakeTable:
        schema = SimpleNamespace(names=["chunk_id", "text"])

    class _FakeDB:
        def open_table(self, name: str) -> _FakeTable:
            nonlocal open_count
            time.sleep(0.02)
            with call_lock:
                open_count += 1
            return _FakeTable()

    def _fake_connect(uri: str, **kwargs: Any) -> _FakeDB:
        nonlocal connect_count
        time.sleep(0.02)
        with call_lock:
            connect_count += 1
        return _FakeDB()

    monkeypatch.setattr(lancedb, "connect", _fake_connect)

    store = LanceStore(local_dir=lance_dir, offline_only=True)
    assert hasattr(store, "_lock")
    assert hasattr(store, "_executor")

    barrier = threading.Barrier(8, timeout=3.0)
    results: list[Any] = []
    errors: list[BaseException] = []

    def _open_worker() -> None:
        try:
            barrier.wait()
            results.append(store._open_table(SC_CHUNKS_TABLE))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_open_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(results) == 8
    assert len({id(r) for r in results}) == 1
    assert connect_count == 1
    assert open_count == 1

    store.close()
    assert store._executor is None
    # Lazily recreated on demand
    assert store._get_executor() is not None
    store.close()


def test_lance_hybrid_search_parallel_fts_vector_query_vector_and_degradation(
    tmp_path: Path,
) -> None:
    bundle = create_mini_ingest_input()
    embedder = HashedNgramEmbeddingProvider(dim=64)
    lance_dir = tmp_path / "lancedb"
    build_lance_fts_tables(lance_dir, input_data=bundle, embedding_provider=embedder)

    class _CountingProvider:
        dim = 64

        def __init__(self) -> None:
            self.calls = 0

        def embed(self, texts: list[str]) -> list[list[float]]:
            return embedder.embed(texts)

        def embed_query(self, text: str) -> list[float]:
            self.calls += 1
            return embedder.embed_query(text)

    counting = _CountingProvider()
    store = LanceStore(local_dir=lance_dir, offline_only=True, embedding_provider=counting)
    try:
        # 1. Pre-computed query_vector skips provider.embed_query()
        pre_vec = embedder.embed_query("equality before law")
        hits = store.hybrid_search(
            CORE_PROVISIONS_TABLE,
            "equality before law",
            query_vector=pre_vec,
            limit=5,
        )
        assert hits
        assert counting.calls == 0
        assert any("_rrf_score" in h for h in hits)

        # 2. Pre-computed query_vector works even when embedding_provider is None
        store_no_prov = LanceStore(local_dir=lance_dir, offline_only=True, embedding_provider=None)
        try:
            hits_no_prov = store_no_prov.hybrid_search(
                CORE_PROVISIONS_TABLE,
                "equality before law",
                query_vector=pre_vec,
                limit=5,
            )
            assert hits_no_prov
            assert any("_rrf_score" in h for h in hits_no_prov)
        finally:
            store_no_prov.close()

        # 3. _fts_query and _vector_query execute concurrently on _executor
        orig_fts = store._fts_query
        orig_vec = store._vector_query
        sync_barrier = threading.Barrier(2, timeout=2.0)

        def _barrier_fts(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            sync_barrier.wait()
            return orig_fts(*args, **kwargs)

        def _barrier_vec(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            sync_barrier.wait()
            return orig_vec(*args, **kwargs)

        store._fts_query = _barrier_fts  # type: ignore[method-assign]
        store._vector_query = _barrier_vec  # type: ignore[method-assign]
        conc_hits = store.hybrid_search(
            CORE_PROVISIONS_TABLE,
            "equality before law",
            limit=5,
        )
        assert conc_hits
        assert counting.calls == 1

        # Restore
        store._fts_query = orig_fts  # type: ignore[method-assign]
        store._vector_query = orig_vec  # type: ignore[method-assign]

        # 4. Vector exception degrades cleanly to lex_hits[:eff_limit]
        def _boom(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError("vector search exploded")

        store._vector_query = _boom  # type: ignore[method-assign]
        degraded_hits = store.hybrid_search(
            CORE_PROVISIONS_TABLE,
            "equality before law",
            query_vector=pre_vec,
            limit=3,
        )
        assert degraded_hits
        assert len(degraded_hits) <= 3
        assert all("_rrf_score" not in h for h in degraded_hits)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Parallel Multi-Tier Fan-Out & Batched Metadata Enrichment
# ---------------------------------------------------------------------------


def test_search_statutes_precomputes_qvec_concurrent_fanout_and_double_compat(
    tmp_path: Path,
) -> None:
    paths = build_mini_corpus(tmp_path / "corpus")
    sqlite = SqliteStore(paths["sqlite"])
    settings = _make_settings(paths["root"], hybrid_search=True)

    class _CountingEmbedder:
        dim = 4

        def __init__(self) -> None:
            self.calls = 0

        def embed(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        def embed_query(self, text: str) -> list[float]:
            self.calls += 1
            return [1.0, 0.0, 0.0, 0.0]

    # Barrier across 4 concurrent branches: sqlite + state_reg + core_provisions + cad_debates
    barrier = threading.Barrier(4, timeout=2.5)
    orig_search_statutes_fts = sqlite.search_statutes_fts

    def _wrapped_sqlite_fts(*args: Any, **kwargs: Any) -> Any:
        barrier.wait()
        return orig_search_statutes_fts(*args, **kwargs)

    sqlite.search_statutes_fts = _wrapped_sqlite_fts  # type: ignore[method-assign]

    class _ParallelLanceStub:
        def __init__(self) -> None:
            self.received_qvecs: dict[str, list[float] | None] = {}
            self.lock = threading.Lock()

        def hybrid_search(
            self,
            table_name: str,
            query: str,
            *,
            filters: list[str] | None = None,
            embedding_provider: Any = None,
            query_vector: list[float] | None = None,
            commercial_safe_only: bool | None = None,
            limit: int = 10,
        ) -> list[dict[str, Any]]:
            barrier.wait()
            with self.lock:
                self.received_qvecs[table_name] = query_vector
            if table_name == CAD_DEBATES_TABLE:
                return [
                    {
                        "debate_id": "cad:1",
                        "title": "Debate on equality",
                        "text": "equality before law",
                        "_score": 1.0,
                        "_rrf_score": 0.02,
                    }
                ]
            return [
                {
                    "doc_id": f"{table_name}:1",
                    "short_name": "SEBI-LODR" if table_name == STATE_ACTS_REGULATORS_TABLE else "Constitution",
                    "ref": "30" if table_name == STATE_ACTS_REGULATORS_TABLE else "14",
                    "title": "Equality",
                    "text": "equality before law",
                    "_rrf_score": 0.03,
                }
            ]

        def search_cad_debates(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            return []

    embedder = _CountingEmbedder()
    lance_stub = _ParallelLanceStub()
    engine = LexicalRetrievalEngine(settings, sqlite, lance=lance_stub, embedder=embedder)  # type: ignore[arg-type]
    try:
        resp = engine.search_statutes(StatuteSearchQuery(query="equality before law", limit=10))
        assert resp.returned >= 1
        # embed_query called ONCE (pre-computed outside concurrent tasks)
        assert embedder.calls == 1
        assert lance_stub.received_qvecs[STATE_ACTS_REGULATORS_TABLE] == [1.0, 0.0, 0.0, 0.0]
        assert lance_stub.received_qvecs[CORE_PROVISIONS_TABLE] == [1.0, 0.0, 0.0, 0.0]
        assert lance_stub.received_qvecs[CAD_DEBATES_TABLE] == [1.0, 0.0, 0.0, 0.0]

        # Test custom test double WITHOUT query_vector parameter in hybrid_search
        sqlite.search_statutes_fts = orig_search_statutes_fts  # type: ignore[method-assign]

        class _LegacyLanceDouble:
            def hybrid_search(
                self,
                table_name: str,
                query: str,
                *,
                filters: list[str] | None = None,
                embedding_provider: Any = None,
                commercial_safe_only: bool | None = None,
                limit: int = 10,
            ) -> list[dict[str, Any]]:
                if table_name == CORE_PROVISIONS_TABLE:
                    raise StorageUnavailable("table could not be opened")
                if table_name == STATE_ACTS_REGULATORS_TABLE:
                    raise StorageUnavailable("bucket timeout")
                return []

            def search_cad_debates(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                return []

        legacy_engine = LexicalRetrievalEngine(
            settings,
            sqlite,
            lance=_LegacyLanceDouble(),  # type: ignore[arg-type]
            embedder=embedder,
        )
        try:
            resp2 = legacy_engine.search_statutes(StatuteSearchQuery(query="equality before law", limit=5))
            assert resp2.degraded_sources == ["lance_fts"]
        finally:
            legacy_engine.close()
    finally:
        engine.close()
        sqlite.close()


def test_search_judgments_parallel_fanout_duckdb_and_batch_enrichment(
    tmp_path: Path,
) -> None:
    paths = build_mini_corpus(tmp_path / "corpus")
    sqlite = SqliteStore(paths["sqlite"])
    settings = _make_settings(paths["root"], hybrid_search=True)

    class _CountingEmbedder:
        dim = 4

        def __init__(self) -> None:
            self.calls = 0

        def embed(self, texts: list[str]) -> list[list[float]]:
            return [[0.0, 1.0, 0.0, 0.0] for _ in texts]

        def embed_query(self, text: str) -> list[float]:
            self.calls += 1
            return [0.0, 1.0, 0.0, 0.0]

    # Barrier across 6 concurrent branches for court_tier="all" + equiv refs ("CrPC s.438"):
    # sqlite + sc + hc + tribunal + sc_equiv + hc_equiv
    barrier = threading.Barrier(6, timeout=2.5)
    orig_j_fts = sqlite.search_judgments_fts

    def _wrapped_j_fts(*args: Any, **kwargs: Any) -> Any:
        barrier.wait()
        return orig_j_fts(*args, **kwargs)

    sqlite.search_judgments_fts = _wrapped_j_fts  # type: ignore[method-assign]

    class _LanceJudgmentsStub:
        def __init__(self) -> None:
            self.received_qvecs: dict[str, list[float] | None] = {}
            self.lock = threading.Lock()

        def hybrid_search(
            self,
            table_name: str,
            query: str,
            *,
            filters: list[str] | None = None,
            embedding_provider: Any = None,
            query_vector: list[float] | None = None,
            commercial_safe_only: bool | None = None,
            limit: int = 10,
        ) -> list[dict[str, Any]]:
            barrier.wait()
            with self.lock:
                self.received_qvecs[table_name] = query_vector
            if table_name == SC_CHUNKS_TABLE:
                return [
                    {
                        "case_id": "sc:batch:1",
                        "title": "Batch Case SC",
                        "court_code": "SCI",
                        "decision_date": "2020-01-01",
                        "text": "anticipatory bail CrPC 438",
                        "_rrf_score": 0.03,
                    }
                ]
            if table_name == HC_HOT_CHUNKS_TABLE:
                return [
                    {
                        "case_id": "hc:batch:2",
                        "title": "Batch Case HC",
                        "court_code": "7_26",
                        "decision_date": "2024-01-01",
                        "text": "anticipatory bail CrPC 438",
                        "_rrf_score": 0.02,
                    }
                ]
            return []

        def search_tribunals(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            return []

        def search_sc(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            barrier.wait()
            return []

        def search_hc(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            barrier.wait()
            return []

    # Track batch enrichment vs per-ID fallback
    batch_calls: list[list[str]] = []
    single_calls: list[str] = []

    def _fake_batch(case_ids: list[str], *, commercial_safe_only: bool | None = None) -> dict[str, JudgmentMeta]:
        batch_calls.append(list(case_ids))
        return {
            cid: JudgmentMeta(
                case_id=cid,
                court_tier="supreme_court" if cid.startswith("sc:") else "high_court",
                court_code="SCI" if cid.startswith("sc:") else "7_26",
                court_name="Supreme Court of India" if cid.startswith("sc:") else "High Court of Delhi",
                title=f"Enriched {cid}",
                cited_by_count=42,
                bench_strength=5,
                provenance=_prov(),
            )
            for cid in case_ids
        }

    orig_resolve = sqlite.resolve_judgment_id

    def _tracked_resolve(identifier: str, **kwargs: Any) -> list[JudgmentMeta]:
        single_calls.append(identifier)
        return orig_resolve(identifier, **kwargs)

    sqlite.resolve_judgment_id = _tracked_resolve  # type: ignore[method-assign]
    sqlite.resolve_judgment_ids_batch = _fake_batch  # type: ignore[attr-defined]

    embedder = _CountingEmbedder()
    lance_stub = _LanceJudgmentsStub()
    engine = LexicalRetrievalEngine(settings, sqlite, lance=lance_stub, embedder=embedder)  # type: ignore[arg-type]
    try:
        resp = engine.search_judgments(
            JudgmentSearchQuery(query="anticipatory bail CrPC s.438", court_tier="all", limit=10)
        )
        assert embedder.calls == 1
        assert lance_stub.received_qvecs[SC_CHUNKS_TABLE] == [0.0, 1.0, 0.0, 0.0]
        assert lance_stub.received_qvecs[HC_HOT_CHUNKS_TABLE] == [0.0, 1.0, 0.0, 0.0]
        assert lance_stub.received_qvecs[TRIBUNAL_CHUNKS_TABLE] == [0.0, 1.0, 0.0, 0.0]

        # Batch enrichment was called ONCE and single resolve_judgment_id was NOT called for enrichment
        assert len(batch_calls) == 1
        assert set(batch_calls[0]) >= {"sc:batch:1", "hc:batch:2"}
        assert single_calls == []
        by_id = {c.case_id: c for c in resp.results}
        assert by_id["sc:batch:1"].cited_by_count == 42
        assert by_id["hc:batch:2"].bench_strength == 5
    finally:
        engine.close()

    # Fallback to per-ID resolve_judgment_id when backend lacks callable resolve_judgment_ids_batch,
    # AND DuckDB QueryTooBroad behavior when other sources are empty vs non-empty
    sqlite.search_judgments_fts = orig_j_fts  # type: ignore[method-assign]
    sqlite.resolve_judgment_ids_batch = None  # type: ignore[method-assign]
    single_calls.clear()

    class _BroadDuckStub:
        def search_judgments(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
            raise QueryTooBroad("too broad")

    class _EmptyLanceStub:
        def search_hc(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            return []

        def hybrid_search(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            return []

    eng_empty = LexicalRetrievalEngine(
        settings,
        sqlite,
        lance=_EmptyLanceStub(),  # type: ignore[arg-type]
        duckdb=_BroadDuckStub(),  # type: ignore[arg-type]
        embedder=embedder,
    )
    try:
        with pytest.raises(QueryTooBroad):
            eng_empty.search_judgments(
                JudgmentSearchQuery(query="zzzzunmatchedquerytoken", court_tier="high_court", limit=5)
            )
    finally:
        eng_empty.close()

    class _NonEmptyLanceStub:
        def search_hc(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            return [{"case_id": "hc:fallback:1", "court_code": "7_26", "title": "Fallback", "text": "test"}]

        def hybrid_search(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            return [{"case_id": "hc:fallback:1", "court_code": "7_26", "title": "Fallback", "text": "test"}]

    eng_fallback = LexicalRetrievalEngine(
        settings,
        sqlite,
        lance=_NonEmptyLanceStub(),  # type: ignore[arg-type]
        duckdb=_BroadDuckStub(),  # type: ignore[arg-type]
        embedder=embedder,
    )
    try:
        resp_fb = eng_fallback.search_judgments(
            JudgmentSearchQuery(query="zzzzunmatchedquerytoken", court_tier="high_court", limit=5)
        )
        assert any(c.case_id == "hc:fallback:1" for c in resp_fb.results)
        assert "hc:fallback:1" in single_calls
    finally:
        eng_fallback.close()
        sqlite.close()


def test_storage_close_all_and_set_backend_close_retrieval(tmp_path: Path) -> None:
    from nyaya import storage

    paths = build_mini_corpus(tmp_path / "storage_close")
    sqlite = SqliteStore(paths["sqlite"])
    settings = _make_settings(paths["root"], hybrid_search=False)
    engine = LexicalRetrievalEngine(settings, sqlite)
    closed_calls: list[str] = []
    orig_close = engine.close

    def _spy_close() -> None:
        closed_calls.append("closed")
        orig_close()

    engine.close = _spy_close  # type: ignore[method-assign]
    storage.set_backend(sqlite)
    storage.set_retrieval(engine)
    storage.close_all()
    assert closed_calls == ["closed"]
