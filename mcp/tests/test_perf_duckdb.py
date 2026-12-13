"""TDD performance & OOM-proofing tests for ``nyaya.storage.duckdb_store``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from nyaya.storage.duckdb_store import DuckDBStore
from nyaya.storage.manifest import load_manifest
from tests.fixtures.mini_corpus.builder import _write_zstd_parquet

pytestmark = pytest.mark.slow


def _make_hc_table(rows: list[dict[str, Any]], *, include_wide_col: bool = False) -> pa.Table:
    data: dict[str, Any] = {
        "case_id": [r["case_id"] for r in rows],
        "cnr": [r.get("cnr", f"CNR{i}") for i, r in enumerate(rows)],
        "court_code": [r["court_code"] for r in rows],
        "court_name": [r.get("court_name", r["court_code"]) for r in rows],
        "bench": ["Principal"] * len(rows),
        "neutral_citation": [r.get("neutral_citation", f"NC:{i}") for i, r in enumerate(rows)],
        "title": [r["title"] for r in rows],
        "petitioner": ["P"] * len(rows),
        "respondent": ["State"] * len(rows),
        "judge": [r.get("judge", "Justice A") for r in rows],
        "author_judge": [r.get("judge", "Justice A") for r in rows],
        "bench_strength": pa.array([1] * len(rows), type=pa.int32()),
        "decision_date": [r.get("decision_date", "2024-06-01") for r in rows],
        "year": pa.array([r.get("year", 2024) for r in rows], type=pa.int32()),
        "disposal_nature": [r.get("disposal_nature", "Allowed") for r in rows],
        "case_type": [r.get("case_type", "WP") for r in rows],
        "act": [r.get("act", "Constitution") for r in rows],
        "commercial_safe": [True] * len(rows),
    }
    if include_wide_col:
        data["full_text"] = [r.get("full_text", "X" * 2048) for r in rows]
    return pa.table(data)


def _write_hc_manifest(
    root: Path,
    partitions_meta: list[dict[str, Any]],
    total_rows: int,
) -> Path:
    m_path = root / "manifest.json"
    m_path.write_text(
        json.dumps(
            {
                "schema_version": "2.0",
                "generated_at": "2026-11-22T00:00:00Z",
                "datasets": {
                    "high_court": {
                        "license_spdx": "CC-BY-4.0",
                        "commercial_safe": True,
                        "terms_status": "cleared",
                        "row_count": total_rows,
                        "partitions": partitions_meta,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return m_path


def _build_multi_hc_corpus(
    root: Path,
    court_specs: list[tuple[str, str, int, list[dict[str, Any]]]],
    *,
    include_wide_col: bool = False,
) -> DuckDBStore:
    parts_meta: list[dict[str, Any]] = []
    total_rows = 0
    for court_code, court_name, yr, rows in court_specs:
        rel = f"parquet/high_court/court={court_code}/year={yr}.parquet"
        tbl = _make_hc_table(rows, include_wide_col=include_wide_col)
        _write_zstd_parquet(tbl, root / rel)
        parts_meta.append(
            {
                "court_code": court_code,
                "court_name": court_name,
                "year_min": yr,
                "year_max": yr,
                "rows": len(rows),
                "s3_key": rel,
            }
        )
        total_rows += len(rows)
    m_path = _write_hc_manifest(root, parts_meta, total_rows)
    return DuckDBStore(
        manifest=load_manifest(m_path),
        base_dir=root,
        temp_dir=root / "duck_tmp",
        offline_only=True,
    )


def test_describe_partitions_cache_hit_and_close_clears(tmp_path: Path) -> None:
    store = _build_multi_hc_corpus(
        tmp_path,
        [
            (
                "7_26",
                "High Court of Delhi",
                2024,
                [{"case_id": "hc:2024:7_26:1", "court_code": "7_26", "court_name": "High Court of Delhi", "title": "A v. B"}],
            ),
            (
                "27_1",
                "High Court of Bombay",
                2024,
                [{"case_id": "hc:2024:27_1:1", "court_code": "27_1", "court_name": "High Court of Bombay", "title": "C v. D"}],
            ),
        ],
    )
    try:
        assert hasattr(store, "_schema_cache")
        assert hasattr(store, "_describe_partitions")

        executed_sql: list[str] = []
        orig_exec = store._execute_with_timeout

        def _spy(sql: str, params: list[Any] | None = None, *, require_httpfs: bool = False):
            executed_sql.append(sql)
            return orig_exec(sql, params, require_httpfs=require_httpfs)

        store._execute_with_timeout = _spy  # type: ignore[method-assign]

        store.search_judgments(tier="high_court", year_from=2024, year_to=2024)
        describe_count_1 = sum(1 for s in executed_sql if s.lstrip().upper().startswith("DESCRIBE "))
        assert describe_count_1 == 1

        store.search_judgments(tier="high_court", year_from=2024, year_to=2024, query="A")
        describe_count_2 = sum(1 for s in executed_sql if s.lstrip().upper().startswith("DESCRIBE "))
        assert describe_count_2 == 1

        store.aggregate("high_court", "court", filters={"year_from": 2024, "year_to": 2024})
        describe_count_3 = sum(1 for s in executed_sql if s.lstrip().upper().startswith("DESCRIBE "))
        assert describe_count_3 == 1

        store.close()
        assert len(store._schema_cache) == 0

        store.aggregate("high_court", "court", filters={"year_from": 2024, "year_to": 2024})
        describe_count_4 = sum(1 for s in executed_sql if s.lstrip().upper().startswith("DESCRIBE "))
        assert describe_count_4 == 2
    finally:
        store.close()


def test_describe_partitions_cache_lru_eviction_max_64(tmp_path: Path) -> None:
    rel = "parquet/high_court/court=7_26/year=2024.parquet"
    tbl = _make_hc_table(
        [{"case_id": "hc:2024:7_26:1", "court_code": "7_26", "court_name": "High Court of Delhi", "title": "A v. B"}]
    )
    _write_zstd_parquet(tbl, tmp_path / rel)
    m_path = _write_hc_manifest(
        tmp_path,
        [{"court_code": "7_26", "court_name": "High Court of Delhi", "year_min": 2024, "year_max": 2024, "rows": 1, "s3_key": rel}],
        1,
    )
    store = DuckDBStore(
        manifest=load_manifest(m_path),
        base_dir=tmp_path,
        temp_dir=tmp_path / "duck_tmp",
        offline_only=True,
    )
    try:
        uri = str(tmp_path / rel)
        for i in range(66):
            cols = store._describe_partitions(f"ds_{i}", [uri], require_httpfs=False)
            assert "case_id" in cols
        assert len(store._schema_cache) == 64
        assert ("ds_0", (uri,)) not in store._schema_cache
        assert ("ds_1", (uri,)) not in store._schema_cache
        assert ("ds_65", (uri,)) in store._schema_cache
    finally:
        store.close()


def test_aggregate_single_pass_exact_total_when_top_n_truncates(tmp_path: Path) -> None:
    specs = [
        (
            f"c{idx}",
            f"Court {idx}",
            2024,
            [
                {
                    "case_id": f"hc:2024:c{idx}:{j}",
                    "court_code": f"c{idx}",
                    "court_name": f"Court {idx}",
                    "title": f"Case {idx}-{j}",
                }
                for j in range(cnt)
            ],
        )
        for idx, cnt in [(1, 5), (2, 4), (3, 3), (4, 2), (5, 1)]
    ]
    store = _build_multi_hc_corpus(tmp_path, specs)
    try:
        executed_sql: list[str] = []
        orig_exec = store._execute_with_timeout

        def _spy(sql: str, params: list[Any] | None = None, *, require_httpfs: bool = False):
            executed_sql.append(sql)
            return orig_exec(sql, params, require_httpfs=require_httpfs)

        store._execute_with_timeout = _spy  # type: ignore[method-assign]

        res = store.aggregate(
            "high_court",
            "court",
            filters={"year_from": 2024, "year_to": 2024},
            top_n=2,
            sample_cases=0,
        )
        non_describe_sql = [s for s in executed_sql if not s.lstrip().upper().startswith("DESCRIBE ")]
        assert len(non_describe_sql) == 1
        assert "SUM(cnt) OVER ()" in non_describe_sql[0]

        assert res.total_matched == 15
        assert len(res.buckets) == 2
        assert res.buckets[0].key == "Court 1"
        assert res.buckets[0].count == 5
        assert res.buckets[0].share_pct == 33.33
        assert res.buckets[1].key == "Court 2"
        assert res.buckets[1].count == 4
        assert res.buckets[1].share_pct == 26.67

        empty_res = store.aggregate(
            "high_court",
            "court",
            filters={"year_from": 2020, "year_to": 2020},
            top_n=5,
            sample_cases=0,
        )
        assert empty_res.total_matched == 0
        assert empty_res.buckets == []
    finally:
        store.close()


def test_aggregate_sample_cases_lightweight_and_no_search_judgments(tmp_path: Path) -> None:
    specs = [
        (
            f"c{idx}",
            f"Court {idx}",
            2024,
            [
                {
                    "case_id": f"hc:2024:c{idx}:{j}",
                    "court_code": f"c{idx}",
                    "court_name": f"Court {idx}",
                    "title": f"Title {idx}-{j}",
                }
                for j in range(cnt)
            ],
        )
        for idx, cnt in [(1, 4), (2, 2), (3, 1), (4, 1)]
    ]
    store = _build_multi_hc_corpus(tmp_path, specs, include_wide_col=True)
    try:
        def _forbid_search(*_args: Any, **_kwargs: Any):
            raise AssertionError("aggregate() must not call search_judgments() for sample_cases")

        store.search_judgments = _forbid_search  # type: ignore[method-assign]

        executed_sql: list[str] = []
        orig_exec = store._execute_with_timeout

        def _spy(sql: str, params: list[Any] | None = None, *, require_httpfs: bool = False):
            executed_sql.append(sql)
            return orig_exec(sql, params, require_httpfs=require_httpfs)

        store._execute_with_timeout = _spy  # type: ignore[method-assign]

        res = store.aggregate(
            "high_court",
            "court",
            filters={"year_from": 2024, "year_to": 2024},
            top_n=5,
            sample_cases=2,
        )
        assert res.buckets[0].key == "Court 1"
        assert len(res.buckets[0].samples) == 2
        assert all(c.court == "Court 1" for c in res.buckets[0].samples)

        non_describe_sql = [s for s in executed_sql if not s.lstrip().upper().startswith("DESCRIBE ")]
        assert len(non_describe_sql) == 2  # 1 agg query + 1 lightweight sample query
        sample_sql = non_describe_sql[1]
        assert "ROW_NUMBER()" not in sample_sql
        assert "SELECT *" not in sample_sql
        assert "full_text" not in sample_sql
    finally:
        store.close()


def test_aggregate_sample_cases_searches_beyond_first_3_partitions_for_top_bucket(
    tmp_path: Path,
) -> None:
    # Partitions 0..2 (2025) each have 1 row for Small/Other/Third Court;
    # Partition 3 (2024) has 5 rows for Big Court (the top bucket!).
    specs = [
        (
            "c1",
            "Small Court",
            2025,
            [{"case_id": "hc:2025:c1:1", "court_code": "c1", "court_name": "Small Court", "title": "S1", "year": 2025}],
        ),
        (
            "c2",
            "Other Court",
            2025,
            [{"case_id": "hc:2025:c2:1", "court_code": "c2", "court_name": "Other Court", "title": "O1", "year": 2025}],
        ),
        (
            "c3",
            "Third Court",
            2025,
            [{"case_id": "hc:2025:c3:1", "court_code": "c3", "court_name": "Third Court", "title": "T1", "year": 2025}],
        ),
        (
            "c4",
            "Big Court",
            2024,
            [
                {
                    "case_id": f"hc:2024:c4:{j}",
                    "court_code": "c4",
                    "court_name": "Big Court",
                    "title": f"Big {j}",
                    "year": 2024,
                }
                for j in range(5)
            ],
        ),
    ]
    store = _build_multi_hc_corpus(tmp_path, specs)
    try:
        res = store.aggregate(
            "high_court",
            "court",
            filters={"year_from": 2024, "year_to": 2025},
            top_n=5,
            sample_cases=2,
        )
        assert res.buckets[0].key == "Big Court"
        # Must search beyond partitions[:3] and NEVER attach wrong-bucket samples
        assert len(res.buckets[0].samples) == 2
        assert all(c.court == "Big Court" for c in res.buckets[0].samples)
        assert all(c.case_id.startswith("hc:2024:c4:") for c in res.buckets[0].samples)
    finally:
        store.close()


def test_search_judgments_hc_diversity_multi_partition_bounded_union_and_pagination(
    tmp_path: Path,
) -> None:
    specs = [
        (
            "14_25",
            "High Court of Manipur",
            2025,
            [
                {
                    "case_id": f"hc:2025:14_25:{j}",
                    "court_code": "14_25",
                    "court_name": "High Court of Manipur",
                    "title": f"Manipur {j}",
                    "year": 2025,
                    "decision_date": f"2025-0{5 - j}-01",
                }
                for j in range(5)
            ],
        ),
        (
            "7_26",
            "High Court of Delhi",
            2024,
            [
                {
                    "case_id": f"hc:2024:7_26:{j}",
                    "court_code": "7_26",
                    "court_name": "High Court of Delhi",
                    "title": f"Delhi {j}",
                    "year": 2024,
                    "decision_date": f"2024-0{5 - j}-01",
                }
                for j in range(2)
            ],
        ),
        (
            "27_1",
            "High Court of Bombay",
            2024,
            [
                {
                    "case_id": f"hc:2024:27_1:{j}",
                    "court_code": "27_1",
                    "court_name": "High Court of Bombay",
                    "title": f"Bombay {j}",
                    "year": 2024,
                    "decision_date": f"2024-0{5 - j}-01",
                }
                for j in range(2)
            ],
        ),
        (
            "19_16",
            "High Court at Calcutta",
            2024,
            [
                {
                    "case_id": f"hc:2024:19_16:{j}",
                    "court_code": "19_16",
                    "court_name": "High Court at Calcutta",
                    "title": f"Calcutta {j}",
                    "year": 2024,
                    "decision_date": f"2024-0{5 - j}-01",
                }
                for j in range(2)
            ],
        ),
    ]
    store = _build_multi_hc_corpus(tmp_path, specs)
    try:
        executed_sql: list[str] = []
        orig_exec = store._execute_with_timeout

        def _spy(sql: str, params: list[Any] | None = None, *, require_httpfs: bool = False):
            executed_sql.append(sql)
            return orig_exec(sql, params, require_httpfs=require_httpfs)

        store._execute_with_timeout = _spy  # type: ignore[method-assign]

        page1, total1 = store.search_judgments(
            tier="high_court",
            year_from=2024,
            year_to=2025,
            limit=4,
            offset=0,
        )
        assert total1 == 11
        assert len(page1) == 4
        assert len({r["court_code"] for r in page1}) == 4

        assert all("ROW_NUMBER()" not in s for s in executed_sql)
        assert any("UNION ALL BY NAME" in s for s in executed_sql)

        page2, total2 = store.search_judgments(
            tier="high_court",
            year_from=2024,
            year_to=2025,
            limit=4,
            offset=4,
        )
        assert total2 == 11
        assert len(page2) == 4
        assert {r["case_id"] for r in page1}.isdisjoint({r["case_id"] for r in page2})
        assert len({r["court_code"] for r in page2}) == 4
    finally:
        store.close()


def test_search_judgments_hc_diversity_single_partition_no_row_number(tmp_path: Path) -> None:
    store = _build_multi_hc_corpus(
        tmp_path,
        [
            (
                "7_26",
                "High Court of Delhi",
                2024,
                [
                    {
                        "case_id": f"hc:2024:7_26:{j}",
                        "court_code": "7_26",
                        "court_name": "High Court of Delhi",
                        "title": f"Delhi {j}",
                        "year": 2024,
                    }
                    for j in range(3)
                ],
            ),
        ],
    )
    try:
        executed_sql: list[str] = []
        orig_exec = store._execute_with_timeout

        def _spy(sql: str, params: list[Any] | None = None, *, require_httpfs: bool = False):
            executed_sql.append(sql)
            return orig_exec(sql, params, require_httpfs=require_httpfs)

        store._execute_with_timeout = _spy  # type: ignore[method-assign]

        rows, total = store.search_judgments(tier="high_court", year_from=2024, year_to=2024, limit=2)
        assert total == 3
        assert len(rows) == 2
        assert all("ROW_NUMBER()" not in s and "UNION ALL BY NAME" not in s for s in executed_sql)
    finally:
        store.close()


def test_search_judgments_hc_diversity_selective_late_partitions_and_skew(
    tmp_path: Path,
) -> None:
    # 14 distinct court partitions: first 13 have unrelated rows; partition 13 has 10 matching rows.
    specs = [
        (
            f"c{i:02d}",
            f"Court {i}",
            2025,
            [
                {
                    "case_id": f"hc:2025:c{i:02d}:0",
                    "court_code": f"c{i:02d}",
                    "court_name": f"Court {i}",
                    "title": "Unrelated Dispute",
                    "year": 2025,
                }
            ],
        )
        for i in range(13)
    ]
    specs.append(
        (
            "c99",
            "Target Court",
            2024,
            [
                {
                    "case_id": f"hc:2024:c99:{j}",
                    "court_code": "c99",
                    "court_name": "Target Court",
                    "title": f"SpecialWrit Petition {j}",
                    "year": 2024,
                    "decision_date": f"2024-01-{10 + j:02d}",
                }
                for j in range(10)
            ],
        )
    )
    store = _build_multi_hc_corpus(tmp_path, specs)
    try:
        rows, total = store.search_judgments(
            tier="high_court",
            query="specialwrit",
            year_from=2024,
            year_to=2025,
            limit=10,
            offset=0,
        )
        assert total == 10
        assert len(rows) == 10
        assert all(r["court_code"] == "c99" for r in rows)

        page2, total2 = store.search_judgments(
            tier="high_court",
            query="specialwrit",
            year_from=2024,
            year_to=2025,
            limit=4,
            offset=6,
        )
        assert total2 == 10
        assert len(page2) == 4
    finally:
        store.close()
