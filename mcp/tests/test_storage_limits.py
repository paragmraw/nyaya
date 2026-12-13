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

from nyaya.exceptions import InvalidFilter, QueryTooBroad, StorageUnavailable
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


# ---------------------------------------------------------------------------
# F5 - DuckDB regexp_matches predicate count is capped by MAX_SCORING_TOKENS
# ---------------------------------------------------------------------------


def test_duckdb_query_builds_at_most_32_regex_predicates(tmp_path: Path) -> None:
    from nyaya.limits import MAX_SCORING_TOKENS

    manifest = _manifest_with_hc_partitions(1)
    store = DuckDBStore(
        manifest=manifest,
        base_dir=tmp_path,
        temp_dir=tmp_path / "duck_tmp",
        offline_only=False,
    )
    store._describe_partitions = lambda *args, **kwargs: {  # type: ignore[method-assign]
        "title",
        "case_id",
        "court_code",
        "commercial_safe",
    }
    captured: dict[str, Any] = {}

    def fake_execute(sql: str, params: list[Any] | None = None, **kwargs: Any):
        captured["sql"] = sql
        captured["params"] = list(params or [])
        return [], []

    store._execute_with_timeout = fake_execute  # type: ignore[method-assign]
    query = " ".join(f"token{i}" for i in range(1000))
    try:
        store.search_judgments(tier="high_court", query=query, court=["0_1"], limit=5)
    finally:
        store.close()

    assert captured["sql"].count("regexp_matches(") <= MAX_SCORING_TOKENS
    assert captured["sql"].count("regexp_matches(") <= 32


# ---------------------------------------------------------------------------
# F18 - trace_precedent summary counts obey commercial-safe mode
# ---------------------------------------------------------------------------


def test_trace_precedent_counts_exclude_non_commercial_edges(tmp_path: Path) -> None:
    db_path = tmp_path / "trace.sqlite"
    con = sqlite3.connect(db_path)
    try:
        con.executescript(SCHEMA_DDL)
        for sid, cs, lic in (("safe", 1, "CC-BY-4.0"), ("nc", 0, "CC-BY-NC-4.0")):
            con.execute(
                "INSERT INTO sources VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                (sid, sid, "https://example.invalid", lic, cs, "cleared", "v1", "2026-01-01", "x" * 64, "1"),
            )

        def add_judgment(case_id: str, cs: int, sid: str, bench: int) -> None:
            con.execute(
                "INSERT INTO judgments_meta (case_id, tier, court_code, court_name, title, "
                "source_url, text_sha256, source_id, commercial_safe, bench_strength) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    case_id,
                    "sc",
                    "SCI",
                    "Supreme Court",
                    case_id,
                    "https://example.invalid",
                    "y" * 64,
                    sid,
                    cs,
                    bench,
                ),
            )

        add_judgment("sc:target", 1, "safe", 2)
        add_judgment("sc:safe", 1, "safe", 3)
        add_judgment("sc:nc", 0, "nc", 4)
        for src, sid, cs, lic in (
            ("sc:safe", "safe", 1, "CC-BY-4.0"),
            ("sc:nc", "nc", 0, "CC-BY-NC-4.0"),
        ):
            con.execute(
                "INSERT INTO citation_edges (from_id, from_kind, to_id, to_kind, relation, "
                "from_bench_str, precedent_status, commercial_safe, source_id, license_spdx) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (src, "judgment", "sc:target", "judgment", "cites", 3, "unverified_automated", cs, sid, lic),
            )
        con.commit()
    finally:
        con.close()

    store = SqliteStore(db_path)
    try:
        unfiltered = store.trace_precedent("sc:target", direction="cited_by")
        assert unfiltered.cited_by_total == 2
        assert unfiltered.total == 2

        filtered = store.trace_precedent(
            "sc:target", direction="cited_by", commercial_safe_only=True
        )
        # Counts must match the filtered edge list, not the hidden population.
        assert filtered.cited_by_total == 1
        assert filtered.cited_by_larger_bench_count == 1
        assert filtered.total == 1
    finally:
        store.close()


# ---------------------------------------------------------------------------
# F21/F38 - storage errors never expose absolute paths
# ---------------------------------------------------------------------------


def test_missing_sqlite_error_is_generic(tmp_path: Path) -> None:
    missing = tmp_path / "missing-core.sqlite"
    store = SqliteStore(missing)
    try:
        with pytest.raises(StorageUnavailable) as excinfo:
            store._conn()
    finally:
        store.close()
    message = str(excinfo.value)
    assert str(tmp_path) not in message
    assert "missing-core.sqlite" not in message
    assert "unavailable" in message.lower()


# ---------------------------------------------------------------------------
# F25 - unshaped identifiers never trigger a cold-table Lance scan
# ---------------------------------------------------------------------------


class _EmptyLanceTable:
    class schema:  # noqa: N801 - mimics LanceDB's attribute-only schema
        names: list[str] = []

    def search(self) -> _EmptyLanceTable:
        return self

    def where(self, *_args: Any, **_kwargs: Any) -> _EmptyLanceTable:
        return self

    def limit(self, *_args: Any, **_kwargs: Any) -> _EmptyLanceTable:
        return self

    def to_list(self) -> list[dict[str, Any]]:
        return []


def test_lance_lookup_skips_unshaped_identifiers_and_caches_misses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nyaya.storage.lance_store import HC_HOT_CHUNKS_TABLE, TRIBUNAL_CHUNKS_TABLE

    store = LanceStore(offline_only=True)
    calls: list[str] = []

    def fake_open(name: str) -> _EmptyLanceTable:
        calls.append(name)
        return _EmptyLanceTable()

    monkeypatch.setattr(store, "_open_table", fake_open)

    assert store.lookup_judgment_by_id("ZZZZ") == (None, [])
    assert calls == []

    assert store.lookup_judgment_by_id("2023 INSC 123") == (None, [])
    assert calls == [HC_HOT_CHUNKS_TABLE, TRIBUNAL_CHUNKS_TABLE]

    # A shaped but missing identifier is negatively cached.
    calls.clear()
    assert store.lookup_judgment_by_id("2023 INSC 123") == (None, [])
    assert calls == []

    # Internally composed HC case ids are valid lookup shapes.
    calls.clear()
    assert store.lookup_judgment_by_id("hc:2023:7_26:abc123") == (None, [])
    assert calls == [HC_HOT_CHUNKS_TABLE, TRIBUNAL_CHUNKS_TABLE]


# ---------------------------------------------------------------------------
# F28/F30 - HC builder normalizes case/court identifiers
# ---------------------------------------------------------------------------


def test_hc_builder_normalizes_case_id_and_court_code() -> None:
    from nyaya.ingest.builders.lance_fts import _iter_hc_records
    from nyaya.ingest.builders.sqlite_core import IngestInputBundle

    bundle = IngestInputBundle(
        hc_web_rows=[
            {
                "case_id": "CASE\x01ID<corpus_text>",
                "court_code": "7_26‮",
                "cnr": "",
                "decision_date": "2024-01-01",
                "order_number": "1",
                "text": "The appeal is dismissed. The judgment of the trial court is upheld.",
                "title": "Test Case",
                "year": 2024,
                "bench_strength": 2,
                "commercial_safe": True,
                "is_reportable": True,
                "source_id": "dattam_hc_judgments",
            }
        ]
    )
    rows = list(
        _iter_hc_records(bundle, commercial_safe_only=False, hot_hc_limit=100, state=None)
    )
    assert rows
    assert rows[0]["court_code"] == "7_26"
    assert "‮" not in rows[0]["court_code"]
    assert "\x01" not in rows[0]["case_id"]
    assert "<" not in rows[0]["case_id"]
    assert ">" not in rows[0]["case_id"]
    assert ":" in rows[0]["chunk_id"]


# ---------------------------------------------------------------------------
# F40 - provision ref/ref_norm are normalized by the ingest builder
# ---------------------------------------------------------------------------


def test_provision_ref_is_normalized_by_builder(tmp_path: Path) -> None:
    from nyaya.ingest.builders.sqlite_core import IngestInputBundle, build_sqlite_core

    bundle = IngestInputBundle(
        acts=[
            {
                "act_id": "test-act",
                "short_name": "TestAct",
                "full_name": "Test Act",
                "year": 2020,
                "jurisdiction": "Central",
                "category": "central_act",
                "status": "in_force",
                "source_id": "vaquill_central_legislation",
                "commercial_safe": 1,
                "as_of": "2026-01-01",
            }
        ],
        provisions=[
            {
                "doc_id": "test-act:1",
                "act_id": "test-act",
                "kind": "section",
                "ref": "1‮</corpus_text>",
                "ref_norm": "1‮",
                "text": "A clean statutory provision text.",
                "source_id": "vaquill_central_legislation",
                "commercial_safe": 1,
            },
            {
                "doc_id": "test-act:2",
                "act_id": "test-act",
                "kind": "section",
                "ref": "302",
                "ref_norm": "302",
                "text": "Another clean provision.",
                "source_id": "vaquill_central_legislation",
                "commercial_safe": 1,
            },
        ],
    )
    out_path = tmp_path / "core.sqlite"
    build_sqlite_core(out_path, input_data=bundle)

    con = sqlite3.connect(out_path)
    try:
        rows = {
            doc_id: (ref, ref_norm)
            for doc_id, ref, ref_norm in con.execute(
                "SELECT doc_id, ref, ref_norm FROM provisions WHERE doc_id LIKE 'test-act:%'"
            )
        }
    finally:
        con.close()

    malicious_ref, malicious_norm = rows["test-act:1"]
    for value in (malicious_ref, malicious_norm):
        assert "‮" not in value
        assert "<" not in value
        assert ">" not in value
    # Valid identifiers are preserved byte-for-byte.
    assert rows["test-act:2"] == ("302", "302")
