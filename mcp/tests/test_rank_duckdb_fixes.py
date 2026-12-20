"""Targeted regression tests for H4, H7, M1, M2, M9, and L3."""

from __future__ import annotations

from datetime import date as Date
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from nyaya.config import Settings
from nyaya.exceptions import QueryTooBroad, StorageUnavailable
from nyaya.models import (
    JudgmentCard,
    JudgmentSearchQuery,
    SourceProvenance,
    StatuteSearchQuery,
)
from nyaya.retrieval.lexical_engine import LexicalRetrievalEngine
from nyaya.retrieval.ranking import rank_judgment_cards
from nyaya.storage.duckdb_store import DuckDBStore
from nyaya.storage.manifest import CorpusManifest, DatasetManifest, PartitionEntry
from nyaya.storage.memory_backend import InMemoryCorpusBackend


def _prov() -> SourceProvenance:
    return SourceProvenance(
        source_id="test-src",
        source_name="Test Source",
        source_url="https://example.org",
        license_spdx="CC-BY-4.0",
        commercial_safe=True,
        terms_status="cleared",
        as_of=Date(2026, 1, 1),
    )


def _card(case_id: str, decision_date: Date | None) -> JudgmentCard:
    return JudgmentCard(
        case_id=case_id,
        title=f"Case {case_id}",
        court="Supreme Court of India",
        court_tier="supreme_court",
        decision_date=decision_date,
        provenance=_prov(),
    )


def test_h4_rank_judgment_cards_mixed_dates_and_none() -> None:
    cards = [
        _card("none_low", None),
        _card("d2020", Date(2020, 5, 1)),
        _card("d2024", Date(2024, 1, 15)),
        _card("none_high", None),
    ]
    rrf = {
        "none_low": 0.1,
        "d2020": 0.2,
        "d2024": 0.1,
        "none_high": 0.9,
    }

    desc = rank_judgment_cards(cards, rrf, sort_by="date_desc")
    assert [c.case_id for c in desc] == ["d2024", "d2020", "none_high", "none_low"]

    asc = rank_judgment_cards(cards, rrf, sort_by="date_asc")
    assert [c.case_id for c in asc] == ["d2020", "d2024", "none_high", "none_low"]


def _build_many_hc_partitions(tmp_path: Path, count: int) -> tuple[CorpusManifest, Path]:
    partitions: list[PartitionEntry] = []
    for i in range(count):
        court_code = f"{(i % 6) + 1}_1"
        year = 2024
        rel = f"parquet/hc/{court_code}_{year}_{i}.parquet"
        fp = tmp_path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        table = pa.table(
            {
                "case_id": [f"hc:{year}:{court_code}:{i}"],
                "cnr": [f"MHHC01{i:010d}"],
                "title": [f"Matter {i} v. Union"],
                "court_code": [court_code],
                "court_name": [f"High Court {court_code}"],
                "year": [year],
                "decision_date": [f"{year}-06-01"],
                "disposal_nature": ["DISPOSED"],
                "commercial_safe": [True],
            }
        )
        pq.write_table(table, fp)
        partitions.append(
            PartitionEntry(
                s3_key=rel,
                rows=1,
                court_code=court_code,
                year_min=year,
                year_max=year,
                commercial_safe=True,
            )
        )
    manifest = CorpusManifest(
        generated_at="2026-12-20T00:00:00Z",
        datasets={
            "high_court": DatasetManifest(
                license_spdx="CC-BY-4.0",
                commercial_safe=True,
                terms_status="cleared",
                row_count=count,
                partitions=partitions,
            )
        },
    )
    return manifest, tmp_path


def test_m1_aggregate_caveat_discloses_partition_sampling(tmp_path: Path) -> None:
    manifest, base_dir = _build_many_hc_partitions(tmp_path, count=28)
    store = DuckDBStore(
        manifest=manifest,
        base_dir=base_dir,
        temp_dir=tmp_path / "tmp",
        offline_only=True,
    )
    try:
        res = store.aggregate(
            "high_court",
            "court",
            filters={"year_from": 2024, "year_to": 2024},
            top_n=10,
        )
        assert res.total_matched == 25
        assert "Partition-sampled estimate: scanned 25 of 28 matching Parquet partitions (cap 25)" in (
            res.completeness_caveat
        )
    finally:
        store.close()


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        cache_dir=tmp_path / "cache",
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
        trusted_proxy_hops=0,
    )


def test_m1_and_m9_lexical_engine_coverage_note(tmp_path: Path) -> None:
    manifest, base_dir = _build_many_hc_partitions(tmp_path, count=27)
    store = DuckDBStore(
        manifest=manifest,
        base_dir=base_dir,
        temp_dir=tmp_path / "tmp",
        offline_only=True,
    )
    settings = _make_settings(tmp_path)
    engine = LexicalRetrievalEngine(settings=settings, backend=InMemoryCorpusBackend(), duckdb=store)
    try:
        resp_all = engine.search_judgments(
            JudgmentSearchQuery(query="constitution", court_tier="all", limit=5)
        )
        assert "court_tier='all'" in resp_all.coverage_note
        assert "skips the DuckDB Parquet cold tier" in resp_all.coverage_note

        resp_hc = engine.search_judgments(
            JudgmentSearchQuery(
                query="Matter",
                court_tier="high_court",
                year_from=2024,
                year_to=2024,
                limit=5,
            )
        )
        assert "Partition-sampled Parquet scan: searched 24 of 27 matching partitions (cap 24)" in (
            resp_hc.coverage_note
        )
    finally:
        store.close()


def test_m2_hc_breadth_guard_rejects_non_pruning_filters(tmp_path: Path) -> None:
    store = DuckDBStore(manifest=None, base_dir=tmp_path, temp_dir=tmp_path / "tmp")
    for kwargs in (
        {"judge": "Justice Sharma"},
        {"act": "IPC"},
        {"party": "Union of India"},
        {"year_from": 2010, "year_to": 2020},
    ):
        with pytest.raises(QueryTooBroad) as exc_info:
            store._validate_breadth("high_court", **kwargs)
        assert "court, state, cnr, or year window <= 5 years" in str(exc_info.value)

    # Partition-pruning filters pass
    store._validate_breadth("high_court", court="7_26")
    store._validate_breadth("high_court", state="MH")
    store._validate_breadth("high_court", cnr="MHHC010000002024")
    store._validate_breadth("high_court", year_from=2020, year_to=2025)


class _AlwaysFailLance:
    def hybrid_search(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        raise StorageUnavailable("lance boom")

    def search_state_regulators(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        raise StorageUnavailable("lance boom")

    def search_cad_debates(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        raise StorageUnavailable("lance boom")


class _FailExactBackend(InMemoryCorpusBackend):
    def get_provision(self, *args: Any, **kwargs: Any) -> Any:
        raise StorageUnavailable("sqlite boom")


def test_h7_search_statutes_deduplicates_degraded_sources(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    engine = LexicalRetrievalEngine(
        settings=settings,
        backend=_FailExactBackend(),
        lance=_AlwaysFailLance(),  # type: ignore[arg-type]
    )
    resp = engine.search_statutes(StatuteSearchQuery(query="Section 420 IPC", limit=5))
    assert resp.degraded_sources == ["sqlite_core", "lance_fts"]


def test_l3_stale_counts_removed_from_owned_files() -> None:
    mcp_root = Path(__file__).resolve().parents[1]
    for rel in (
        "nyaya/storage/duckdb_store.py",
        "nyaya/retrieval/lexical_engine.py",
        "nyaya/tools/search_judgments.py",
        "nyaya/tools/judgment_analytics.py",
    ):
        text = (mcp_root / rel).read_text(encoding="utf-8")
        assert "20.7M" not in text, f"Stale 20.7M found in {rel}"
        assert "38k+" not in text, f"Stale 38k+ found in {rel}"
        assert "81M" not in text, f"Stale 81M found in {rel}"
