"""TDD test suite for Task 2.1: Default Hybrid Semantic Search (fastembed ONNX,
float16 LanceDB vectors, core_provisions, Common Cause landmark, and RRF fusion).
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pyarrow as pa
import pytest

from nyaya import storage
from nyaya.config import Settings
from nyaya.ingest.builders.lance_fts import build_lance_fts_tables
from nyaya.ingest.builders.sqlite_core import build_sqlite_core, create_mini_ingest_input
from nyaya.ingest.loader import _CANONICAL_LANDMARKS, load_staged_ingest_bundle
from nyaya.models import JudgmentSearchQuery, StatuteSearchQuery
from nyaya.retrieval.hybrid import (
    EmbeddingProvider,
    FastEmbedEmbeddingProvider,
    HashedNgramEmbeddingProvider,
    OpenAICompatibleEmbeddingProvider,
    get_default_embedding_provider,
)
from nyaya.retrieval.lexical_engine import build_retrieval_engine
from nyaya.storage.lance_store import (
    CORE_PROVISIONS_TABLE,
    SC_CHUNKS_TABLE,
    LanceStore,
)
from nyaya.storage.sqlite_store import SqliteStore


def _make_settings(
    data_dir: Path,
    *,
    cache_dir: Path | None = None,
    hybrid_search: bool = True,
    offline_only: bool = False,
    embedding_endpoint: str | None = None,
    embedding_model: str | None = None,
) -> Settings:
    return Settings(
        data_dir=data_dir,
        cache_dir=cache_dir or (data_dir / "cache"),
        bucket_endpoint=None,
        bucket_name=None,
        bucket_access_key_id=None,
        bucket_secret_access_key=None,
        bucket_region="auto",
        bucket_url_style="vhost",
        manifest_url=None,
        commercial_safe_only=False,
        offline_only=offline_only,
        duckdb_ext_dir=None,
        log_level="INFO",
        port=8000,
        redis_url=None,
        trusted_proxy_hops=1,
        hybrid_search=hybrid_search,
        embedding_endpoint=embedding_endpoint,
        embedding_model=embedding_model,
    )


def test_fastembed_provider_lazy_singleton_and_normalized_vectors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    init_calls: list[dict[str, Any]] = []

    class _FakeTextEmbedding:
        def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5", **kwargs: Any) -> None:
            init_calls.append({"model_name": model_name, **kwargs})

        def embed(self, texts: list[str]) -> list[list[float]]:
            out: list[list[float]] = []
            for t in texts:
                if "euthanasia" in t.lower() or "dignity" in t.lower():
                    out.append([3.0, 4.0] + [0.0] * 382)
                else:
                    out.append([0.0, 3.0, 4.0] + [0.0] * 381)
            return out

        def query_embed(self, query: str) -> list[list[float]]:
            return self.embed([query])

    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=_FakeTextEmbedding))

    p1 = FastEmbedEmbeddingProvider(cache_dir=tmp_path / "fe_cache")
    p2 = FastEmbedEmbeddingProvider(cache_dir=tmp_path / "fe_cache")
    assert isinstance(p1, EmbeddingProvider)
    assert p1.dim == 384
    assert p1.is_available() is True
    # Singleton init across identical (model_name, cache_dir)
    assert len(init_calls) == 1

    vecs = p1.embed(["right to die with dignity", ""])
    assert len(vecs) == 2
    assert len(vecs[0]) == 384
    assert vecs[0][0] == pytest.approx(0.6, abs=1e-5)
    assert vecs[0][1] == pytest.approx(0.8, abs=1e-5)
    assert vecs[1] == [0.0] * 384

    q_vec = p2.embed_query("passive euthanasia")
    assert len(q_vec) == 384
    assert q_vec[0] == pytest.approx(0.6, abs=1e-5)
    assert len(init_calls) == 1


def test_get_default_embedding_provider_precedence_and_offline_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # 1. Explicit OpenAI endpoint always wins
    ep_settings = _make_settings(
        tmp_path,
        embedding_endpoint="https://emb.example.test/v1",
        embedding_model="text-embedding-3-small",
    )
    ep_prov = get_default_embedding_provider(ep_settings)
    assert isinstance(ep_prov, OpenAICompatibleEmbeddingProvider)

    # 2. FastEmbed selected when available
    monkeypatch.setattr(FastEmbedEmbeddingProvider, "is_available", lambda self: True)
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path / "fe_env"))
    fe_settings = _make_settings(tmp_path, offline_only=False)
    fe_prov = get_default_embedding_provider(fe_settings)
    assert isinstance(fe_prov, FastEmbedEmbeddingProvider)
    assert str(fe_prov.cache_dir) == str(tmp_path / "fe_env")

    # 3. Offline without cached model degrades cleanly to HashedNgramEmbeddingProvider
    monkeypatch.setattr(FastEmbedEmbeddingProvider, "is_available", lambda self: False)
    off_settings = _make_settings(tmp_path, offline_only=True)
    fallback_prov = get_default_embedding_provider(off_settings)
    assert isinstance(fallback_prov, HashedNgramEmbeddingProvider)


def test_lance_float16_vectors_core_provisions_and_storage_wiring(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    bundle = create_mini_ingest_input()
    embedder = HashedNgramEmbeddingProvider(dim=384)
    lance_dir = tmp_path / "lancedb"

    counts = build_lance_fts_tables(
        lance_dir,
        input_data=bundle,
        embedding_provider=embedder,
        vector_dtype="float16",
    )
    assert CORE_PROVISIONS_TABLE in counts
    assert counts[CORE_PROVISIONS_TABLE] == len(bundle.provisions)

    store = LanceStore(local_dir=lance_dir, offline_only=True, embedding_provider=embedder)
    try:
        core_tbl = store._open_table(CORE_PROVISIONS_TABLE)
        vec_field = core_tbl.schema.field("vector")
        assert pa.types.is_fixed_size_list(vec_field.type)
        assert pa.types.is_float16(vec_field.type.value_type)
        assert vec_field.type.list_size == 384

        sc_tbl = store._open_table(SC_CHUNKS_TABLE)
        assert pa.types.is_float16(sc_tbl.schema.field("vector").type.value_type)

        # Hybrid search works seamlessly over float16 vectors
        hyb_core = store.hybrid_search(
            CORE_PROVISIONS_TABLE,
            "fundamental equality before law",
            limit=5,
        )
        assert hyb_core
        assert any(r["doc_id"] == "constitution:art:14" for r in hyb_core)
    finally:
        store.close()

    # storage._build_lance uses get_default_embedding_provider(settings) when hybrid_search=True
    fake_embedder = HashedNgramEmbeddingProvider(dim=384)
    monkeypatch.setattr("nyaya.retrieval.hybrid.get_default_embedding_provider", lambda s: fake_embedder)
    built_lance = storage._build_lance(_make_settings(tmp_path, hybrid_search=True))
    assert built_lance.embedding_provider is fake_embedder


def test_common_cause_landmark_present_and_concept_fusion_ranks_top3(
    tmp_path: Path,
) -> None:
    # 1. Common Cause (2018 INSC 215) present in _CANONICAL_LANDMARKS and loaded into SC bundle
    cc_lms = [lm for lm in _CANONICAL_LANDMARKS if lm.get("neutral_citation") == "2018 INSC 215"]
    assert len(cc_lms) == 1
    cc = cc_lms[0]
    assert "Common Cause" in cc["title"]
    assert cc["scc_citation"] == "(2018) 5 SCC 1"
    assert "passive euthanasia" in cc["doctrine_summary"].lower()
    assert "living will" in cc["doctrine_summary"].lower()

    work_dir = tmp_path / "work"
    (work_dir / "raw").mkdir(parents=True)
    loaded = load_staged_ingest_bundle(work_dir, commercial_safe_only=False, include_hc=False, include_ddl=False)
    assert any(j.get("neutral_citation") == "2018 INSC 215" for j in loaded.sc_judgments)

    # 2. Concept-only semantic fusion in search_statutes & search_judgments without exact keyword overlap
    class _ConceptSemanticEmbedder:
        dim = 8

        def _vec(self, text: str) -> list[float]:
            low = text.lower()
            if any(k in low for k in ("dignity", "euthanasia", "vegetative", "life-sustaining", "living will")):
                return [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            if any(k in low for k in ("compulsory education", "six to fourteen", "schooling", "primary school")):
                return [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            return [0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0]

        def embed(self, texts: list[str]) -> list[list[float]]:
            return [self._vec(t) for t in texts]

        def embed_query(self, text: str) -> list[float]:
            return self._vec(text)

    embedder = _ConceptSemanticEmbedder()
    bundle = create_mini_ingest_input()
    # Replace Common Cause text with paraphrased clinical/legal text having ZERO overlap with
    # "right to die with dignity passive euthanasia"
    bundle.sc_judgments.append(
        {
            "case_id": "sc:2018:common-cause",
            "court_code": "SCI",
            "court_name": "Supreme Court of India",
            "bench": "Constitution Bench",
            "neutral_citation": "2018 INSC 215",
            "scc_citation": "(2018) 5 SCC 1",
            "title": "Common Cause (A Regd. Society) v. Union of India",
            "decision_date": "2018-03-09",
            "year": 2018,
            "author_judge": "Dipak Misra",
            "bench_strength": 5,
            "cited_by_count": 410,
            "acts_cited": ["Constitution"],
            "text": (
                "1. Advance medical directives allow competent adults in a persistent vegetative "
                "state to refuse artificial life-sustaining intervention under Article 21."
            ),
            "source_id": "dattam_sc_judgments",
            "commercial_safe": True,
        }
    )

    sqlite_path = tmp_path / "nyaya-core.sqlite"
    lance_dir = tmp_path / "lancedb"
    build_sqlite_core(sqlite_path, input_data=bundle)
    build_lance_fts_tables(
        lance_dir,
        input_data=bundle,
        embedding_provider=embedder,
        vector_dtype="float16",
    )

    backend = SqliteStore(sqlite_path)
    lance = LanceStore(local_dir=lance_dir, offline_only=True, embedding_provider=embedder)
    try:
        engine = build_retrieval_engine(
            _make_settings(tmp_path, hybrid_search=True),
            backend,
            lance=lance,
            embedder=embedder,
        )
        # Concept-only judgment query with zero keyword overlap -> Common Cause ranked top-3
        j_resp = engine.search_judgments(
            JudgmentSearchQuery(
                query="right to die with dignity passive euthanasia",
                court_tier="all",
                limit=5,
            )
        )
        top3_ids = [c.case_id for c in j_resp.results[:3]]
        assert "sc:2018:common-cause" in top3_ids

        # Concept-only statutory query with zero keyword overlap -> Article 21A via core_provisions RRF
        s_resp = engine.search_statutes(
            StatuteSearchQuery(query="primary school classroom access", limit=5)
        )
        assert any(h.doc_id == "constitution:art:21A" for h in s_resp.results[:3])
    finally:
        lance.close()
        backend.close()


def test_compute_embeddings_float32_and_fts_degradation_when_vector_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    bundle = create_mini_ingest_input()

    # 1. Pure FTS build (no vector column) -> hybrid_search on core_provisions degrades cleanly to FTS
    fts_dir = tmp_path / "fts_only"
    build_lance_fts_tables(fts_dir, input_data=bundle)
    fts_store = LanceStore(
        local_dir=fts_dir,
        offline_only=True,
        embedding_provider=HashedNgramEmbeddingProvider(dim=384),
    )
    try:
        core_hits = fts_store.hybrid_search(CORE_PROVISIONS_TABLE, "equality before law", limit=5)
        assert any(r["doc_id"] == "constitution:art:14" for r in core_hits)
    finally:
        fts_store.close()

    # 2. compute_embeddings=True with float32 option and offline FastEmbed unavailable -> HashedNgram fallback
    monkeypatch.setattr(FastEmbedEmbeddingProvider, "is_available", lambda self: False)
    vec32_dir = tmp_path / "vec32"
    counts = build_lance_fts_tables(
        vec32_dir,
        input_data=bundle,
        compute_embeddings=True,
        vector_dtype="float32",
    )
    assert counts[CORE_PROVISIONS_TABLE] == len(bundle.provisions)

    store32 = LanceStore(local_dir=vec32_dir, offline_only=True)
    try:
        tbl = store32._open_table(CORE_PROVISIONS_TABLE)
        vec_field = tbl.schema.field("vector")
        assert pa.types.is_float32(vec_field.type.value_type)
        assert vec_field.type.list_size == 384
    finally:
        store32.close()

    # Default HashedNgramEmbeddingProvider dim matches 384-dim LanceDB tables
    assert HashedNgramEmbeddingProvider().dim == 384

    # 3. Offline FastEmbed without cached ONNX model returns is_available() == False without downloading
    empty_cache = tmp_path / "empty_fe_cache"
    empty_cache.mkdir()
    fe_offline = FastEmbedEmbeddingProvider(cache_dir=empty_cache, offline_only=True)
    assert fe_offline.is_available() is False
