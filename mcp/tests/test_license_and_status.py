"""Tests for Task 1.1: DATA_LICENSE.md, model extensions, sqlite/storage status enrichment, and CI workflows."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date as Date
from pathlib import Path
from typing import Any

import lancedb
import pytest
import yaml

from nyaya import storage
from nyaya.config import get_settings
from nyaya.models import (
    CaseDocket,
    CauseListResponse,
    CitationEdgeRecord,
    CorpusCounts,
    CorpusStatusResponse,
    CourtInfo,
    JudgmentCard,
    JudgmentContent,
    JudgmentViewResponse,
    PrecedentEdge,
    SourceProvenance,
)
from nyaya.storage.duckdb_store import DuckDBStore
from nyaya.storage.lance_store import LanceStore
from nyaya.storage.manifest import CorpusManifest, DatasetManifest, PartitionEntry
from nyaya.storage.sqlite_store import SCHEMA_DDL, SqliteStore

REPO_ROOT = Path(__file__).resolve().parents[2]
MCP_ROOT = Path(__file__).resolve().parents[1]


def _sample_provenance() -> SourceProvenance:
    return SourceProvenance(
        source_id="test_src",
        source_name="Test Source",
        source_url="https://example.invalid",
        license_spdx="CC-BY-4.0",
        commercial_safe=True,
        terms_status="cleared",
        as_of=Date(2026, 11, 28),
    )


def test_data_license_doc_completeness() -> None:
    doc_path = REPO_ROOT / "DATA_LICENSE.md"
    assert doc_path.is_file(), "DATA_LICENSE.md must exist at repo root"
    text = doc_path.read_text(encoding="utf-8")

    # Source code vs hosted corpus licensing
    assert "Apache-2.0" in text
    for pkg_dir in ("mcp/", "web/", "chat/"):
        assert pkg_dir in text
    assert "nyaya-corpus" in text
    assert "CC-BY-NC-SA-4.0" in text
    assert "ddl_81m" in text
    assert "ILDC" in text
    assert "IL-TUR" in text
    assert "CC-BY-NC-4.0" in text

    # Commercial self-hosting flags and exclusions
    assert "NYAYA_COMMERCIAL_SAFE_ONLY=1" in text
    assert "--commercial-safe-only" in text
    assert "CAPTCHA" in text
    assert "DPDP Act 2023" in text

    # Every dataset in sources.lock.yaml must be listed with its SPDX license
    lock_data = yaml.safe_load(
        (MCP_ROOT / "nyaya" / "ingest" / "data" / "sources.lock.yaml").read_text(encoding="utf-8")
    )
    for src in lock_data["sources"]:
        assert src["id"] in text, f"Dataset {src['id']} missing from DATA_LICENSE.md"
        assert src["license_spdx"] in text, f"License {src['license_spdx']} missing from DATA_LICENSE.md"


def test_model_extensions_v21() -> None:
    counts = CorpusCounts()
    assert counts.cad_debates == 0
    assert counts.cause_lists == 0
    assert counts.populated_tribunals == 0

    status_default = CorpusStatusResponse()
    assert status_default.retrieval_mode == "lexical_metadata_graph"
    status_hybrid = CorpusStatusResponse(retrieval_mode="hybrid_rrf_graph")
    assert status_hybrid.retrieval_mode == "hybrid_rrf_graph"

    court_default = CourtInfo(
        court_code="SCI",
        court_name="Supreme Court of India",
        tier="sc",
        state_ut="All India",
    )
    assert court_default.data_status == "populated"
    assert court_default.record_count is None
    court_captcha = CourtInfo(
        court_code="ECOURTS_DC",
        court_name="District Courts",
        tier="district",
        state_ut="MH",
        data_status="directory_only_upstream_captcha",
        record_count=0,
    )
    assert court_captcha.data_status == "directory_only_upstream_captcha"
    assert court_captcha.record_count == 0
    court_planned = CourtInfo(
        court_code="NCLT_NEW",
        court_name="NCLT",
        tier="tribunal",
        state_ut="All India",
        data_status="planned",
    )
    assert court_planned.data_status == "planned"

    cl = CauseListResponse(total=0, returned=0, source="local")
    assert cl.covered_forums == []
    assert cl.latest_date is None

    prov = _sample_provenance()
    card = JudgmentCard(
        case_id="sc:1",
        title="A v B",
        court="SCI",
        court_tier="supreme_court",
        provenance=prov,
    )
    for method in ("indexed_text", "pypdfium2_s3_pdf", "tesseract_ocr", "rapidocr_ocr", "metadata_only"):
        jc = JudgmentContent(
            case_id="sc:1",
            mode="overview",
            extraction_quality="verified",
            extraction_method=method,
        )
        assert jc.extraction_method == method
        jvr = JudgmentViewResponse(
            card=card,
            view="overview",
            extraction_method=method,
            provenance=prov,
        )
        assert jvr.extraction_method == method

    docket = CaseDocket()
    assert docket.ecourts_url is None
    assert docket.fir_references == []
    docket_populated = CaseDocket(
        ecourts_url="https://services.ecourts.gov.in/",
        fir_references=[{"fir_number": "123/2024", "police_station": "PS Central"}],
    )
    assert docket_populated.ecourts_url == "https://services.ecourts.gov.in/"
    assert len(docket_populated.fir_references) == 1

    edge_rec = CitationEdgeRecord(
        from_id="a",
        from_kind="judgment",
        to_id="b",
        to_kind="judgment",
        relation="cites",
        treatment="relied_on",
    )
    assert edge_rec.treatment == "relied_on"
    prec_edge = PrecedentEdge(
        direction="cited_by",
        related_case=card,
        provenance=prov,
        treatment="distinguished",
    )
    assert prec_edge.treatment == "distinguished"


def _seed_minimal_sqlite(con: sqlite3.Connection, *, include_new_cols: bool) -> None:
    con.execute(
        "INSERT INTO sources VALUES ('s1','Src','https://example.invalid','CC-BY-4.0',1,'cleared','v1','2026-11-28',?,'10',NULL)",
        ("a" * 64,),
    )
    con.execute(
        "INSERT INTO judgments_meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "sc:1973:k",
            "sc",
            "SCI",
            "Supreme Court of India",
            None,
            None,
            "1973 INSC 1",
            "AIR 1973 SC 1461",
            None,
            None,
            "Kesavananda Bharati v. State of Kerala",
            "Kesavananda",
            "Kerala",
            "1973-04-24",
            1973,
            "Sikri CJ",
            None,
            13,
            "Allowed",
            "Writ",
            "[]",
            1,
            None,
            None,
            "https://example.invalid/k",
            "b" * 64,
            1,
            1,
            "s1",
            1,
        ),
    )
    con.execute(
        "INSERT INTO judgments_meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "sc:2017:p",
            "sc",
            "SCI",
            "Supreme Court of India",
            None,
            None,
            "2017 INSC 1",
            None,
            None,
            None,
            "Puttaswamy v. Union of India",
            "Puttaswamy",
            "UOI",
            "2017-08-24",
            2017,
            "Khehar CJ",
            None,
            9,
            "Allowed",
            "Writ",
            "[]",
            1,
            None,
            None,
            "https://example.invalid/p",
            "c" * 64,
            1,
            0,
            "s1",
            1,
        ),
    )
    if include_new_cols:
        con.execute(
            "INSERT INTO citation_edges (from_id, from_kind, to_id, to_kind, relation, para_ref, quoting_excerpt, from_year, from_bench_str, precedent_status, treatment) "
            "VALUES ('sc:2017:p','judgment','sc:1973:k','judgment','cites','para 10','relied upon basic structure',2017,9,'unverified_automated','relied_on')"
        )
        con.execute(
            "INSERT INTO courts (court_code, court_name, tier, bench_code, bench_name, state_ut, seat_city, hc_jurisdiction, data_status) "
            "VALUES ('DC_MH','District Court MH','district',NULL,NULL,'MH','Mumbai',NULL,'directory_only_upstream_captcha')"
        )
        con.execute(
            "INSERT INTO cause_lists (court, cause_list_date, bench, judge, item_number, case_number, cnr, parties, advocates_json, purpose, source_url) "
            "VALUES ('SCI','2026-11-28','Court 1',NULL,'1','WP 1/2026',NULL,'A v B','[]','Hearing','https://sci.gov.in')"
        )
    else:
        con.execute(
            "INSERT INTO citation_edges (from_id, from_kind, to_id, to_kind, relation, para_ref, quoting_excerpt, from_year, from_bench_str, precedent_status) "
            "VALUES ('sc:2017:p','judgment','sc:1973:k','judgment','cites','para 10','basic structure',2017,9,'unverified_automated')"
        )
        con.execute(
            "INSERT INTO courts (court_code, court_name, tier, bench_code, bench_name, state_ut, seat_city, hc_jurisdiction) "
            "VALUES ('SCI','Supreme Court of India','sc',NULL,NULL,'All India','New Delhi',NULL)"
        )


def test_sqlite_store_new_schema_and_legacy_compat(tmp_path: Path) -> None:
    # 1. Current SCHEMA_DDL includes treatment + data_status + cause_lists count + licensing metadata
    new_db = tmp_path / "new.sqlite"
    con = sqlite3.connect(new_db)
    con.executescript(SCHEMA_DDL)
    _seed_minimal_sqlite(con, include_new_cols=True)
    con.commit()
    con.close()

    store = SqliteStore(new_db)
    try:
        edges, total = store.get_cross_refs("sc:1973:k", direction="to")
        assert total == 1
        assert edges[0].treatment == "relied_on"

        trace = store.trace_precedent("sc:1973:k", direction="cited_by")
        assert len(trace.edges) == 1
        assert trace.edges[0].treatment == "relied_on"

        courts = store.list_courts()
        assert len(courts) == 1
        assert courts[0].data_status == "directory_only_upstream_captcha"

        st_nc = store.corpus_status(commercial_safe_only=False)
        assert st_nc.counts.cause_lists == 1
        assert st_nc.licensing["corpus_license"] == "CC-BY-NC-SA-4.0"
        assert st_nc.licensing["data_license_doc"] == "DATA_LICENSE.md"
        assert st_nc.licensing["dataset_licenses"] == {
            "core_statutes": "CC-BY-4.0",
            "sc_judgments": "CC-BY-4.0",
            "hc_judgments": "CC-BY-4.0",
            "ddl_district_courts": "CC-BY-NC-SA-4.0",
            "ildc_research": "CC-BY-NC-SA-4.0",
        }

        st_cs = store.corpus_status(commercial_safe_only=True)
        assert st_cs.licensing["corpus_license"] == "CC-BY-4.0"
    finally:
        store.close()

    # 2. Legacy SQLite missing treatment, data_status, and cause_lists table
    old_db = tmp_path / "legacy.sqlite"
    con_old = sqlite3.connect(old_db)
    con_old.executescript(
        """
        CREATE TABLE sources (
            source_id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL,
            license_spdx TEXT NOT NULL, commercial_safe INTEGER NOT NULL,
            terms_status TEXT NOT NULL, snapshot_tag TEXT NOT NULL, as_of TEXT NOT NULL,
            sha256 TEXT NOT NULL, record_count INTEGER NOT NULL DEFAULT 0, notes TEXT
        );
        CREATE TABLE acts (
            act_id TEXT PRIMARY KEY, short_name TEXT NOT NULL UNIQUE, full_name TEXT NOT NULL,
            year INTEGER, act_number TEXT, jurisdiction TEXT NOT NULL DEFAULT 'Central',
            category TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'in_force',
            commencement_date TEXT, repeal_date TEXT, replaced_by_act TEXT,
            storage_tier TEXT NOT NULL, source_id TEXT NOT NULL,
            commercial_safe INTEGER NOT NULL DEFAULT 1, as_of TEXT NOT NULL
        );
        CREATE TABLE provisions (
            doc_id TEXT PRIMARY KEY, act_id TEXT NOT NULL, act_short TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL, ref TEXT NOT NULL, ref_norm TEXT NOT NULL,
            ref_num INTEGER NOT NULL DEFAULT 0, chapter_num TEXT, chapter_title TEXT,
            part TEXT, title TEXT, text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'in_force',
            commencement_date TEXT, repeal_date TEXT, metadata_json TEXT NOT NULL DEFAULT '{}',
            source_id TEXT NOT NULL, source_url TEXT NOT NULL, text_sha256 TEXT NOT NULL,
            commercial_safe INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE provision_amendments (
            amendment_id TEXT PRIMARY KEY, target_act_id TEXT NOT NULL, target_ref_norm TEXT,
            amending_act TEXT NOT NULL, amendment_no INTEGER, enacted_date TEXT,
            effective_date TEXT, action TEXT NOT NULL, summary TEXT NOT NULL,
            articles_affected TEXT, source_id TEXT NOT NULL
        );
        CREATE TABLE concordance (
            id INTEGER PRIMARY KEY, old_doc_id TEXT NOT NULL, new_doc_id TEXT,
            mapping_type TEXT NOT NULL, substantive_delta TEXT NOT NULL,
            punishment_delta TEXT, procedural_delta TEXT, savings_note TEXT,
            verified_by TEXT NOT NULL, source_id TEXT NOT NULL, offence_classification_json TEXT
        );
        CREATE TABLE judicial_invalidations (
            id INTEGER PRIMARY KEY, target_doc_id TEXT NOT NULL, effect TEXT NOT NULL,
            case_id TEXT NOT NULL, case_name TEXT NOT NULL, citation TEXT NOT NULL,
            decision_date TEXT NOT NULL, bench_strength INTEGER NOT NULL,
            holding_summary TEXT NOT NULL, source_id TEXT NOT NULL
        );
        CREATE TABLE judgments_meta (
            case_id TEXT PRIMARY KEY, tier TEXT NOT NULL, court_code TEXT NOT NULL,
            court_name TEXT NOT NULL, bench TEXT, cnr TEXT, neutral_citation TEXT,
            air_citation TEXT, scc_citation TEXT, scr_citation TEXT, title TEXT NOT NULL,
            petitioner TEXT, respondent TEXT, decision_date TEXT, year INTEGER,
            judge_coram TEXT, author_judge TEXT, bench_strength INTEGER,
            disposal_nature TEXT, case_type TEXT, acts_cited_json TEXT NOT NULL DEFAULT '[]',
            is_reportable INTEGER NOT NULL DEFAULT 0, pdf_s3_bucket TEXT, pdf_s3_key TEXT,
            source_url TEXT NOT NULL, text_sha256 TEXT NOT NULL,
            has_lance_text INTEGER NOT NULL DEFAULT 0, cited_by_count INTEGER NOT NULL DEFAULT 0,
            source_id TEXT NOT NULL, commercial_safe INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE citation_edges (
            edge_id INTEGER PRIMARY KEY, from_id TEXT NOT NULL, from_kind TEXT NOT NULL,
            to_id TEXT NOT NULL, to_kind TEXT NOT NULL, relation TEXT NOT NULL,
            para_ref TEXT, quoting_excerpt TEXT, from_year INTEGER,
            from_bench_str INTEGER, precedent_status TEXT NOT NULL DEFAULT 'unverified_automated'
        );
        CREATE TABLE courts (
            court_code TEXT PRIMARY KEY, court_name TEXT NOT NULL, tier TEXT NOT NULL,
            bench_code TEXT, bench_name TEXT, state_ut TEXT NOT NULL,
            seat_city TEXT, hc_jurisdiction TEXT
        );
        """
    )
    _seed_minimal_sqlite(con_old, include_new_cols=False)
    con_old.commit()
    con_old.close()

    old_store = SqliteStore(old_db)
    try:
        edges_old, total_old = old_store.get_cross_refs("sc:1973:k", direction="to")
        assert total_old == 1
        assert edges_old[0].treatment is None

        trace_old = old_store.trace_precedent("sc:1973:k", direction="cited_by")
        assert len(trace_old.edges) == 1
        assert trace_old.edges[0].treatment is None

        courts_old = old_store.list_courts()
        assert len(courts_old) == 1
        assert courts_old[0].data_status == "populated"

        st_old = old_store.corpus_status()
        assert st_old.counts.cause_lists == 0
    finally:
        old_store.close()


def test_enrich_corpus_status_retrieval_mode_cad_debates_and_populated_tribunals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    lance_dir = data_dir / "lancedb"
    lance_dir.mkdir(parents=True)
    db = lancedb.connect(str(lance_dir))
    db.create_table(
        "cad_debates",
        data=[
            {"chunk_id": "cad:1", "text": "Article 21 debate"},
            {"chunk_id": "cad:2", "text": "Article 19 debate"},
            {"chunk_id": "cad:3", "text": "Article 14 debate"},
        ],
        mode="overwrite",
    )

    monkeypatch.setenv("NYAYA_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NYAYA_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("NYAYA_OFFLINE_ONLY", "1")
    monkeypatch.setenv("NYAYA_HYBRID_SEARCH", "1")
    monkeypatch.delenv("NYAYA_BUCKET_ENDPOINT", raising=False)
    monkeypatch.delenv("NYAYA_BUCKET_NAME", raising=False)
    get_settings.cache_clear()
    storage.close_all()

    manifest = CorpusManifest(
        datasets={
            "tribunal": DatasetManifest(
                license_spdx="CC-BY-4.0",
                commercial_safe=True,
                row_count=150,
                partitions=[
                    PartitionEntry(forum_code="NCLAT", s3_key="parquet/tribunal/nclat.parquet", rows=100),
                    PartitionEntry(forum_code="NCDRC", s3_key="parquet/tribunal/ncdrc.parquet", rows=50),
                    PartitionEntry(forum_code="NCLAT", s3_key="parquet/tribunal/nclat_2.parquet", rows=25),
                    PartitionEntry(forum_code="ITAT", s3_key="parquet/tribunal/itat_empty.parquet", rows=0),
                ],
            )
        }
    )

    try:
        storage.set_analytics(DuckDBStore(manifest=manifest, offline_only=True))
        # Also verify LanceStore directly works via _snapshot_cold_tiers
        _ = LanceStore(local_dir=lance_dir, offline_only=True)
        resp = storage.enrich_corpus_status(CorpusStatusResponse())
        assert resp.retrieval_mode == "hybrid_rrf_graph"
        assert resp.counts.cad_debates == 3
        assert resp.counts.populated_tribunals == 2

        monkeypatch.setenv("NYAYA_HYBRID_SEARCH", "0")
        get_settings.cache_clear()
        resp_lex = storage.enrich_corpus_status(CorpusStatusResponse())
        assert resp_lex.retrieval_mode == "lexical_metadata_graph"
    finally:
        storage.close_all()
        get_settings.cache_clear()


def test_security_and_release_workflows() -> None:
    sec_yml = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "security.yml").read_text(encoding="utf-8")
    )
    hygiene_steps = sec_yml["jobs"]["license-hygiene"]["steps"]
    hygiene_scripts = "\n".join(str(step.get("run", "")) for step in hygiene_steps)
    assert "DATA_LICENSE.md" in hygiene_scripts
    assert "sources.lock.yaml" in hygiene_scripts
    assert "CC-BY-NC" in hygiene_scripts
    assert "commercial_safe" in hygiene_scripts

    # Verify sources.lock.yaml actually complies right now
    lock_data = yaml.safe_load(
        (MCP_ROOT / "nyaya" / "ingest" / "data" / "sources.lock.yaml").read_text(encoding="utf-8")
    )
    for src in lock_data["sources"]:
        spdx = str(src.get("license_spdx", ""))
        if spdx.upper().startswith("CC-BY-NC"):
            assert src.get("commercial_safe") is False, f"{src['id']} must have commercial_safe: false"

    rel_yml = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "release-pypi.yml").read_text(encoding="utf-8")
    )
    # PyYAML parses `on:` as boolean True if unquoted
    triggers: dict[str, Any] = rel_yml.get("on") or rel_yml.get(True) or {}
    assert "workflow_dispatch" in triggers
    assert "push" in triggers and "v*" in triggers["push"]["tags"]

    jobs = rel_yml["jobs"]
    assert "publish-pypi" in jobs
    assert "publish-mcp-registry" in jobs
    assert "needs" not in jobs["publish-pypi"]
    assert "needs" not in jobs["publish-mcp-registry"]

    reg_scripts = "\n".join(str(step.get("run", "")) for step in jobs["publish-mcp-registry"]["steps"])
    assert "server.json" in reg_scripts
    assert "__init__.py" in reg_scripts

    # Also verify current server.json version matches mcp/nyaya/__init__.py
    init_text = (MCP_ROOT / "nyaya" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__\s*=\s*"([^"]+)"', init_text, re.MULTILINE)
    assert m is not None
    server_json = json.loads((REPO_ROOT / "server.json").read_text(encoding="utf-8"))
    assert server_json["version"] == m.group(1)
