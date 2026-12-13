"""TDD tests for Task 1.3: treatment classification, title+year resolution,
Zenodo LeCNet loading, and resumable S3 SC PDF citation extraction.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from nyaya.ingest.builders.citation_graph import (
    build_citation_edges_for_corpus,
    extract_sc_s3_pdf_citations,
    load_lecnet_edges,
)
from nyaya.ingest.extract.citations import (
    classify_citation_treatment,
    extract_citation_edges,
)
from nyaya.storage.sqlite_store import SCHEMA_DDL
from tests.fixtures.mini_corpus.builder import make_minimal_pdf

pytestmark = pytest.mark.slow


def test_classify_citation_treatment_signals() -> None:
    assert classify_citation_treatment("The rule in ADM Jabalpur was overruled in Puttaswamy.") == "overruled"
    assert classify_citation_treatment("That observation was held per incuriam by the Bench.") == "overruled"
    assert classify_citation_treatment("The High Court order is set aside.") == "overruled"

    assert classify_citation_treatment("This decision was distinguished on facts.") == "distinguished"
    assert classify_citation_treatment("The ratio is not applicable to criminal appeals.") == "distinguished"
    assert classify_citation_treatment("The precedent is inapplicable here.") == "distinguished"
    assert classify_citation_treatment("That ruling must be confined to its facts.") == "distinguished"

    assert classify_citation_treatment("Relied upon AIR 1973 SC 1461 for basic structure.") == "relied_on"
    assert classify_citation_treatment("We relied on (2017) 10 SCC 1.") == "relied_on"
    assert classify_citation_treatment("Following (2017) 10 SCC 1, privacy is fundamental.") == "relied_on"
    assert classify_citation_treatment("Followed in subsequent Constitution Bench rulings.") == "relied_on"
    assert classify_citation_treatment("The principle was affirmed by nine judges.") == "relied_on"
    assert classify_citation_treatment("The Constitution Bench judgment is binding on us.") == "relied_on"
    assert classify_citation_treatment("We applied the proportionality test.") == "relied_on"

    assert classify_citation_treatment("See also AIR 1978 SC 597 for a discussion.") == "referred"
    assert classify_citation_treatment("") == "referred"


def test_extract_citation_edges_treatment_and_title_year_resolution() -> None:
    text = (
        "10. Following Kesavananda Bharati v. State of Kerala (1973), Parliament cannot "
        "destroy the basic structure under Article 368. "
        + ("This constitutional principle governs legislative competence across India. " * 3)
        + "11. However, A.K. Gopalan vs. State of Madras (1950) was overruled by later benches. "
        + ("The Court examined the scope of free speech and statutory overbreadth in detail. " * 3)
        + "12. Moreover, Shreya Singhal v. Union of India (2015) 5 SCC 1 was distinguished on facts."
    )
    known_title_year_map = {
        ("Kesavananda Bharati v. State of Kerala", 1973): "sc:1973:kesavananda",
        ("A.K. Gopalan v. State of Madras", 1950): "sc:1950:gopalan",
        ("Shreya Singhal v. Union of India", 2015): "sc:2015:shreya-singhal",
    }
    known_judgment_map = {
        "judgment::SCC::2015:5::1": "sc:2015:shreya-singhal",
    }
    known_provision_map = {
        "statute::Constitution::368": "constitution:art:368",
    }

    edges = extract_citation_edges(
        from_id="sc:2017:puttaswamy",
        from_kind="judgment",
        text=text,
        from_year=2017,
        from_bench_strength=9,
        known_judgment_map=known_judgment_map,
        known_provision_map=known_provision_map,
        known_title_year_map=known_title_year_map,
    )

    by_target = {e["to_id"]: e for e in edges}
    assert by_target["sc:1973:kesavananda"]["relation"] == "cites"
    assert by_target["sc:1973:kesavananda"]["treatment"] == "relied_on"
    assert by_target["sc:1973:kesavananda"]["precedent_status"] == "unverified_automated"

    assert by_target["sc:1950:gopalan"]["relation"] == "cites"
    assert by_target["sc:1950:gopalan"]["treatment"] == "overruled"

    assert by_target["sc:2015:shreya-singhal"]["relation"] == "cites"
    assert by_target["sc:2015:shreya-singhal"]["treatment"] == "distinguished"

    assert by_target["constitution:art:368"]["relation"] == "interprets"
    assert "treatment" in by_target["constitution:art:368"]

    # Also test build_citation_edges_for_corpus with known_title_year_map
    corpus_edges = build_citation_edges_for_corpus(
        sc_judgments=[
            {
                "case_id": "sc:1973:kesavananda",
                "title": "Kesavananda Bharati v. State of Kerala",
                "year": 1973,
                "bench_strength": 13,
                "text": "1. Basic structure.",
            },
            {
                "case_id": "sc:2017:puttaswamy",
                "title": "Justice K.S. Puttaswamy v. Union of India",
                "year": 2017,
                "bench_strength": 9,
                "text": "1. Relied upon Kesavananda Bharati v. State of Kerala (1973) and Foo v. Bar (2001).",
            },
        ],
        hc_judgments=[],
        known_title_year_map={("Foo v. Bar", 2001): "sc:2001:foo"},
    )
    targets = {(e["from_id"], e["to_id"]): e for e in corpus_edges}
    assert ("sc:2017:puttaswamy", "sc:1973:kesavananda") in targets
    assert targets[("sc:2017:puttaswamy", "sc:1973:kesavananda")]["treatment"] == "relied_on"
    assert ("sc:2017:puttaswamy", "sc:2001:foo") in targets


def test_load_lecnet_edges_csv_json_parquet_and_dedup(tmp_path: Path) -> None:
    sc_judgments = [
        {
            "case_id": "sc:1973:kesavananda",
            "neutral_citation": None,
            "air_citation": "AIR 1973 SC 1461",
            "scc_citation": "(1973) 4 SCC 225",
            "scr_citation": "[1973] Supp SCR 1",
            "title": "Kesavananda Bharati v. State of Kerala",
            "year": 1973,
            "bench_strength": 13,
        },
        {
            "case_id": "sc:2017:puttaswamy",
            "neutral_citation": "2017 INSC 801",
            "scc_citation": "(2017) 10 SCC 1",
            "title": "Justice K.S. Puttaswamy (Retd.) v. Union of India",
            "year": 2017,
            "bench_strength": 9,
        },
        {
            "case_id": "sc:2015:shreya-singhal",
            "neutral_citation": "2015 INSC 254",
            "air_citation": "AIR 2015 SC 1523",
            "title": "Shreya Singhal v. Union of India",
            "year": 2015,
            "bench_strength": 2,
        },
    ]

    staged = tmp_path / "lecnet"
    staged.mkdir()

    # 1. Nodes in CSV
    with (staged / "nodes.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["node_id", "neutral_citation", "air_citation", "scc_citation", "title", "year"],
        )
        writer.writeheader()
        writer.writerow(
            {
                "node_id": "N1",
                "neutral_citation": "",
                "air_citation": "AIR 1973 SC 1461",
                "scc_citation": "",
                "title": "",
                "year": "1973",
            }
        )
        writer.writerow(
            {
                "node_id": "N2",
                "neutral_citation": "2017 INSC 801",
                "air_citation": "",
                "scc_citation": "",
                "title": "",
                "year": "2017",
            }
        )
        writer.writerow(
            {
                "node_id": "N2_DUP",
                "neutral_citation": "",
                "air_citation": "",
                "scc_citation": "(2017) 10 SCC 1",
                "title": "",
                "year": "2017",
            }
        )
        writer.writerow(
            {
                "node_id": "N3",
                "neutral_citation": "",
                "air_citation": "",
                "scc_citation": "",
                "title": "Shreya Singhal vs. Union of India",
                "year": "2015",
            }
        )
        writer.writerow(
            {
                "node_id": "N_UNMAPPED",
                "neutral_citation": "",
                "air_citation": "",
                "scc_citation": "",
                "title": "Unmapped Case v. State",
                "year": "1999",
            }
        )

    # 2. Edges across CSV, JSON, and Parquet (including self-loop, post-map self-loop, blank, dup)
    with (staged / "edges.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["source", "target"])
        writer.writeheader()
        writer.writerow({"source": "N2", "target": "N1"})
        writer.writerow({"source": "N2", "target": "N2_DUP"})  # post-map self-loop!
        writer.writerow({"source": "N1", "target": "N1"})  # direct self-loop!
        writer.writerow({"source": "", "target": "N1"})  # blank!

    (staged / "extra_edges.json").write_text(
        json.dumps(
            [
                {"from_id": "N3", "to_id": "N1"},
                {"from_id": "N2", "to_id": "N1"},  # duplicate of CSV edge
            ]
        ),
        encoding="utf-8",
    )

    pq_tbl = pa.table({"citing_id": ["N3"], "cited_id": ["N_UNMAPPED"]})
    pq.write_table(pq_tbl, staged / "more_edges.parquet")

    edges = load_lecnet_edges(staged, sc_judgments)
    pairs = {(e["from_id"], e["to_id"]) for e in edges}

    assert pairs == {
        ("sc:2017:puttaswamy", "sc:1973:kesavananda"),
        ("sc:2015:shreya-singhal", "sc:1973:kesavananda"),
        ("sc:2015:shreya-singhal", "lecnet:N_UNMAPPED"),
    }
    assert len(edges) == 3
    for e in edges:
        assert e["from_kind"] == "judgment"
        assert e["to_kind"] == "judgment"
        assert e["relation"] == "cites"
        assert e["treatment"] == "referred"
        assert e["precedent_status"] == "unverified_automated"

    putta_edge = next(e for e in edges if e["from_id"] == "sc:2017:puttaswamy")
    assert putta_edge["from_year"] == 2017
    assert putta_edge["from_bench_str"] == 9


def _seed_test_sqlite(db_path: Path, *, legacy_no_treatment: bool = False) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.executescript(SCHEMA_DDL)
        if legacy_no_treatment:
            # Ensure citation_edges lacks treatment column for backward-compat test
            cols = {row[1] for row in con.execute("PRAGMA table_info(citation_edges)").fetchall()}
            if "treatment" in cols:
                con.execute("ALTER TABLE citation_edges DROP COLUMN treatment")

        con.execute(
            "INSERT INTO sources VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "dattam_sc_judgments",
                "Dattam SC",
                "https://indian-supreme-court-judgments.s3.ap-south-1.amazonaws.com",
                "CC-BY-4.0",
                1,
                "cleared",
                "2026-11",
                "2026-11-28",
                "abc",
                3,
                None,
            ),
        )
        con.execute(
            "INSERT INTO acts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "constitution",
                "Constitution",
                "Constitution of India",
                1950,
                None,
                "Central",
                "constitution",
                "in_force",
                "1950-01-26",
                None,
                None,
                "sqlite_core",
                "dattam_sc_judgments",
                1,
                "2026-11-28",
            ),
        )
        con.execute(
            "INSERT INTO provisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "constitution:art:21",
                "constitution",
                "Constitution",
                "article",
                "21",
                "21",
                21,
                None,
                None,
                "Part III",
                "Protection of life and personal liberty",
                "No person shall be deprived of his life or personal liberty.",
                "in_force",
                "1950-01-26",
                None,
                "{}",
                "dattam_sc_judgments",
                "https://example.com",
                "sha21",
                1,
            ),
        )
        judgments: list[tuple[Any, ...]] = [
            (
                "sc:1973:kesavananda",
                "sc",
                "SCI",
                "Supreme Court of India",
                "Full Court",
                None,
                None,
                "AIR 1973 SC 1461",
                "(1973) 4 SCC 225",
                "[1973] Supp SCR 1",
                "Kesavananda Bharati v. State of Kerala",
                "Kesavananda Bharati",
                "State of Kerala",
                "1973-04-24",
                1973,
                "S.M. Sikri",
                "S.M. Sikri",
                13,
                "Disposed",
                "WP",
                "[]",
                1,
                "indian-supreme-court-judgments",
                "data/pdf/year=1973/english/kesavananda.pdf",
                "https://indian-supreme-court-judgments.s3.ap-south-1.amazonaws.com/data/pdf/year=1973/english/kesavananda.pdf",
                "sha1",
                0,
                0,
                "dattam_sc_judgments",
                1,
            ),
            (
                "sc:1978:maneka",
                "sc",
                "SCI",
                "Supreme Court of India",
                "Constitution Bench",
                None,
                None,
                "AIR 1978 SC 597",
                "(1978) 1 SCC 248",
                None,
                "Maneka Gandhi v. Union of India",
                "Maneka Gandhi",
                "Union of India",
                "1978-01-25",
                1978,
                "M.H. Beg",
                "P.N. Bhagwati",
                7,
                "Allowed",
                "WP",
                "[]",
                1,
                "indian-supreme-court-judgments",
                "data/pdf/year=1978/english/maneka.pdf",
                "https://indian-supreme-court-judgments.s3.ap-south-1.amazonaws.com/data/pdf/year=1978/english/maneka.pdf",
                "sha2",
                0,
                0,
                "dattam_sc_judgments",
                1,
            ),
            (
                "sc:2017:puttaswamy",
                "sc",
                "SCI",
                "Supreme Court of India",
                "Constitution Bench",
                None,
                "2017 INSC 801",
                None,
                "(2017) 10 SCC 1",
                None,
                "Justice K.S. Puttaswamy v. Union of India",
                "Justice K.S. Puttaswamy",
                "Union of India",
                "2017-08-24",
                2017,
                "J.S. Khehar",
                "D.Y. Chandrachud",
                9,
                "Allowed",
                "WP",
                "[]",
                1,
                "indian-supreme-court-judgments",
                "data/pdf/year=2017/english/puttaswamy.pdf",
                "https://indian-supreme-court-judgments.s3.ap-south-1.amazonaws.com/data/pdf/year=2017/english/puttaswamy.pdf",
                "sha3",
                0,
                0,
                "dattam_sc_judgments",
                1,
            ),
        ]
        con.executemany(
            "INSERT INTO judgments_meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            judgments,
        )
        con.commit()
    finally:
        con.close()


def test_extract_sc_s3_pdf_citations_resumable_and_parquet(tmp_path: Path) -> None:
    db_path = tmp_path / "nyaya.sqlite"
    work_dir = tmp_path / "work"
    _seed_test_sqlite(db_path)

    pdf_map = {
        "https://indian-supreme-court-judgments.s3.ap-south-1.amazonaws.com/data/pdf/year=1973/english/kesavananda.pdf": make_minimal_pdf(
            ["1. Basic structure under Article 21 of the Constitution is inviolable."]
        ),
        "https://indian-supreme-court-judgments.s3.ap-south-1.amazonaws.com/data/pdf/year=1978/english/maneka.pdf": make_minimal_pdf(
            ["1. Relied upon AIR 1973 SC 1461 and Article 21 of the Constitution."]
        ),
        "https://indian-supreme-court-judgments.s3.ap-south-1.amazonaws.com/data/pdf/year=2017/english/puttaswamy.pdf": make_minimal_pdf(
            [
                "1. Following AIR 1973 SC 1461 and affirming Maneka Gandhi v. Union of India (1978), "
                "privacy flows from Article 21."
            ]
        ),
    }

    fetched_urls_run1: list[str] = []

    def loader_run1(url: str) -> bytes:
        fetched_urls_run1.append(url)
        return pdf_map[url]

    # Run 1 with limit=2 and checkpoint_every=1
    summary1 = extract_sc_s3_pdf_citations(
        db_path,
        work_dir,
        max_workers=2,
        limit=2,
        checkpoint_every=1,
        pdf_loader=loader_run1,
    )
    assert summary1["processed"] == 2
    assert len(fetched_urls_run1) == 2

    processed_file = work_dir / "citations" / "processed_ids.txt"
    jsonl_file = work_dir / "citations" / "extracted_edges.jsonl"
    parquet_file = work_dir / "citations" / "extracted_edges.parquet"
    assert processed_file.is_file()
    assert jsonl_file.is_file()
    assert parquet_file.is_file()

    done_run1 = {line.strip() for line in processed_file.read_text(encoding="utf-8").splitlines() if line.strip()}
    assert len(done_run1) == 2

    # Run 2 (resume): must NOT re-fetch the 2 already-processed URLs
    fetched_urls_run2: list[str] = []

    def loader_run2(url: str) -> bytes:
        fetched_urls_run2.append(url)
        return pdf_map[url]

    summary2 = extract_sc_s3_pdf_citations(
        db_path,
        work_dir,
        max_workers=2,
        limit=None,
        checkpoint_every=1,
        pdf_loader=loader_run2,
    )
    assert summary2["processed"] == 1
    assert summary2["skipped_checkpoint"] == 2
    assert len(fetched_urls_run2) == 1

    # Verify parquet contents
    dcon = duckdb.connect(":memory:")
    try:
        pq_rows = dcon.execute(
            f"SELECT from_id, to_id, relation, treatment FROM read_parquet('{parquet_file.as_posix()}')"
        ).fetchall()
    finally:
        dcon.close()

    pq_pairs = {(r[0], r[1], r[2]): r[3] for r in pq_rows}
    assert ("sc:1978:maneka", "sc:1973:kesavananda", "cites") in pq_pairs
    assert pq_pairs[("sc:1978:maneka", "sc:1973:kesavananda", "cites")] == "relied_on"
    assert ("sc:2017:puttaswamy", "sc:1973:kesavananda", "cites") in pq_pairs
    assert ("sc:2017:puttaswamy", "sc:1978:maneka", "cites") in pq_pairs
    assert ("sc:2017:puttaswamy", "constitution:art:21", "interprets") in pq_pairs

    # Verify SQLite citation_edges & cited_by_count updated
    con = sqlite3.connect(db_path)
    try:
        edge_cnt = int(con.execute("SELECT count(*) FROM citation_edges").fetchone()[0])
        assert edge_cnt == len(pq_rows)
        kesav_cited = int(
            con.execute(
                "SELECT cited_by_count FROM judgments_meta WHERE case_id = 'sc:1973:kesavananda'"
            ).fetchone()[0]
        )
        maneka_cited = int(
            con.execute(
                "SELECT cited_by_count FROM judgments_meta WHERE case_id = 'sc:1978:maneka'"
            ).fetchone()[0]
        )
        assert kesav_cited == 2
        assert maneka_cited == 1
    finally:
        con.close()


def test_extract_sc_s3_pdf_citations_fixture_and_legacy_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.sqlite"
    work_dir = tmp_path / "work_legacy"
    _seed_test_sqlite(db_path, legacy_no_treatment=True)

    summary = extract_sc_s3_pdf_citations(
        db_path,
        work_dir,
        fixture=True,
    )
    assert summary["processed"] == 3
    assert summary["failed"] == 0
    assert (work_dir / "citations" / "extracted_edges.parquet").is_file()

    con = sqlite3.connect(db_path)
    try:
        cols = {row[1] for row in con.execute("PRAGMA table_info(citation_edges)").fetchall()}
        assert "treatment" not in cols
        cnt = int(con.execute("SELECT count(*) FROM citation_edges").fetchone()[0])
        assert cnt >= 1
    finally:
        con.close()
