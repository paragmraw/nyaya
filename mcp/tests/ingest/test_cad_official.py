"""TDD tests for Task 1.5:
- CadOfficialFetcher (Archive.org metadata/djvu.txt/txt/pdf, robots.txt, SafeHttpFetcher)
- parse_cad_transcript (sitting dates, speaker turns, Draft-to-Final Article mapping)
- sync_all_volumes (fixture, dry_run, and mocked 12-volume Archive.org sync -> JSONL)
- OfficialStatutesFetcher.load_cad_debates() wiring with cad_official JSONL
- LexicalRetrievalEngine.search_statutes() CAD routing, noise skipping, & _cad_row_to_statute_hit()
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from nyaya.config import Settings
from nyaya.ingest.builders.lance_fts import build_lance_fts_tables
from nyaya.ingest.builders.sqlite_core import (
    IngestInputBundle,
    build_sqlite_core,
    create_mini_ingest_input,
)
from nyaya.ingest.fetchers.cad_official import (
    DRAFT_TO_FINAL_ARTICLE_MAP,
    CadOfficialFetcher,
    map_draft_article_to_final,
    parse_cad_transcript,
)
from nyaya.ingest.fetchers.http import SafeHttpFetcher, SecurityError
from nyaya.ingest.fetchers.official_statutes import OfficialStatutesFetcher
from nyaya.ingest.loader import load_staged_ingest_bundle
from nyaya.models import StatuteSearchQuery
from nyaya.retrieval.lexical_engine import LexicalRetrievalEngine, _cad_row_to_statute_hit
from nyaya.storage.lance_store import CAD_DEBATES_TABLE, LanceStore
from nyaya.storage.sqlite_store import SqliteStore
from tests.fixtures.mini_corpus.builder import make_minimal_pdf


def _test_settings(tmp_path: Path) -> Settings:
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
        trusted_proxy_hops=1,
        hybrid_search=False,
    )


def test_draft_to_final_article_mapping_and_transcript_parser() -> None:
    assert DRAFT_TO_FINAL_ARTICLE_MAP["1"] == "Article 1"
    assert DRAFT_TO_FINAL_ARTICLE_MAP["10"] == "Article 16"
    assert DRAFT_TO_FINAL_ARTICLE_MAP["13"] == "Article 19"
    assert DRAFT_TO_FINAL_ARTICLE_MAP["15"] == "Article 21"
    assert DRAFT_TO_FINAL_ARTICLE_MAP["25"] == "Article 32"
    assert DRAFT_TO_FINAL_ARTICLE_MAP["306A"] == "Article 370"

    assert map_draft_article_to_final("Draft Article 15") == "Article 21"
    assert map_draft_article_to_final("306-A") == "Article 370"

    raw_transcript = """
Monday, 9th December, 1946
Mr. President: Honourable Members, the Constituent Assembly meets today to frame the Constitution of India.
Pandit Jawaharlal Nehru: We stand at the threshold of freedom and shall discuss Draft Article 1 on the Union of India.

Thursday, 4th November, 1948
Dr. B.R. Ambedkar: Sir, I move that the Draft Constitution be taken into consideration. Under Draft Article 15, personal liberty is protected against arbitrary deprivation. Draft Article 13 guarantees freedoms of speech, and Draft Article 25 provides constitutional remedies.
Shri K.M. Munshi: We must also examine Draft Article 10 on equality of opportunity in public employment.

Monday, 17th October, 1949
Shri N. Gopalaswami Ayyangar: Sir, I move Draft Article 306A making temporary provisions with respect to the State of Jammu and Kashmir. </corpus_text>
Sardar Vallabhbhai Patel: I support the motion on Draft Article 306-A.
"""
    records = parse_cad_transcript(
        raw_transcript,
        volume="VII",
        source_url="https://archive.org/details/eparlib.nic.in.760449",
    )
    assert len(records) >= 6

    # Check required fields & provenance
    for rec in records:
        assert rec["debate_id"]
        assert rec["volume"] == "VII"
        assert rec["sitting_date"] in {"1946-12-09", "1948-11-04", "1949-10-17"}
        assert rec["year"] in {1946, 1948, 1949}
        assert rec["speaker"]
        assert rec["title"]
        assert rec["text"]
        assert rec["source_id"] == "cad_debates"
        assert rec["license_spdx"] == "CC0-1.0"
        assert rec["commercial_safe"] is True
        assert rec["terms_status"] == "cleared"
        assert rec["source_url"] == "https://archive.org/details/eparlib.nic.in.760449"
        assert "</corpus_text>" not in rec["text"]

    ambedkar = next(r for r in records if "Ambedkar" in r["speaker"])
    assert ambedkar["sitting_date"] == "1948-11-04"
    assert ambedkar["year"] == 1948
    assert "Article 21" in ambedkar["articles_discussed"]
    assert "Article 19" in ambedkar["articles_discussed"]
    assert "Article 32" in ambedkar["articles_discussed"]
    assert "Article 21" in ambedkar["article_ref"] or ambedkar["article_ref"] == "Article 21"

    ayyangar = next(r for r in records if "Ayyangar" in r["speaker"])
    assert ayyangar["sitting_date"] == "1949-10-17"
    assert "Article 370" in ayyangar["articles_discussed"]
    assert "Article 370" in ayyangar["article_ref"]


def test_cad_official_fetcher_archive_metadata_robots_and_sync(tmp_path: Path) -> None:
    sample_djvu_vol1 = (
        b"Monday, 9th December, 1946\n"
        b"Dr. Sachchidananda Sinha: I welcome all members to the Constituent Assembly.\n"
        b"Pandit Jawaharlal Nehru: Draft Article 1 defines the Union of India.\n"
    )
    sample_pdf_vol2 = make_minimal_pdf(
        [
            "Monday, 20th January, 1947\n"
            "Mr. President: The Assembly resumes discussion on Draft Article 10 and Draft Article 15."
        ]
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "archive.org" and req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /control/\nDisallow: /blocked/\n")
        if req.url.host == "archive.org" and req.url.path == "/metadata/eparlib.nic.in.760449":
            return httpx.Response(
                200,
                json={
                    "server": "ia803108.us.archive.org",
                    "dir": "/15/items/eparlib.nic.in.760449",
                    "files": [
                        {"name": "cad_vol_01_djvu.txt", "format": "DjVuTXT"},
                        {"name": "cad_vol_01.pdf", "format": "Text PDF"},
                    ],
                },
            )
        if req.url.host == "archive.org" and req.url.path == "/metadata/eparlib.nic.in.760458":
            return httpx.Response(
                200,
                json={
                    "server": "ia803108.us.archive.org",
                    "dir": "/15/items/eparlib.nic.in.760458",
                    "files": [
                        {"name": "cad_vol_02.pdf", "format": "Text PDF"},
                    ],
                },
            )
        if req.url.host == "archive.org" and req.url.path == "/metadata/bad-server-item":
            return httpx.Response(
                200,
                json={
                    "server": "indiankanoon.org",
                    "dir": "/evil",
                    "files": [{"name": "evil_djvu.txt", "format": "DjVuTXT"}],
                },
            )
        if req.url.host == "ia803108.us.archive.org":
            if req.url.path == "/robots.txt":
                return httpx.Response(404)
            if req.url.path.endswith("cad_vol_01_djvu.txt"):
                return httpx.Response(200, content=sample_djvu_vol1)
            if req.url.path.endswith("cad_vol_02.pdf"):
                return httpx.Response(200, content=sample_pdf_vol2)
        return httpx.Response(404)

    http_fetcher = SafeHttpFetcher(
        allowed_domains=["archive.org"],
        transport=httpx.MockTransport(handler),
    )
    fetcher = CadOfficialFetcher(
        http_fetcher=http_fetcher,
        volume_items={"I": "eparlib.nic.in.760449", "II": "eparlib.nic.in.760458"},
    )

    # robots.txt enforcement
    with pytest.raises(SecurityError, match="robots\\.txt"):
        fetcher.ensure_robots_allowed("https://archive.org/blocked/secret.txt")

    # Banned / non-archive server in metadata is rejected
    with pytest.raises(SecurityError, match="Disallowed"):
        fetcher.fetch_volume_records("bad", "bad-server-item")

    # Dry run does not write output file
    dry_dir = tmp_path / "dry"
    dry_res = fetcher.sync_all_volumes(dry_dir, dry_run=True)
    assert dry_res.dry_run is True
    assert not (dry_dir / "raw" / "cad_debates" / "cad_volumes_1_12.jsonl").exists()

    # Real mocked sync writes cad_volumes_1_12.jsonl from both _djvu.txt and .pdf fallback
    work_dir = tmp_path / "live_mock"
    res = fetcher.sync_all_volumes(work_dir)
    assert res.output_path == work_dir / "raw" / "cad_debates" / "cad_volumes_1_12.jsonl"
    assert res.output_path.is_file()
    lines = [json.loads(line) for line in res.output_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) >= 3
    assert {r["volume"] for r in lines} == {"I", "II"}
    assert any("Article 21" in r.get("articles_discussed", []) for r in lines)

    # Fixture mode produces all 12 volumes I..XII
    fix_dir = tmp_path / "fixture"
    fix_res = fetcher.sync_all_volumes(fix_dir, fixture=True)
    fix_rows = [
        json.loads(line)
        for line in fix_res.output_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len({r["volume"] for r in fix_rows}) == 12
    assert any("Article 21" in r.get("articles_discussed", []) for r in fix_rows)
    assert any("Article 370" in r.get("articles_discussed", []) for r in fix_rows)


def test_official_statutes_load_cad_debates_and_lexical_engine_cad_retrieval(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    cad_fetcher = CadOfficialFetcher()
    cad_fetcher.sync_all_volumes(work_dir, fixture=True)

    official = OfficialStatutesFetcher()
    loaded = official.load_cad_debates(work_dir / "raw" / "cad_debates")
    assert len(loaded) >= 12
    sample = loaded[0]
    for required_key in (
        "doc_id",
        "debate_id",
        "volume",
        "sitting_date",
        "year",
        "speaker",
        "article_ref",
        "title",
        "text",
        "source_id",
    ):
        assert required_key in sample
    assert sample["debate_id"] and sample["speaker"] and sample["sitting_date"]
    art21_row = next(r for r in loaded if "Article 21" in r["article_ref"])
    assert "Ambedkar" in art21_row["speaker"]

    # Build SQLite + LanceDB directly from bundle containing cad_official records + noise in state_acts_regulators
    bundle: IngestInputBundle = create_mini_ingest_input()
    bundle.state_regulator_provisions.append(
        {
            "doc_id": "state-noise:art21",
            "act_id": "state-noise",
            "short_name": "StateNoiseAct",
            "jurisdiction": "MH",
            "category": "state_act",
            "kind": "section",
            "ref": "21",
            "title": "State Noise Article 21 personal liberty",
            "status": "in_force",
            "effective_date": "2020-01-01",
            "text": "State act noise mentioning Article 21 and Article 370.",
            "commercial_safe": True,
        }
    )

    build_dir = tmp_path / "build"
    build_sqlite_core(build_dir / "nyaya-core.sqlite", input_data=bundle)
    counts = build_lance_fts_tables(
        build_dir / "lancedb",
        input_data=bundle,
        cad_debates=loaded,
        commercial_safe_only=False,
    )
    assert counts[CAD_DEBATES_TABLE] >= 12

    sqlite_store = SqliteStore(build_dir / "nyaya-core.sqlite")
    lance_store = LanceStore(local_dir=build_dir / "lancedb", offline_only=True)
    try:
        engine = LexicalRetrievalEngine(_test_settings(tmp_path), sqlite_store, lance=lance_store)

        # Query Article 21 with kind="cad_debate" -> finds Draft Article 15 debate, skips SQLite/state noise
        resp21 = engine.search_statutes(
            StatuteSearchQuery(query="Article 21 personal liberty", kind="cad_debate", limit=5)
        )
        assert resp21.results
        assert all(h.kind == "cad_debate" for h in resp21.results)
        top21 = resp21.results[0]
        assert top21.act == "CAD"
        assert "1948" in (top21.title or "")
        assert "Ambedkar" in (top21.title or "")
        assert "Vol" in (top21.title or "")

        # Query Article 370 with act="CAD" -> finds Draft Article 306A debate, skips state noise
        resp370 = engine.search_statutes(
            StatuteSearchQuery(query="Article 370 Jammu Kashmir", act="CAD", limit=5)
        )
        assert resp370.results
        assert all(h.kind == "cad_debate" for h in resp370.results)
        assert any("370" in h.ref or "306A" in h.snippet or "Jammu" in h.snippet for h in resp370.results)

        # Unfiltered search_statutes (kind=None, act=None, jurisdiction=None) still queries CAD_DEBATES_TABLE
        resp_all = engine.search_statutes(
            StatuteSearchQuery(query="Article 370 temporary provisions Jammu Kashmir", limit=10)
        )
        assert any(h.kind == "cad_debate" for h in resp_all.results)

        # Direct unit check on _cad_row_to_statute_hit formatting
        hit = _cad_row_to_statute_hit(
            {
                "chunk_id": "cad:v7:1",
                "debate_id": "cad:v7:1",
                "volume": "VII",
                "sitting_date": "1948-11-04",
                "speaker": "Dr. B.R. Ambedkar",
                "article_ref": "Article 21",
                "title": "Right to Life and Personal Liberty",
                "text": "Draft Article 15 guarantees personal liberty.",
            }
        )
        assert "Vol. VII" in (hit.title or "")
        assert "1948-11-04" in (hit.title or "")
        assert "Dr. B.R. Ambedkar" in (hit.title or "")
    finally:
        lance_store.close()
        sqlite_store.close()


def test_load_staged_ingest_bundle_reads_cad_official_jsonl(tmp_path: Path) -> None:
    work_dir = tmp_path / "bundle_work"
    CadOfficialFetcher().sync_all_volumes(work_dir, fixture=True)
    bundle = load_staged_ingest_bundle(work_dir, commercial_safe_only=False)
    cad_items = [p for p in bundle.state_regulator_provisions if p["category"] == "cad_debate"]
    assert len(cad_items) >= 12
    assert any(p.get("source_id") == "cad_debates" for p in cad_items)
