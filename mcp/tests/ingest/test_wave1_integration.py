"""Integration tests for Wave 1 wiring across lockfile, loader, sqlite_core, lance_fts, and CLI."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from nyaya.ingest.builders.citation_graph import _write_edges_parquet
from nyaya.ingest.builders.lance_fts import build_lance_fts_tables
from nyaya.ingest.builders.sqlite_core import build_sqlite_core
from nyaya.ingest.cli import _cmd_sync
from nyaya.ingest.cli import main as ingest_cli_main
from nyaya.ingest.fetchers.cad_official import CadOfficialFetcher
from nyaya.ingest.fetchers.cause_lists import CauseListPortalFetcher
from nyaya.ingest.fetchers.http import SafeHttpFetcher
from nyaya.ingest.loader import load_staged_ingest_bundle
from nyaya.ingest.lockfile import DEFAULT_LOCKFILE_PATH, load_and_validate_lockfile
from nyaya.storage.lance_store import CAD_DEBATES_TABLE, LanceStore
from nyaya.storage.sqlite_store import SqliteStore


def test_lockfile_validates_wave1_domains_and_sources() -> None:
    lock = load_and_validate_lockfile(DEFAULT_LOCKFILE_PATH)
    allowed = set(lock.allowed_domains)
    expected_domains = {
        "www.dropbox.com",
        "dl.dropboxusercontent.com",
        "zenodo.org",
        "archive.org",
        "ia600000.us.archive.org",
        "ia800000.us.archive.org",
        "delhihighcourt.nic.in",
        "bombayhighcourt.gov.in",
        "judiciary.karnataka.gov.in",
        "nclt.gov.in",
        "www.greentribunal.gov.in",
        "greentribunal.gov.in",
        "itat.gov.in",
        "cdn-lfs.hf.co",
        "cdn-lfs-us-1.hf.co",
        "cas-bridge.xethub.hf.co",
    }
    assert expected_domains.issubset(allowed)

    by_id = {s.id: s for s in lock.sources}
    assert "lecnet_citations" in by_id
    lec = by_id["lecnet_citations"]
    assert lec.uri == "https://zenodo.org/records/16490538"
    assert lec.license_spdx == "CC-BY-4.0"
    assert lec.commercial_safe is True
    assert lec.terms_status == "attribution_required"

    assert "india_public_courts" in by_id
    ipc = by_id["india_public_courts"]
    assert (
        ipc.uri
        == "https://huggingface.co/datasets/therajasekhar/india-public-courts/resolve/main/data/courts.parquet"
    )
    assert ipc.license_spdx == "CC-BY-4.0"
    assert ipc.commercial_safe is True
    assert ipc.terms_status == "attribution_required"

    assert "ddl_81m" in by_id
    assert by_id["ddl_81m"].commercial_safe is False
    assert "cad_debates" in by_id
    assert by_id["cad_debates"].commercial_safe is True


def test_loader_wires_cad_debates_cause_lists_citations_and_include_ddl(
    tmp_path: Path,
) -> None:
    work_dir = tmp_path / "work"
    raw_dir = work_dir / "raw"

    # 1. Stage CAD debates via CadOfficialFetcher
    CadOfficialFetcher().sync_all_volumes(work_dir, fixture=True)

    # 2. Stage Cause Lists via CauseListPortalFetcher
    CauseListPortalFetcher().sync_all(work_dir, fixture=True)

    # 3. Stage extracted_edges.parquet + lecnet_citations
    _write_edges_parquet(
        [
            {
                "from_id": "sc:2015:shreya-singhal",
                "from_kind": "judgment",
                "to_id": "sc:1978:maneka-gandhi",
                "to_kind": "judgment",
                "relation": "cites",
                "para_ref": "para 22",
                "quoting_excerpt": "Followed Maneka Gandhi on fair procedure.",
                "treatment": "relied_on",
                "from_year": 2015,
                "from_bench_str": 2,
                "precedent_status": "unverified_automated",
            }
        ],
        work_dir / "citations" / "extracted_edges.parquet",
    )
    lecnet_dir = raw_dir / "lecnet_citations"
    lecnet_dir.mkdir(parents=True, exist_ok=True)
    (lecnet_dir / "lecnet_edges.json").write_text(
        json.dumps(
            [
                {
                    "from_id": "2018 INSC 898",
                    "to_id": "AIR 1978 SC 597",
                    "para_ref": "para 19",
                    "quoting_excerpt": "Privacy and autonomy under Article 21.",
                }
            ]
        ),
        encoding="utf-8",
    )

    # 4. Stage DDL 81M fixture parquet
    ddl_dir = raw_dir / "ddl_81m"
    ddl_dir.mkdir(parents=True, exist_ok=True)
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "case_id": "ddl:mh:2015:99",
                    "cnr": "MHAU020000992015",
                    "state_code": "MH",
                    "court_code": "MH_DIST_01",
                    "title": "State v. Test DDL",
                    "year": 2015,
                    "predicted_religion": "SHOULD_STRIP",
                }
            ]
        ),
        ddl_dir / "ddl_part.parquet",
    )

    # Load with include_ddl=False -> DDL rows skipped from Python RAM
    bundle_no_ddl = load_staged_ingest_bundle(
        work_dir,
        commercial_safe_only=False,
        include_ddl=False,
    )
    assert bundle_no_ddl.ddl_district_rows == []
    assert len(bundle_no_ddl.cad_debates) >= 12
    assert any(p.get("category") == "cad_debate" for p in bundle_no_ddl.state_regulator_provisions)
    assert len(bundle_no_ddl.cause_lists) >= 2

    edge_pairs = {(e["from_id"], e["to_id"], e["relation"]): e for e in bundle_no_ddl.citation_edges}
    assert ("sc:2015:shreya-singhal", "sc:1978:maneka-gandhi", "cites") in edge_pairs
    assert edge_pairs[("sc:2015:shreya-singhal", "sc:1978:maneka-gandhi", "cites")]["treatment"] == "relied_on"
    assert ("sc:2018:joseph-shine", "sc:1978:maneka-gandhi", "cites") in edge_pairs

    # Load with default include_ddl=True -> DDL rows loaded and sanitized
    bundle_with_ddl = load_staged_ingest_bundle(work_dir, commercial_safe_only=False)
    assert len(bundle_with_ddl.ddl_district_rows) == 1
    assert "predicted_religion" not in bundle_with_ddl.ddl_district_rows[0]

    # Build SQLite + LanceDB and verify cause_lists, citation_edges, and cad_debates
    build_dir = tmp_path / "build"
    sqlite_path = build_dir / "nyaya-core.sqlite"
    build_sqlite_core(sqlite_path, input_data=bundle_no_ddl)
    counts = build_lance_fts_tables(build_dir / "lancedb", input_data=bundle_no_ddl)
    assert counts[CAD_DEBATES_TABLE] >= 12

    store = SqliteStore(sqlite_path)
    try:
        cl_hits = store.search_cause_lists(court="SC")
        assert cl_hits
        status = store.corpus_status()
        assert status.counts.cause_lists == len(bundle_no_ddl.cause_lists)

        trace = store.trace_precedent("sc:1978:maneka-gandhi", direction="cited_by", limit=20)
        citing_ids = {edge.from_id for edge in trace.edges}
        assert "sc:2015:shreya-singhal" in citing_ids
        assert "sc:2018:joseph-shine" in citing_ids
    finally:
        store.close()

    lstore = LanceStore(local_dir=build_dir / "lancedb", offline_only=True)
    try:
        cad_hits = lstore.search_cad_debates("Draft Article 15 personal liberty")
        assert cad_hits
    finally:
        lstore.close()


def test_cli_sync_build_citations_cause_lists_and_streaming_compact_parquet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sync_work = tmp_path / "sync_all_work"

    # 1. Full fixture sync covers cad_debates, india_public_courts, lecnet_citations, ddl_81m
    assert (
        ingest_cli_main(
            [
                "sync",
                "--fixture-mode",
                "--work-dir",
                str(sync_work),
            ]
        )
        == 0
    )
    assert (sync_work / "raw" / "cad_debates" / "cad_volumes_1_12.jsonl").is_file()
    assert (sync_work / "raw" / "india_public_courts" / "courts.parquet").is_file()
    assert (sync_work / "raw" / "lecnet_citations" / "lecnet_fixture.json").is_file()
    assert (sync_work / "raw" / "ddl_81m" / "ddl_81m_fixture.parquet").is_file()

    # Stage valid fixture datasets for end-to-end build-sqlite -> build-citations -> compact-parquet
    work_dir = tmp_path / "cli_work"
    assert (
        ingest_cli_main(
            [
                "sync",
                "--fixture-mode",
                "--sources",
                "cad_debates,india_public_courts,lecnet_citations,ddl_81m",
                "--work-dir",
                str(work_dir),
            ]
        )
        == 0
    )

    # 2. sync-cause-lists --fixture + --out + --publish-bucket --dry-run
    cl_copy = tmp_path / "copied_cause_lists.jsonl"
    assert (
        ingest_cli_main(
            [
                "sync-cause-lists",
                "--work-dir",
                str(work_dir),
                "--out",
                str(cl_copy),
                "--fixture",
            ]
        )
        == 0
    )
    assert cl_copy.is_file()
    assert cl_copy.read_text(encoding="utf-8").strip()

    assert (
        ingest_cli_main(
            [
                "sync-cause-lists",
                "--work-dir",
                str(work_dir),
                "--publish-bucket",
                "--fixture",
                "--dry-run",
            ]
        )
        == 0
    )

    # 3. build-sqlite + build-citations (--fixture & lecnet)
    build_dir = tmp_path / "cli_build"
    sqlite_path = build_dir / "nyaya-core.sqlite"
    assert (
        ingest_cli_main(
            [
                "build-sqlite",
                "--work-dir",
                str(work_dir),
                "--out",
                str(sqlite_path),
            ]
        )
        == 0
    )
    assert sqlite_path.is_file()

    citations_out = tmp_path / "out_edges.parquet"
    assert (
        ingest_cli_main(
            [
                "build-citations",
                "--sqlite",
                str(sqlite_path),
                "--work-dir",
                str(work_dir),
                "--out",
                str(citations_out),
                "--max-workers",
                "2",
                "--limit",
                "5",
                "--fixture",
            ]
        )
        == 0
    )
    assert (work_dir / "citations" / "extracted_edges.parquet").is_file()
    assert citations_out.is_file()

    # Verify edges merged into SQLite
    con = sqlite3.connect(sqlite_path)
    try:
        cnt = int(con.execute("SELECT count(*) FROM citation_edges").fetchone()[0])
        assert cnt >= 9
    finally:
        con.close()

    # 4. compact-parquet (non-fixture) uses ddl_staged_dir & hc_staged_dir streaming
    hc_staged = work_dir / "raw" / "indian-high-court-judgments" / "metadata" / "parquet" / "year=2024" / "court=7_26"
    hc_staged.mkdir(parents=True, exist_ok=True)
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "case_id": "hc:2024:7_26:stream1",
                    "court_code": "7_26",
                    "court_name": "High Court of Delhi",
                    "title": "Streaming Test v. State",
                    "year": 2024,
                }
            ]
        ),
        hc_staged / "hc_part.parquet",
    )

    called_kwargs: dict[str, Any] = {}
    orig_loader = load_staged_ingest_bundle

    def _spy_loader(wdir: Path | str, **kwargs: Any) -> Any:
        called_kwargs.update(kwargs)
        return orig_loader(wdir, **kwargs)

    monkeypatch.setattr("nyaya.ingest.cli.load_staged_ingest_bundle", _spy_loader)

    assert (
        ingest_cli_main(
            [
                "compact-parquet",
                "--work-dir",
                str(work_dir),
                "--out",
                str(build_dir / "parquet"),
            ]
        )
        == 0
    )
    assert called_kwargs.get("include_ddl") is False
    assert called_kwargs.get("include_hc") is False

    manifest = json.loads((build_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["datasets"]["district_court"]["row_count"] >= 1
    assert manifest["datasets"]["high_court"]["row_count"] >= 1

    ddl_part_key = manifest["datasets"]["district_court"]["partitions"][0]["s3_key"]
    dcon = duckdb.connect(":memory:")
    try:
        cols = [
            r[0]
            for r in dcon.execute(
                f"DESCRIBE SELECT * FROM read_parquet('{(build_dir / ddl_part_key).as_posix()}')"
            ).fetchall()
        ]
        assert "predicted_religion" not in cols
        assert "predicted_caste" not in cols
    finally:
        dcon.close()


def test_cmd_sync_live_lecnet_zenodo_mock(tmp_path: Path) -> None:
    lock = load_and_validate_lockfile(DEFAULT_LOCKFILE_PATH)
    edge_csv = b"source,target\n2017 INSC 801,AIR 1973 SC 1461\n"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "zenodo.org" and req.url.path == "/api/records/16490538":
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "key": "edges.csv",
                            "links": {
                                "self": "https://zenodo.org/api/records/16490538/files/edges.csv/content"
                            },
                        }
                    ]
                },
            )
        if req.url.host == "zenodo.org" and req.url.path.endswith("/edges.csv/content"):
            return httpx.Response(200, content=edge_csv)
        return httpx.Response(404)

    http_fetcher = SafeHttpFetcher(
        allowed_domains=lock.allowed_domains,
        max_retries=1,
        retry_backoff_s=0.0,
        transport=httpx.MockTransport(handler),
    )
    work_dir = tmp_path / "lec_live"
    rc = _cmd_sync(
        lockfile=DEFAULT_LOCKFILE_PATH,
        work_dir=work_dir,
        sources="lecnet_citations",
        http_fetcher=http_fetcher,
    )
    assert rc == 0
    assert (work_dir / "raw" / "lecnet_citations" / "edges.csv").read_bytes() == edge_csv
