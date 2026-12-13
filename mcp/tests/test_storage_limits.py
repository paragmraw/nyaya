"""Regression tests for storage-level resource bounds and commercial-safe edges.

Covers the security findings assigned to the storage workstream:
  * F16 / F95 / F138 / F73 / F135 - unbounded court lists and partition scans
  * F7  / F28 - synthetic CNR identifiers forcing full cold-tier scans
  * F40 / F62 - non-pruning analytics filters bypassing the breadth guard
  * F9  / F52 / F59 / F60 - unbounded LIMIT/offset and token scoring
  * F21 / F50 / F58 / F61 - commercial-safe citation-edge enforcement
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from nyaya.exceptions import InvalidFilter, QueryTooBroad
from nyaya.limits import MAX_OFFSET
from nyaya.storage.duckdb_store import DuckDBStore
from nyaya.storage.lance_store import LanceStore
from nyaya.storage.manifest import (
    CorpusManifest,
    DatasetManifest,
    PartitionEntry,
    load_manifest,
    resolve_partitions,
)
from nyaya.storage.sqlite_store import SCHEMA_DDL, SqliteStore
from tests.fixtures.mini_corpus.builder import _write_zstd_parquet

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _manifest_with_hc_partitions(n_courts: int, years: int = 1) -> CorpusManifest:
    partitions: list[PartitionEntry] = []
    for court_idx in range(n_courts):
        for year in range(2020, 2020 + years):
            partitions.append(
                PartitionEntry(
                    court_code=f"{court_idx}_1",
                    court_name=f"Court {court_idx}",
                    year_min=year,
                    year_max=year,
                    rows=1,
                    s3_key=f"parquet/high_court/court={court_idx}_1/year={year}.parquet",
                    public_url=f"https://example.invalid/hc/{court_idx}/{year}.parquet",
                )
            )
    return CorpusManifest(
        datasets={
            "high_court": DatasetManifest(
                license_spdx="CC-BY-4.0",
                commercial_safe=True,
                row_count=len(partitions),
                partitions=partitions,
            )
        }
    )


def _make_meta_table(rows: list[dict[str, Any]]) -> pa.Table:
    return pa.table(
        {
            "case_id": [r["case_id"] for r in rows],
            "cnr": [r.get("cnr") for r in rows],
            "court_code": [r["court_code"] for r in rows],
            "court_name": [r.get("court_name", r["court_code"]) for r in rows],
            "title": [r.get("title", "T") for r in rows],
            "year": pa.array([r.get("year", 2024) for r in rows], type=pa.int32()),
            "commercial_safe": [bool(r.get("commercial_safe", True)) for r in rows],
        }
    )


def _build_store_with_partition(
    root: Path,
    rows: list[dict[str, Any]],
    *,
    dataset: str = "high_court",
    year: int = 2024,
) -> DuckDBStore:
    rel = f"parquet/{dataset}/court=7_26/year={year}.parquet"
    _write_zstd_parquet(_make_meta_table(rows), root / rel)
    manifest = CorpusManifest(
        datasets={
            dataset: DatasetManifest(
                license_spdx="CC-BY-4.0",
                commercial_safe=True,
                row_count=len(rows),
                partitions=[
                    PartitionEntry(
                        court_code="7_26",
                        court_name="High Court of Delhi",
                        year_min=year,
                        year_max=year,
                        rows=len(rows),
                        s3_key=rel,
                    )
                ],
            )
        }
    )
    return DuckDBStore(
        manifest=manifest,
        base_dir=root,
        temp_dir=root / "duck_tmp",
        offline_only=True,
    )


def _make_sqlite(tmp_path: Path) -> SqliteStore:
    db_path = tmp_path / "core.sqlite"
    con = sqlite3.connect(db_path)
    try:
        con.executescript(SCHEMA_DDL)
        con.execute(
            "INSERT INTO sources VALUES ('safe','Safe','https://example.invalid/safe',"
            "'CC-BY-4.0',1,'cleared','v1','2026-01-01',?,'1',NULL)",
            ("a" * 64,),
        )
        con.execute(
            "INSERT INTO sources VALUES ('nc','NC','https://example.invalid/nc',"
            "'CC-BY-NC-4.0',0,'non_commercial_only','v1','2026-01-01',?,'1',NULL)",
            ("b" * 64,),
        )
        con.execute(
            "INSERT INTO acts VALUES ('ipc','IPC','Indian Penal Code',1860,NULL,'Central',"
            "'central_act','in_force',NULL,NULL,NULL,'sqlite_core','safe',1,'2026-01-01')"
        )
        con.execute(
            "INSERT INTO provisions (doc_id, act_id, act_short, kind, ref, ref_norm, ref_num, "
            "text, source_id, source_url, text_sha256, commercial_safe) "
            "VALUES ('ipc:302','ipc','IPC','section','302','302',302,'murder text',"
            "'safe','https://example.invalid/302',?,1)",
            ("c" * 64,),
        )
        con.execute(
            "INSERT INTO judgments_meta (case_id, tier, court_code, court_name, title, "
            "source_url, text_sha256, source_id, commercial_safe) "
            "VALUES ('sc:1','sc','SCI','Supreme Court','Safe Case',"
            "'https://example.invalid/sc1',?, 'safe',1)",
            ("d" * 64,),
        )
        con.execute(
            "INSERT INTO judgments_meta (case_id, tier, court_code, court_name, title, "
            "source_url, text_sha256, source_id, commercial_safe) "
            "VALUES ('ildc:1','sc','SCI','Supreme Court','NC Research Case',"
            "'https://example.invalid/ildc1',?, 'nc',0)",
            ("e" * 64,),
        )
        con.execute(
            "INSERT INTO citation_edges (from_id, from_kind, to_id, to_kind, relation, "
            "quoting_excerpt, from_year, from_bench_str, precedent_status, treatment, "
            "commercial_safe, source_id, license_spdx) "
            "VALUES ('ildc:1','judgment','ipc:302','provision','interprets',"
            "'NC excerpt under CC-BY-NC','2021',3,'unverified_automated','referred',"
            "0,'nc','CC-BY-NC-4.0')"
        )
        con.execute(
            "INSERT INTO citation_edges (from_id, from_kind, to_id, to_kind, relation, "
            "quoting_excerpt, from_year, from_bench_str, precedent_status, treatment, "
            "commercial_safe, source_id, license_spdx) "
            "VALUES ('sc:1','judgment','ipc:302','provision','interprets',"
            "'Safe excerpt','2020',2,'unverified_automated','referred',"
            "1,'safe','CC-BY-4.0')"
        )
        con.execute("INSERT INTO provisions_fts(provisions_fts) VALUES('rebuild')")
        con.commit()
    finally:
        con.close()
    return SqliteStore(db_path)


# ---------------------------------------------------------------------------
# F16 / F95 / F138 / F73 / F135 - court list bounds and partition caps
# ---------------------------------------------------------------------------


def test_huge_court_list_rejected_at_storage_boundary() -> None:
    manifest = _manifest_with_hc_partitions(4)
    with pytest.raises(InvalidFilter):
        resolve_partitions(
            manifest, "high_court", court=[f"court-{i}" for i in range(20_000)]
        )


def test_resolved_partition_count_capped_and_canonicalization_is_linear(monkeypatch) -> None:
    import nyaya.storage.manifest as manifest_mod

    manifest = _manifest_with_hc_partitions(40)
    calls = 0
    real = manifest_mod.canonicalize_court

    def _counting(value: str):
        nonlocal calls
        calls += 1
        return real(value)

    monkeypatch.setattr(manifest_mod, "canonicalize_court", _counting)
    courts = [f"{i}_1" for i in range(16)]
    resolved = resolve_partitions(manifest, "high_court", court=courts)
    assert len(resolved) <= 25
    # 16 requested courts canonicalized once, plus at most one call per
    # partition; nowhere near the old 16 x 40 = 640 quadratic work.
    assert calls <= 16 + 40


def test_sqlite_store_rejects_huge_court_list(tmp_path: Path) -> None:
    store = _make_sqlite(tmp_path)
    try:
        with pytest.raises(InvalidFilter):
            store.search_judgments_fts(court=[f"c{i}" for i in range(20_000)])
    finally:
        store.close()


# ---------------------------------------------------------------------------
# F7 / F28 - synthetic CNR must not scan every partition
# ---------------------------------------------------------------------------


def test_duckdb_implausible_cnr_does_no_partition_scan(tmp_path: Path) -> None:
    manifest = _manifest_with_hc_partitions(30)
    store = DuckDBStore(manifest=manifest, offline_only=False, temp_dir=tmp_path / "tmp")
    calls: list[str] = []

    def _explode(sql: str, params=None, *, require_httpfs: bool = False):
        calls.append(sql)
        raise AssertionError(f"unexpected DuckDB scan: {sql}")

    store._execute_with_timeout = _explode  # type: ignore[method-assign]
    try:
        assert store.lookup_judgment_by_id("MHHC050000009999") == (None, None)
        assert calls == []
    finally:
        store.close()


def test_lance_implausible_cnr_and_oversized_identifier_do_no_table_work() -> None:
    store = LanceStore(local_dir=None, offline_only=True)

    def _explode(_name: str):
        raise AssertionError("table should not be opened for an invalid identifier")

    store._open_table = _explode  # type: ignore[method-assign]
    assert store.lookup_judgment_by_id("MHHC050000009999") == (None, [])
    assert store.lookup_judgment_by_id("x" * 10_000) == (None, [])


# ---------------------------------------------------------------------------
# F40 / F62 - non-pruning filters do not satisfy the breadth guard
# ---------------------------------------------------------------------------


def test_non_pruning_act_filter_is_too_broad_for_analytics(tmp_path: Path) -> None:
    manifest = _manifest_with_hc_partitions(2)
    store = DuckDBStore(manifest=manifest, offline_only=False, temp_dir=tmp_path / "tmp")
    try:
        with pytest.raises(QueryTooBroad):
            store.aggregate("high_court", "year", filters={"act": "a"})
        with pytest.raises(QueryTooBroad):
            store.search_judgments(tier="high_court", act="a")
        with pytest.raises(QueryTooBroad):
            store.aggregate("all", None, filters={})  # type: ignore[arg-type]
    finally:
        store.close()


def test_partition_pruning_filter_passes_breadth_guard(tmp_path: Path) -> None:
    store = _build_store_with_partition(
        tmp_path,
        [{"case_id": "hc:2024:7_26:1", "court_code": "7_26", "year": 2024}],
    )
    try:
        res = store.aggregate(
            "high_court",
            "year",
            filters={"year_from": 2024, "year_to": 2024},
        )
        assert res.total_matched == 1
    finally:
        store.close()


# ---------------------------------------------------------------------------
# F9 / F59 - bounded pagination and token scoring in SQLite
# ---------------------------------------------------------------------------


def _pagination_values(sql: str) -> tuple[list[int], list[int]]:
    limits = [int(m.group(1)) for m in re.finditer(r"LIMIT\s+(\d+)", sql, re.IGNORECASE)]
    offsets = [int(m.group(1)) for m in re.finditer(r"OFFSET\s+(\d+)", sql, re.IGNORECASE)]
    return limits, offsets


def test_huge_offset_cannot_become_huge_sql_limit(tmp_path: Path) -> None:
    store = _make_sqlite(tmp_path)
    statements: list[str] = []
    con = store._conn()
    con.set_trace_callback(statements.append)
    try:
        store.search_judgments_fts(offset=10_000_000_000, limit=10_000_000_000)
        store.search_statutes_fts("murder", offset=10_000_000_000, limit=10_000_000_000)
    finally:
        con.set_trace_callback(None)
        store.close()
    parsed = [_pagination_values(sql) for sql in statements]
    limits = [n for ls, _ in parsed for n in ls]
    offsets = [n for _, os_ in parsed for n in os_]
    assert limits and offsets, statements
    assert max(limits) <= MAX_OFFSET + 100
    assert max(offsets) <= MAX_OFFSET
    assert all(n < 1_000_000 for n in limits + offsets)


def test_like_wildcards_are_escaped(tmp_path: Path) -> None:
    store = _make_sqlite(tmp_path)
    statements: list[str] = []
    con = store._conn()
    con.set_trace_callback(statements.append)
    try:
        store.search_judgments_fts(judge="%_", offset=0)
    finally:
        con.set_trace_callback(None)
        store.close()
    joined = "\n".join(statements)
    assert "ESCAPE '!'" in joined
    assert "%!%!_%" in joined


# ---------------------------------------------------------------------------
# F21 / F50 / F58 / F61 - commercial-safe citation edges and provenance
# ---------------------------------------------------------------------------


def test_get_cross_refs_filters_nc_edge_and_counts(tmp_path: Path) -> None:
    store = _make_sqlite(tmp_path)
    try:
        all_edges, all_total = store.get_cross_refs("ipc:302", direction="to")
        assert all_total == 2
        by_source = {edge.provenance.source_id: edge for edge in all_edges if edge.provenance}
        assert by_source["nc"].provenance is not None
        assert by_source["nc"].provenance.commercial_safe is False
        assert by_source["safe"].provenance.commercial_safe is True
        # Edge provenance must be its own source, not the queried provision's
        # (the queried ipc:302 provision is CC-BY-4.0 commercial-safe).
        assert by_source["nc"].provenance.license_spdx == "CC-BY-NC-4.0"

        cs_edges, cs_total = store.get_cross_refs(
            "ipc:302", direction="to", commercial_safe_only=True
        )
        assert cs_total == 1
        assert len(cs_edges) == 1
        assert cs_edges[0].from_id == "sc:1"
        assert cs_edges[0].provenance is not None
        assert cs_edges[0].provenance.source_id == "safe"
        assert cs_edges[0].provenance.commercial_safe is True
    finally:
        store.close()


# ---------------------------------------------------------------------------
# F40 - aggregate excludes mixed non-commercial rows
# ---------------------------------------------------------------------------


def test_aggregate_applies_row_level_commercial_safe(tmp_path: Path) -> None:
    store = _build_store_with_partition(
        tmp_path,
        [
            {"case_id": "hc:2024:7_26:1", "court_code": "7_26", "year": 2024, "commercial_safe": True},
            {"case_id": "hc:2024:7_26:2", "court_code": "7_26", "year": 2024, "commercial_safe": False},
        ],
    )
    try:
        unfiltered = store.aggregate(
            "high_court", "year", filters={"year_from": 2024, "year_to": 2024}
        )
        assert unfiltered.total_matched == 2
        filtered = store.aggregate(
            "high_court",
            "year",
            filters={"year_from": 2024, "year_to": 2024},
            commercial_safe_only=True,
        )
        assert filtered.total_matched == 1
    finally:
        store.close()


# ---------------------------------------------------------------------------
# F52 / F60 - LanceDB limit clamps
# ---------------------------------------------------------------------------


class _FakeSchema:
    def __init__(self, names: list[str]) -> None:
        self.names = names


class _FakeSearch:
    def __init__(self, limits: list[int]) -> None:
        self._limits = limits

    def where(self, _sql: str) -> _FakeSearch:
        return self

    def limit(self, value: int) -> _FakeSearch:
        self._limits.append(int(value))
        return self

    def to_list(self) -> list[dict[str, Any]]:
        return []


class _FakeTable:
    def __init__(self, limits: list[int], names: list[str] | None = None) -> None:
        self.schema = _FakeSchema(names or ["id"])
        self._limits = limits

    def search(self, *_args: Any, **_kwargs: Any) -> _FakeSearch:
        return _FakeSearch(self._limits)


def test_lance_query_limits_are_clamped() -> None:
    limits: list[int] = []
    store = LanceStore(local_dir=None, offline_only=True)
    store._open_table = lambda _name: _FakeTable(limits)  # type: ignore[method-assign]

    store._fts_query("sc_chunks", "murder", filters=[], limit=10**9)
    store._vector_query("sc_chunks", [0.0, 1.0], filters=[], limit=10**9)

    assert limits
    assert max(limits) <= 200
    assert 200 in limits

    # hybrid_search must also clamp its candidate window, independently of the
    # per-query ceiling above.
    hybrid_limits: list[int] = []
    store._fts_query = lambda _t, _q, *, filters, limit: (  # type: ignore[method-assign]
        hybrid_limits.append(int(limit)) or []
    )
    store.hybrid_search("sc_chunks", "murder", limit=10**9)
    assert hybrid_limits == [600]


# ---------------------------------------------------------------------------
# F16 - DuckDB LIKE wildcard escaping
# ---------------------------------------------------------------------------


def test_duckdb_like_wildcards_are_escaped(tmp_path: Path) -> None:
    manifest = _manifest_with_hc_partitions(1)
    store = DuckDBStore(manifest=manifest, offline_only=False, temp_dir=tmp_path / "tmp")
    executed: list[str] = []
    bound_params: list[Any] = []

    def _fake_describe(_dataset: str, _partitions, *, require_httpfs: bool) -> set[str]:
        return {"court_code", "court_name", "year", "judge", "commercial_safe"}

    def _fake_exec(sql: str, params=None, *, require_httpfs: bool = False):
        executed.append(sql)
        bound_params.extend(params or [])
        return ["count"], [(0,)]

    store._describe_partitions = _fake_describe  # type: ignore[method-assign]
    store._execute_with_timeout = _fake_exec  # type: ignore[method-assign]
    try:
        store.search_judgments(
            tier="high_court",
            judge="%_",
            year_from=2020,
            year_to=2020,
        )
    finally:
        store.close()
    assert any("ESCAPE '!'" in sql for sql in executed)
    assert "%!%!_%" in bound_params


# ---------------------------------------------------------------------------
# Ensure manifest helper still handles a real release-prefix path
# ---------------------------------------------------------------------------


def test_release_prefix_resolution_still_works(tmp_path: Path) -> None:
    local_part = tmp_path / "parquet" / "high_court" / "court=7_26" / "year=2024.parquet"
    local_part.parent.mkdir(parents=True)
    local_part.write_bytes(b"PAR1")
    m_path = tmp_path / "manifest.json"
    m_path.write_text(
        json.dumps(
            {
                "schema_version": "2.0",
                "datasets": {
                    "high_court": {
                        "license_spdx": "CC-BY-4.0",
                        "commercial_safe": True,
                        "partitions": [
                            {
                                "court_code": "7_26",
                                "year_min": 2024,
                                "year_max": 2024,
                                "rows": 1,
                                "s3_key": "releases/v2026.12.07/parquet/high_court/court=7_26/year=2024.parquet",
                            }
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    resolved = resolve_partitions(load_manifest(m_path), "high_court", base_dir=tmp_path)
    assert resolved == [str(local_part)]
