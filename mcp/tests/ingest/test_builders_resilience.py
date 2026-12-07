"""TDD resilience regression tests for parquet_compact, sqlite_core, and citation_graph."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from nyaya.ingest.builders.citation_graph import (
    _build_known_provision_map,
    extract_sc_s3_pdf_citations,
    load_lecnet_edges,
)
from nyaya.ingest.builders.parquet_compact import (
    build_compacted_parquets,
    compact_ddl_streaming,
    compact_hc_streaming,
)
from nyaya.ingest.builders.sqlite_core import (
    IngestInputBundle,
    build_sqlite_core,
    create_mini_ingest_input,
)
from nyaya.storage.manifest import load_manifest
from tests.fixtures.mini_corpus.builder import make_minimal_pdf


def test_compact_hc_streaming_court_precedence_corrupt_files_and_tmp(tmp_path: Path) -> None:
    hc_root = tmp_path / "hc"
    p_27_1 = hc_root / "metadata" / "parquet" / "year=2024" / "court=27_1"
    p_7_26 = hc_root / "metadata" / "parquet" / "year=2023" / "court=7~26"
    p_mob = hc_root / "metadata" / "parquet_case_details" / "year=2024" / "court=27_1"
    p_27_1.mkdir(parents=True)
    p_7_26.mkdir(parents=True)
    p_mob.mkdir(parents=True)

    # File with canonical `court="27_1"` and NO `court_code` column -> must NOT default to "7_26"!
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "case_id": "hc:2024:27_1:1",
                    "court": "27_1",
                    "court_name": "High Court of Bombay",
                    "title": "A v. State",
                    "year": 2024,
                }
            ]
        ),
        p_27_1 / "metadata.parquet",
    )
    # File with empty `court` and tilde `court_code="7~26"` -> falls back to 7_26
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "case_id": "hc:2023:7_26:2",
                    "court": "",
                    "court_code": "7~26",
                    "court_name": "High Court of Delhi",
                    "title": "B v. State",
                    "year": 2023,
                }
            ]
        ),
        p_7_26 / "metadata.parquet",
    )
    # Corrupt / 0-byte parquet files must be skipped gracefully
    (p_27_1 / "zero.parquet").write_bytes(b"")
    (p_7_26 / "bad.parquet").write_bytes(b"GARBAGE")
    # Mobile file must be excluded
    pq.write_table(
        pa.Table.from_pylist([{"cnr": "MHHC01", "disposal_nature": "Disposed"}]),
        p_mob / "case_details.parquet",
    )

    out_dir = tmp_path / "out"
    custom_tmp = tmp_path / "custom_tmp"
    custom_tmp.mkdir()
    parts = compact_hc_streaming(
        hc_root,
        out_dir,
        memory_limit="64MB",
        threads=2,
        zstd_level=3,
        tmp_root=custom_tmp,
    )
    assert len(parts) == 2
    by_court = {p["court_code"]: p for p in parts}
    assert "27_1" in by_court
    assert "7_26" in by_court
    assert by_court["27_1"]["court_name"] == "High Court of Bombay"
    assert not (out_dir / ".duckdb_tmp").exists()
    assert list(custom_tmp.iterdir()) == []


def test_compact_ddl_streaming_clamps_dirty_years_and_cleans_tmp(tmp_path: Path) -> None:
    staged = tmp_path / "ddl"
    staged.mkdir()
    pq.write_table(
        pa.Table.from_pylist(
            [
                {"case_id": "d1", "state_code": "MH", "title": "Valid", "year": 2018},
                {"case_id": "d2", "state_code": "MH", "title": "Ancient typo", "year": 1800},
                {"case_id": "d3", "state_code": "MH", "title": "Future typo", "year": 99999},
                {"case_id": "d4", "state_code": "DL", "title": "Null year", "year": None},
            ]
        ),
        staged / "ddl.parquet",
    )
    out_dir = tmp_path / "out"
    custom_tmp = tmp_path / "tmp"
    custom_tmp.mkdir()
    parts = compact_ddl_streaming(
        staged,
        out_dir,
        memory_limit="64MB",
        threads=2,
        zstd_level=3,
        tmp_root=custom_tmp,
    )
    s3_keys = {p["s3_key"] for p in parts}
    assert s3_keys == {
        "parquet/district_court/state=MH/year=2018.parquet",
        "parquet/district_court/state=MH.parquet",
        "parquet/district_court/state=DL.parquet",
    }
    assert not (out_dir / ".duckdb_tmp").exists()
    assert list(custom_tmp.iterdir()) == []


def test_build_compacted_parquets_commercial_safe_sc_act_and_regulator_key(
    tmp_path: Path,
) -> None:
    bundle = IngestInputBundle(
        sc_judgments=[
            {
                "case_id": "sc:comm",
                "title": "Commercial Safe SC",
                "year": 2024,
                "acts_cited": [],
                "commercial_safe": True,
            },
            {
                "case_id": "sc:str_act",
                "title": "String Acts Cited SC",
                "year": 2024,
                "acts_cited": "IPC",
                "commercial_safe": True,
            },
            {
                "case_id": "sc:nc",
                "title": "Non-Commercial SC",
                "year": 2024,
                "acts_cited": ["IPC"],
                "commercial_safe": False,
            },
        ],
        hc_web_rows=[
            {"case_id": "hc:comm", "court_code": "7_26", "title": "HC Safe", "year": 2024, "commercial_safe": True},
            {"case_id": "hc:nc", "court_code": "7_26", "title": "HC NC", "year": 2024, "commercial_safe": False},
        ],
        tribunal_rows=[
            {"case_id": "tr:comm", "forum_code": "NCLAT", "title": "Trib Safe", "year": 2024, "commercial_safe": True},
            {"case_id": "tr:nc", "forum_code": "NCLAT", "title": "Trib NC", "year": 2024, "commercial_safe": False},
        ],
        regulator_order_rows=[
            {"case_id": "reg:comm", "regulator_code": "SEBI", "title": "Reg Safe", "year": 2024, "commercial_safe": True},
            {"case_id": "reg:nc", "regulator_code": "SEBI", "title": "Reg NC", "year": 2024, "commercial_safe": False},
        ],
        ddl_district_rows=[
            {"case_id": "dc:nc", "state_code": "MH", "title": "DDL", "year": 2016, "commercial_safe": False}
        ],
    )
    out_dir = tmp_path / "build"
    manifest_path = build_compacted_parquets(
        out_dir,
        input_data=bundle,
        commercial_safe_only=True,
        memory_limit="64MB",
        zstd_level=3,
        tmp_root=tmp_path / "tmp",
    )
    manifest = load_manifest(manifest_path)
    assert manifest.datasets["supreme_court"].row_count == 2
    assert manifest.datasets["high_court"].row_count == 1
    assert manifest.datasets["tribunal"].row_count == 1
    assert manifest.datasets["regulator"].row_count == 1
    assert manifest.datasets["district_court"].row_count == 0
    assert manifest.datasets["regulator"].partitions[0].s3_key == "parquet/regulator/regulator=SEBI.parquet"

    con = duckdb.connect(":memory:")
    try:
        sc_path = (out_dir / manifest.datasets["supreme_court"].partitions[0].s3_key).as_posix()
        sc_rows = {
            r[0]: r[1]
            for r in con.execute(f"SELECT case_id, act FROM read_parquet('{sc_path}')").fetchall()
        }
        assert sc_rows["sc:comm"] == ""
        assert sc_rows["sc:str_act"] == "IPC"
    finally:
        con.close()


def test_sqlite_core_fk_resilience_dedupe_and_cited_by_count(tmp_path: Path) -> None:
    bundle = create_mini_ingest_input()
    # Remove constitution from acts to test auto-seeding when provision_amendments references it
    bundle.acts = [a for a in bundle.acts if a["act_id"] != "constitution"]
    # Put repealed act BEFORE replacement act and reference a missing source_id
    bundle.acts.insert(
        0,
        {
            "act_id": "old-act-1950",
            "short_name": "OldAct",
            "full_name": "Old Act 1950",
            "year": 1950,
            "replaced_by_act": "new-act-2025",
            "source_id": "nonexistent_source",
            "commercial_safe": 1,
        },
    )
    bundle.acts.append(
        {
            "act_id": "new-act-2025",
            "short_name": "NewAct",
            "full_name": "New Act 2025",
            "year": 2025,
            "source_id": "vaquill_central_legislation",
            "commercial_safe": 1,
        }
    )
    bundle.provisions.append(
        {
            "doc_id": "it-act-1961:10",
            "act_id": "it-act-1961",
            "act_short": "ITAct1961",
            "kind": "section",
            "ref": "10",
            "title": "Incomes not included in total income",
            "text": "In computing the total income of a previous year of any person, certain incomes shall not be included.",
        }
    )
    # Duplicate case_id: commercial-safe SC row vs non-commercial ILDC row
    dup_id = bundle.sc_judgments[0]["case_id"]
    bundle.ildc_rows.append(
        {
            "case_id": dup_id,
            "title": "ILDC Overwrite Attempt",
            "year": "",
            "bench_strength": "two",
            "text": "Should not overwrite commercial-safe SC row.",
            "source_id": "ildc",
            "commercial_safe": False,
        }
    )
    # Invalid JSON string in cause_lists.advocates
    bundle.cause_lists.append(
        {
            "court": "SCI",
            "cause_list_date": "2026-12-01",
            "advocates": "[not valid json",
            "source_url": "https://www.sci.gov.in",
        }
    )

    out_db = tmp_path / "nyaya-core.sqlite"
    build_sqlite_core(out_db, input_data=bundle, commercial_safe_only=False)
    assert out_db.is_file()
    assert not out_db.with_suffix(".sqlite.staging").exists()

    con = sqlite3.connect(out_db)
    try:
        sc_row = con.execute(
            "SELECT commercial_safe, source_id FROM judgments_meta WHERE case_id = ?",
            (dup_id,),
        ).fetchone()
        assert sc_row is not None and sc_row[0] == 1 and sc_row[1] == "dattam_sc_judgments"

        it_status = con.execute(
            "SELECT status FROM provisions WHERE doc_id = 'it-act-1961:10'"
        ).fetchone()
        assert it_status is not None and it_status[0] == "repealed"

        cited_cnt = con.execute(
            "SELECT cited_by_count FROM judgments_meta WHERE case_id = 'sc:2017:puttaswamy'"
        ).fetchone()[0]
        edge_cnt = con.execute(
            "SELECT count(*) FROM citation_edges WHERE to_id = 'sc:2017:puttaswamy' AND to_kind = 'judgment' AND from_kind = 'judgment'"
        ).fetchone()[0]
        assert cited_cnt >= edge_cnt

        bad_adv = con.execute(
            "SELECT advocates_json FROM cause_lists WHERE cause_list_date = '2026-12-01'"
        ).fetchone()[0]
        assert isinstance(json.loads(bad_adv), list)
    finally:
        con.close()


def test_citation_graph_lecnet_bom_dead_letter_and_fast_provision_map(tmp_path: Path) -> None:
    # 1. Fast provision map matches canonical keys without calling parse_citations
    pmap = _build_known_provision_map(
        [
            {"doc_id": "constitution:art:21", "act_short": "Constitution", "ref": "21"},
            {"doc_id": "constitution:sch:7", "act_short": "Constitution", "ref": "Schedule 7"},
            {"doc_id": "cpc-1908:O7-R11", "act_short": "CPC", "ref": "Order 7 Rule 11"},
            {"doc_id": "ipc-1860:420", "act_short": "IPC", "ref": "420"},
            {"doc_id": "sebi-lodr-2015:30", "act_short": "SEBI-LODR", "ref": "30"},
        ]
    )
    assert pmap["statute::Constitution::21"] == "constitution:art:21"
    assert pmap["statute::Constitution::SCH7"] == "constitution:sch:7"
    assert pmap["statute::CPC::O7-R11"] == "cpc-1908:O7-R11"
    assert pmap["statute::IPC::420"] == "ipc-1860:420"
    assert pmap["regulation::SEBI-LODR::30"] == "sebi-lodr-2015:30"

    # 2. LeCNet BOM CSV + corrupt JSON skipped gracefully
    lecnet_dir = tmp_path / "lecnet"
    lecnet_dir.mkdir()
    (lecnet_dir / "edges.csv").write_bytes(
        "\ufefffrom_id,to_id,quoting_excerpt\nsc:a,sc:b,Relied upon\n".encode("utf-8")
    )
    (lecnet_dir / "corrupt.json").write_text("{bad json", encoding="utf-8")
    edges = load_lecnet_edges(lecnet_dir, [{"case_id": "sc:a"}, {"case_id": "sc:b"}])
    assert len(edges) == 1
    assert edges[0]["from_id"] == "sc:a"
    assert edges[0]["to_id"] == "sc:b"

    # 3. S3 PDF citation dead-letter + malformed trailing JSONL recovery
    from nyaya.storage.sqlite_store import SCHEMA_DDL

    db_path = tmp_path / "cg.sqlite"
    con = sqlite3.connect(db_path)
    try:
        con.executescript(SCHEMA_DDL)
        con.execute(
            "INSERT INTO sources VALUES ('dattam_sc_judgments','SC','https://example.com','CC-BY-4.0',1,'cleared','v1','2026-01-01','sha',0,NULL)"
        )
        for cid, key in (("sc:ok", "ok.pdf"), ("sc:bad", "bad.pdf")):
            con.execute(
                "INSERT INTO judgments_meta (case_id,tier,court_code,court_name,title,year,pdf_s3_bucket,pdf_s3_key,source_url,text_sha256,source_id,commercial_safe) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cid,
                    "sc",
                    "SCI",
                    "Supreme Court of India",
                    f"Case {cid}",
                    2024,
                    "indian-supreme-court-judgments",
                    key,
                    "https://example.com",
                    "sha",
                    "dattam_sc_judgments",
                    1,
                ),
            )
        con.commit()
    finally:
        con.close()

    work_dir = tmp_path / "cg_work"
    cit_dir = work_dir / "citations"
    cit_dir.mkdir(parents=True)
    # Seed a malformed trailing JSONL line that must not crash resume
    (cit_dir / "extracted_edges.jsonl").write_text(
        json.dumps({"from_id": "sc:ok", "from_kind": "judgment", "to_id": "sc:bad", "to_kind": "judgment", "relation": "cites"})
        + "\n{truncated",
        encoding="utf-8",
    )

    good_pdf = make_minimal_pdf(["1. Reference to AIR 1973 SC 1461."])

    def _loader(url: str) -> bytes:
        if "bad.pdf" in url:
            raise ValueError("corrupt upstream")
        return good_pdf

    res1 = extract_sc_s3_pdf_citations(db_path, work_dir, pdf_loader=_loader, max_workers=2)
    assert res1["processed"] == 1
    assert res1["failed"] == 1
    failed_file = cit_dir / "failed_ids.txt"
    assert failed_file.is_file()
    assert "sc:bad" in failed_file.read_text(encoding="utf-8")

    # Resume must skip both processed sc:ok and dead-lettered sc:bad
    calls2: list[str] = []

    def _loader2(url: str) -> bytes:
        calls2.append(url)
        return good_pdf

    res2 = extract_sc_s3_pdf_citations(db_path, work_dir, pdf_loader=_loader2)
    assert calls2 == []
    assert res2["processed"] == 0


def test_compact_hc_streaming_batched_heterogeneous_and_year_pruning(tmp_path: Path) -> None:
    staged = tmp_path / "hc_staged"
    # 1) year=2019 path must be pruned before reading (we even put corrupt bytes to prove it isn't opened,
    #    actually _validate_parquet_files validates headers first so make it a valid parquet that would fail if included)
    old_dir = staged / "metadata" / "parquet" / "year=2019" / "court=7_26"
    old_dir.mkdir(parents=True)
    pq.write_table(
        pa.table({"case_id": ["hc:old"], "court_code": ["7_26"], "year": [2019]}),
        old_dir / "old.parquet",
    )

    # 2) Three valid year=2022 files across courts (including heterogeneous optional court_name & commercial_safe)
    y22_dir = staged / "metadata" / "parquet" / "year=2022" / "court=7_26"
    y22_dir.mkdir(parents=True)
    pq.write_table(
        pa.table(
            {
                "case_id": ["hc:22a"],
                "court_code": ["7_26"],
                "court_name": ["Bombay HC"],
                "decision_date": ["2022-03-01"],
                "year": [2022],
                "commercial_safe": [True],
            }
        ),
        y22_dir / "part1.parquet",
    )
    pq.write_table(
        pa.table(
            {
                "case_id": ["hc:22b"],
                "court_code": ["7_26"],
                "decision_date": ["2022-05-01"],
                "year": [2022],
            }
        ),
        y22_dir / "part2.parquet",
    )

    y23_dl = staged / "metadata" / "parquet" / "year=2023" / "court=DL"
    y23_dl.mkdir(parents=True)
    pq.write_table(
        pa.table(
            {
                "case_id": ["hc:dl23"],
                "court_code": ["DL"],
                "court_name": ["Delhi HC"],
                "decision_date": ["2023-07-10"],
                "year": [2023],
                "commercial_safe": [True],
            }
        ),
        y23_dl / "part3.parquet",
    )

    # 3) Non-hive flat file containing mixed 2018 (filtered by SQL WHERE) + 2021 (kept) rows, without court_name
    flat_dir = staged / "metadata" / "parquet" / "misc"
    flat_dir.mkdir(parents=True)
    pq.write_table(
        pa.table(
            {
                "case_id": ["hc:misc18", "hc:misc21"],
                "court": ["KAR", "DL"],
                "year": [2018, 2021],
            }
        ),
        flat_dir / "mixed.parquet",
    )

    out_dir = tmp_path / "hc_out"
    parts = compact_hc_streaming(
        staged,
        out_dir,
        year_from=2020,
        batch_size=2,
        tmp_root=tmp_path / "tmp",
    )
    keys = {p["s3_key"]: p for p in parts}
    assert sorted(keys) == [
        "parquet/high_court/court=7_26/decade=2020s.parquet",
        "parquet/high_court/court=DL/decade=2020s.parquet",
    ]
    assert keys["parquet/high_court/court=7_26/decade=2020s.parquet"]["rows"] == 2
    assert keys["parquet/high_court/court=7_26/decade=2020s.parquet"]["court_name"] == "Bombay HC"
    assert keys["parquet/high_court/court=DL/decade=2020s.parquet"]["rows"] == 2
    assert keys["parquet/high_court/court=DL/decade=2020s.parquet"]["court_name"] == "Delhi HC"

    con = duckdb.connect(":memory:")
    try:
        rows_dl = con.execute(
            f"SELECT case_id, year FROM read_parquet('{(out_dir / 'parquet/high_court/court=DL/decade=2020s.parquet').as_posix()}')"
        ).fetchall()
        assert {(r[0], r[1]) for r in rows_dl} == {("hc:dl23", 2023), ("hc:misc21", 2021)}
    finally:
        con.close()


def test_compact_ddl_streaming_batched_mixed_parquet_and_csv(tmp_path: Path) -> None:
    staged = tmp_path / "ddl_staged"
    staged.mkdir(parents=True)
    # 3 parquet files + 2 csv files -> forces multiple batches with batch_size=2
    for idx, (st, yr) in enumerate([("MH", 2016), ("MH", 2016), ("DL", 2017)]):
        tbl_dict: dict[str, list[Any]] = {
            "ddl_case_id": [f"ddl:p{idx}"],
            "state": [st],
            "year": [yr],
            "judge_predicted_religion": ["X"],  # banned demographic column
        }
        if idx == 0:
            tbl_dict["state_code"] = [st]
            tbl_dict["decision_date"] = ["2016-04-01"]
        pq.write_table(pa.table(tbl_dict), staged / f"p{idx}.parquet")

    (staged / "c0.csv").write_text(
        "ddl_case_id,state,year,petitioner_religion\nddl:c0,MH,2016,X\n",
        encoding="utf-8",
    )
    (staged / "c1.csv").write_text(
        "ddl_case_id,state_code,year,predicted_caste\nddl:c1,DL,2017,Y\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "ddl_out"
    parts = compact_ddl_streaming(staged, out_dir, batch_size=2, tmp_root=tmp_path / "tmp")
    keys = {p["s3_key"]: p for p in parts}
    assert sorted(keys) == [
        "parquet/district_court/state=DL/year=2017.parquet",
        "parquet/district_court/state=MH/year=2016.parquet",
    ]
    assert keys["parquet/district_court/state=MH/year=2016.parquet"]["rows"] == 3
    assert keys["parquet/district_court/state=DL/year=2017.parquet"]["rows"] == 2

    for rel in keys:
        pf = pq.ParquetFile(out_dir / rel)
        col_names = set(pf.schema_arrow.names)
        assert "judge_predicted_religion" not in col_names
        assert "petitioner_religion" not in col_names
        assert "predicted_caste" not in col_names
        tbl = pf.read()
        assert tbl["commercial_safe"].to_pylist() == [False] * tbl.num_rows


def test_build_compacted_parquets_merges_baseline_sc_rows(tmp_path: Path) -> None:
    from dataclasses import replace

    bundle = create_mini_ingest_input()
    baseline_sc = [j for j in bundle.sc_judgments]
    assert len(baseline_sc) >= 2

    # Build a baseline directory with 2 SC rows (one overlapping, one static-only)
    base_dir = tmp_path / "baseline"
    static_row = dict(baseline_sc[1])
    static_row["case_id"] = "overthelex:1999:1"
    static_row["title"] = "Static OverTheLex Case"
    static_bundle = replace(
        bundle,
        sc_judgments=[baseline_sc[0], static_row],
        hc_web_rows=[],
        hc_mobile_rows=[],
        tribunal_rows=[],
        regulator_order_rows=[],
        ddl_district_rows=[],
    )
    base_manifest = build_compacted_parquets(
        base_dir,
        input_data=static_bundle,
        datasets={"supreme_court"},
    )

    # Fresh daily bundle updates baseline_sc[0].title and omits static_row
    updated_first = dict(baseline_sc[0])
    updated_first["title"] = "Updated Daily Dattam Title"
    daily_bundle = replace(
        bundle,
        sc_judgments=[updated_first],
        hc_web_rows=[],
        hc_mobile_rows=[],
        tribunal_rows=[],
        regulator_order_rows=[],
        ddl_district_rows=[],
    )
    out_dir = tmp_path / "daily_out"
    manifest_path = build_compacted_parquets(
        out_dir,
        input_data=daily_bundle,
        datasets={"supreme_court"},
        baseline_manifest=base_manifest,
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["datasets"]["supreme_court"]["row_count"] == 2

    sc_tbl = pq.ParquetFile(out_dir / "parquet" / "supreme_court" / "sc_metadata.parquet").read()
    by_id = {r["case_id"]: r["title"] for r in sc_tbl.to_pylist()}
    assert by_id[str(baseline_sc[0]["case_id"])] == "Updated Daily Dattam Title"
    assert by_id["overthelex:1999:1"] == "Static OverTheLex Case"

