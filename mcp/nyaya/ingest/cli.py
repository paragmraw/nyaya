"""`nyaya-ingest` CLI entrypoint supporting `fetch`/`sync`, `extract`, `build-sqlite`,
`build-lance`/`build-lance-fts`, `build-parquet`/`compact-parquet`, `gate`/`verify-gate`,
`publish`, and `all` with `--fixture` and `--dry-run`.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import duckdb
import httpx
import pyarrow as pa

from .. import __version__
from ..retrieval.hybrid import (
    DEFAULT_FASTEMBED_MODEL,
    EmbeddingProvider,
    FastEmbedEmbeddingProvider,
    HashedNgramEmbeddingProvider,
)
from ..storage.manifest import CorpusManifest
from .builders.citation_graph import (
    _load_sqlite_corpus_inputs,
    _merge_edges_into_sqlite,
    _write_edges_parquet,
    extract_sc_s3_pdf_citations,
    load_lecnet_edges,
)
from .builders.lance_fts import build_lance_fts_tables
from .builders.parquet_compact import build_compacted_parquets
from .builders.sqlite_core import build_sqlite_core, create_mini_ingest_input
from .extract.pdf import extract_pdf_file
from .fetchers.cad_official import CadOfficialFetcher
from .fetchers.cause_lists import CauseListPortalFetcher, publish_cause_lists_to_bucket
from .fetchers.http import ChecksumMismatchError, CircuitOpenError, SafeHttpFetcher, SecurityError
from .fetchers.official_statutes import OFFICIAL_SOURCE_IDS, OfficialStatutesFetcher
from .fetchers.research_packs import RESEARCH_SOURCE_IDS, ResearchPacksFetcher
from .fetchers.s3_dattam import DattamS3Fetcher
from .fetchers.tribunal_backfill import TribunalBackfillFetcher
from .fetchers.vaquill import VaquillFetcher
from .gate import run_quality_gate
from .loader import load_staged_ingest_bundle
from .lockfile import _BANNED_URI_SUBSTRINGS, DEFAULT_LOCKFILE_PATH, load_and_validate_lockfile
from .publish import (
    Boto3BucketUploadClient,
    GitHubReleaseUploadClient,
    InMemoryUploadClient,
    PublishTarget,
    UploadClient,
    publish_release,
)
from .state import IngestState

log = logging.getLogger("nyaya.ingest.cli")


class _SyncSourceFetcher(Protocol):
    def sync_source(
        self,
        source_id: str,
        *,
        work_dir: Path | str,
        dry_run: bool = False,
        fixture: bool = False,
        verify_sha256: bool = True,
    ) -> object: ...

_SAMPLE_FIXTURE_S3_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <Name>indian-supreme-court-judgments</Name>
  <IsTruncated>false</IsTruncated>
  <Contents>
    <Key>metadata/parquet/year=2024/metadata.parquet</Key>
    <LastModified>2026-11-22T00:00:00.000Z</LastModified>
    <ETag>"fixture-sc-2024"</ETag>
    <Size>1024</Size>
  </Contents>
</ListBucketResult>
"""


def _default_release_tag() -> str:
    return f"corpus-v{datetime.now(UTC).strftime('%Y.%m.%d')}"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nyaya-ingest",
        description=(
            f"Nyaya v{__version__} OpenJustice Ingestion Pipeline, "
            "Curated Legal Data & Quality Gate CLI."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. fetch / sync
    for cmd_name in ("fetch", "sync"):
        p_sync = sub.add_parser(cmd_name, help="Sync upstream S3/Vaquill/PRS/Research packs.")
        p_sync.add_argument("--lockfile", type=Path, default=DEFAULT_LOCKFILE_PATH)
        p_sync.add_argument("--tier", choices=["daily", "static", "all"], default="all")
        p_sync.add_argument("--sources", default="all")
        p_sync.add_argument("--work-dir", type=Path, default=Path("build/work"))
        p_sync.add_argument("--hc-year-from", type=int, default=None)
        p_sync.add_argument("--hc-year-to", type=int, default=None)
        p_sync.add_argument(
            "--vaquill-categories",
            default=None,
            help="Comma-separated Vaquill categories: central,state,regulator,tribunal",
        )
        p_sync.add_argument("--commercial-safe-only", action="store_true")
        p_sync.add_argument("--fixture", "--fixture-mode", dest="fixture", action="store_true")
        p_sync.add_argument("--dry-run", action="store_true")
        p_sync.add_argument("--summary-out", type=Path, default=None)

    # 2. extract
    p_ext = sub.add_parser("extract", help="Extract text and chunks from PDF files via pypdfium2.")
    p_ext.add_argument("--pdf", type=Path, default=None)
    p_ext.add_argument("--work-dir", type=Path, default=Path("build/work"))
    p_ext.add_argument("--out", type=Path, default=None)
    p_ext.add_argument("--fixture", action="store_true")
    p_ext.add_argument("--dry-run", action="store_true")

    # 3. build-sqlite
    p_sql = sub.add_parser("build-sqlite", help="Build staged nyaya-core.sqlite + FTS5 + SHA-256.")
    p_sql.add_argument("--work-dir", type=Path, default=Path("build/work"))
    p_sql.add_argument("--out", type=Path, default=Path("build/nyaya-core.sqlite"))
    p_sql.add_argument("--lockfile", type=Path, default=DEFAULT_LOCKFILE_PATH)
    p_sql.add_argument("--commercial-safe-only", action="store_true")
    p_sql.add_argument("--fixture", action="store_true")

    # 4. build-lance / build-lance-fts
    for cmd_name in ("build-lance", "build-lance-fts"):
        p_lance = sub.add_parser(cmd_name, help="Build 6 LanceDB native Rust BM25 FTS tables (+ optional vectors).")
        p_lance.add_argument("--work-dir", type=Path, default=Path("build/work"))
        p_lance.add_argument("--out", type=Path, default=Path("build/lancedb"))
        p_lance.add_argument("--hot-hc-limit", type=int, default=200_000)
        p_lance.add_argument("--with-embeddings", action="store_true")
        p_lance.add_argument("--embedding-model", default=None)
        p_lance.add_argument("--duckdb-memory-limit", default=None)
        p_lance.add_argument("--duckdb-threads", type=int, default=2)
        p_lance.add_argument("--lance-tables", default=None, help="Optional comma-separated LanceDB table subset.")
        p_lance.add_argument("--commercial-safe-only", action="store_true")
        p_lance.add_argument("--fixture", action="store_true")

    # 4b. build-embeddings
    p_emb = sub.add_parser(
        "build-embeddings",
        help="Build or backfill float16/float32 dense embeddings on LanceDB tables.",
    )
    p_emb.add_argument("--work-dir", type=Path, default=Path("build/work"))
    p_emb.add_argument("--out", "--lancedb", dest="out", type=Path, default=Path("build/lancedb"))
    p_emb.add_argument("--hot-hc-limit", type=int, default=200_000)
    p_emb.add_argument("--embedding-model", default=None)
    p_emb.add_argument("--vector-dtype", choices=["float16", "float32"], default="float16")
    p_emb.add_argument("--batch-size", type=int, default=256)
    p_emb.add_argument("--tables", default=None, help="Optional comma-separated LanceDB table names.")
    p_emb.add_argument("--commercial-safe-only", action="store_true")
    p_emb.add_argument("--fixture", action="store_true")

    # 5. build-parquet / compact-parquet
    for cmd_name in ("build-parquet", "compact-parquet"):
        p_pq = sub.add_parser(cmd_name, help="Compact ZSTD Parquet partitions and emit manifest.json.")
        p_pq.add_argument("--work-dir", type=Path, default=Path("build/work"))
        p_pq.add_argument("--out", type=Path, default=Path("build"))
        p_pq.add_argument("--zstd-level", type=int, default=6)
        p_pq.add_argument("--duckdb-memory-limit", default=None)
        p_pq.add_argument("--datasets", default=None, help="Optional comma-separated dataset subset.")
        p_pq.add_argument("--hc-year-from", type=int, default=None)
        p_pq.add_argument("--hc-year-to", type=int, default=None)
        p_pq.add_argument("--baseline-manifest", type=Path, default=None)
        p_pq.add_argument("--commercial-safe-only", action="store_true")
        p_pq.add_argument("--fixture", action="store_true")

    # 6. gate / verify-gate
    for cmd_name in ("gate", "verify-gate"):
        p_gate = sub.add_parser(cmd_name, help="Run the 8 Legal Integrity Gate suites.")
        p_gate.add_argument("--build-dir", "--data-dir", dest="build_dir", type=Path, default=Path("build"))
        p_gate.add_argument("--strict", action="store_true")
        p_gate.add_argument("--report", type=Path, default=None)
        p_gate.add_argument("--delta-mode", action="store_true")
        p_gate.add_argument("--baseline-manifest", type=Path, default=None)
        p_gate.add_argument("--lance-tables", default=None)
        p_gate.add_argument("--min-retention-ratio", type=float, default=0.90)
        p_gate.add_argument("--allow-regression", action="store_true")

    # 7. publish
    p_pub = sub.add_parser("publish", help="Atomically publish gated artifacts to Railway Bucket & GitHub Releases.")
    p_pub.add_argument("--build-dir", type=Path, default=Path("build"))
    p_pub.add_argument(
        "--target",
        choices=["railway-bucket", "gh-release", "all"],
        default="all",
    )
    p_pub.add_argument("--tag", default=_default_release_tag())
    p_pub.add_argument("--dry-run", action="store_true")
    p_pub.add_argument("--merge-baseline", action="store_true")
    p_pub.add_argument("--baseline-manifest", type=Path, default=None)
    p_pub.add_argument("--delta-mode", action="store_true")
    p_pub.add_argument("--keep-releases", type=int, default=3)

    # 7b. fetch-baseline
    p_base = sub.add_parser(
        "fetch-baseline",
        help="Fetch current/manifest.json from Railway Bucket for Approach A baseline-merged delta builds.",
    )
    p_base.add_argument("--out", type=Path, required=True)

    # 8. all
    p_all = sub.add_parser("all", help="Run fetch -> build-sqlite -> build-lance -> build-parquet -> gate -> publish.")
    p_all.add_argument("--lockfile", type=Path, default=DEFAULT_LOCKFILE_PATH)
    p_all.add_argument("--work-dir", type=Path, default=Path("build/work"))
    p_all.add_argument("--build-dir", type=Path, default=Path("build"))
    p_all.add_argument("--tag", default=_default_release_tag())
    p_all.add_argument(
        "--target",
        choices=["railway-bucket", "gh-release", "all"],
        default="all",
    )
    p_all.add_argument("--hc-year-from", type=int, default=None)
    p_all.add_argument("--hc-year-to", type=int, default=None)
    p_all.add_argument("--vaquill-categories", default=None)
    p_all.add_argument("--commercial-safe-only", action="store_true")
    p_all.add_argument("--fixture", "--fixture-mode", dest="fixture", action="store_true")
    p_all.add_argument("--dry-run", action="store_true")

    # 9. build-citations
    p_cit = sub.add_parser(
        "build-citations",
        help="Extract SC S3 PDF citations and/or merge Zenodo LeCNet citation edges.",
    )
    p_cit.add_argument("--sqlite", type=Path, default=Path("build/nyaya-core.sqlite"))
    p_cit.add_argument("--work-dir", type=Path, default=Path("build/work"))
    p_cit.add_argument("--out", type=Path, default=None)
    p_cit.add_argument("--max-workers", type=int, default=8)
    p_cit.add_argument("--limit", type=int, default=None)
    p_cit.add_argument("--skip-lecnet", action="store_true")
    p_cit.add_argument("--skip-s3", action="store_true")
    p_cit.add_argument("--fixture", action="store_true")

    # 10. sync-cause-lists
    p_cl = sub.add_parser(
        "sync-cause-lists",
        help="Sync CAPTCHA-free daily cause lists from official portals and optionally publish to bucket.",
    )
    p_cl.add_argument("--work-dir", type=Path, default=Path("build/work"))
    p_cl.add_argument("--out", type=Path, default=None)
    p_cl.add_argument("--publish-bucket", action="store_true")
    p_cl.add_argument("--fixture", action="store_true")
    p_cl.add_argument("--dry-run", action="store_true")

    return parser


_SAMPLE_FIXTURE_HC_S3_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <Name>indian-high-court-judgments</Name>
  <IsTruncated>false</IsTruncated>
  <Contents>
    <Key>metadata/parquet/year=2024/court=7_26/bench=principal/metadata.parquet</Key>
    <LastModified>2026-11-22T00:00:00.000Z</LastModified>
    <ETag>"fixture-hc-2024"</ETag>
    <Size>1024</Size>
  </Contents>
</ListBucketResult>
"""


def _run_auxiliary_sync(
    source_id: str,
    sync_fn: Callable[[], object],
    *,
    bulk_sync: bool,
    summary_records: dict[str, dict[str, Any]] | None = None,
) -> None:
    started = time.monotonic()
    try:
        res = sync_fn()
        elapsed = round(time.monotonic() - started, 3)
        item_errors = list(getattr(res, "errors", []) or [])
        if item_errors:
            log.warning(
                "Auxiliary source %s completed with %d item error(s): %s",
                source_id,
                len(item_errors),
                item_errors[:3],
            )
        if summary_records is not None:
            summary_records[source_id] = {
                "status": "degraded" if item_errors else "succeeded",
                "duration_s": elapsed,
                "errors": item_errors[:10],
            }
    except ChecksumMismatchError as exc:
        if not bulk_sync:
            raise
        log.warning(
            "Skipping auxiliary source %s during bulk sync (checksum mismatch): %s",
            source_id,
            exc,
        )
        if summary_records is not None:
            summary_records[source_id] = {
                "status": "skipped",
                "duration_s": round(time.monotonic() - started, 3),
                "error": str(exc),
            }
    except SecurityError as exc:
        exc_lower = str(exc).lower()
        if not bulk_sync or any(banned in exc_lower for banned in _BANNED_URI_SUBSTRINGS):
            raise
        log.warning(
            "Skipping auxiliary source %s during bulk sync (redirect/domain blocked): %s",
            source_id,
            exc,
        )
        if summary_records is not None:
            summary_records[source_id] = {
                "status": "skipped",
                "duration_s": round(time.monotonic() - started, 3),
                "error": str(exc),
            }
    except (
        httpx.HTTPError,
        CircuitOpenError,
        RuntimeError,
        ValueError,
        OSError,
        zipfile.BadZipFile,
        duckdb.Error,
        pa.ArrowInvalid,
        ET.ParseError,
    ) as exc:
        if not bulk_sync:
            raise
        log.warning(
            "Skipping auxiliary source %s during bulk sync due to upstream error: %s",
            source_id,
            exc,
        )
        if summary_records is not None:
            summary_records[source_id] = {
                "status": "skipped",
                "duration_s": round(time.monotonic() - started, 3),
                "error": str(exc),
            }


def _sync_auxiliary_source(
    fetcher: _SyncSourceFetcher,
    source_id: str,
    *,
    work_dir: Path,
    dry_run: bool,
    fixture: bool,
    bulk_sync: bool,
    summary_records: dict[str, dict[str, Any]] | None = None,
) -> None:
    _run_auxiliary_sync(
        source_id,
        lambda: fetcher.sync_source(
            source_id,
            work_dir=work_dir,
            dry_run=dry_run,
            fixture=fixture,
        ),
        bulk_sync=bulk_sync,
        summary_records=summary_records,
    )


def _sync_lecnet_citations(
    *,
    http_fetcher: SafeHttpFetcher,
    uri: str,
    work_dir: Path,
    dry_run: bool,
    fixture: bool,
) -> None:
    raw_dir = work_dir / "raw" / "lecnet_citations"
    if dry_run:
        return
    if fixture:
        raw_dir.mkdir(parents=True, exist_ok=True)
        fixture_edges = [
            {
                "from_id": "2017 INSC 801",
                "to_id": "AIR 1973 SC 1461",
                "para_ref": "para 142",
                "quoting_excerpt": "Basic structure doctrine affirmed in Kesavananda Bharati.",
            },
            {
                "from_id": "2015 INSC 254",
                "to_id": "AIR 1973 SC 1461",
                "para_ref": "para 15",
                "quoting_excerpt": "Constitutional speech guarantees anchored in basic structure.",
            },
        ]
        (raw_dir / "lecnet_fixture.json").write_text(
            json.dumps(fixture_edges, indent=2),
            encoding="utf-8",
        )
        return

    m = re.search(r"zenodo\.org/records/(\d+)", uri)
    if m is not None:
        api_url = f"https://zenodo.org/api/records/{m.group(1)}"
        meta = json.loads(http_fetcher.fetch_bytes(api_url).decode("utf-8"))
        files = meta.get("files") if isinstance(meta, dict) else None
        if isinstance(files, list) and files:
            raw_dir.mkdir(parents=True, exist_ok=True)
            for f_obj in files:
                if not isinstance(f_obj, dict):
                    continue
                fname = Path(str(f_obj.get("key") or f_obj.get("filename") or "")).name
                raw_links = f_obj.get("links")
                links: dict[str, Any] = raw_links if isinstance(raw_links, dict) else {}
                dl_url = str(
                    links.get("content") or links.get("download") or links.get("self") or ""
                ).strip()
                if not fname or not dl_url:
                    continue
                dest = raw_dir / fname
                http_fetcher.download_to_file(dl_url, dest)
                if dest.suffix.lower() == ".zip" and zipfile.is_zipfile(dest):
                    ResearchPacksFetcher._safe_extract_zip(dest, raw_dir)
                    dest.unlink(missing_ok=True)
            return

    fname = Path(urlsplit(uri).path).name or "lecnet_citations.json"
    dest = raw_dir / fname
    http_fetcher.download_to_file(uri, dest)
    if dest.suffix.lower() == ".zip" and zipfile.is_zipfile(dest):
        ResearchPacksFetcher._safe_extract_zip(dest, raw_dir)
        dest.unlink(missing_ok=True)


def _cmd_sync(
    *,
    lockfile: Path,
    work_dir: Path,
    tier: str = "all",
    sources: str = "all",
    hc_year_from: int | None = None,
    hc_year_to: int | None = None,
    vaquill_categories: str | None = None,
    commercial_safe_only: bool = False,
    fixture: bool = False,
    dry_run: bool = False,
    http_fetcher: SafeHttpFetcher | None = None,
    summary_out: Path | None = None,
) -> int:
    lock = load_and_validate_lockfile(lockfile)
    work_dir.mkdir(parents=True, exist_ok=True)
    state = IngestState(work_dir / "ingest_state.sqlite")
    resolved_http = http_fetcher or SafeHttpFetcher(allowed_domains=lock.allowed_domains)
    summary_sources: dict[str, dict[str, Any]] = {}
    sync_started = time.monotonic()
    try:
        tier_filter = None if tier == "all" else tier
        bulk_sync = sources.strip() == "all"
        src_filter = None if bulk_sync else [s.strip() for s in sources.split(",") if s.strip()]
        selected = lock.filter_sources(
            tier=tier_filter,  # type: ignore[arg-type]
            source_ids=src_filter,
            commercial_safe_only=commercial_safe_only,
            include_disabled=fixture,
        )
        selected_ids = {s.id for s in selected}
        if commercial_safe_only:
            selected_ids -= {"ddl_81m", "ildc"}
        log.info(
            "Starting sync: tier=%s bulk=%s fixture=%s dry_run=%s selected=%s",
            tier,
            bulk_sync,
            fixture,
            dry_run,
            sorted(selected_ids),
        )

        ingest_workers = max(1, int(os.environ.get("NYAYA_INGEST_WORKERS", "8")))
        s3_fetcher = DattamS3Fetcher(state=state, http_fetcher=http_fetcher)
        vq_fetcher = VaquillFetcher(state=state, http_fetcher=http_fetcher)
        official_fetcher = OfficialStatutesFetcher(
            http_fetcher=resolved_http,
            lockfile=lock,
            state=state,
        )
        research_fetcher = ResearchPacksFetcher(
            http_fetcher=resolved_http,
            lockfile=lock,
            state=state,
        )

        vaquill_selected = {sid for sid in selected_ids if sid.startswith("vaquill_")}
        if vaquill_selected:
            if vaquill_categories:
                cats: list[str] | None = [
                    c.strip() for c in vaquill_categories.split(",") if c.strip()
                ]
            elif "vaquill_open_india_law" in vaquill_selected:
                cats = None
            else:
                cat_map = {
                    "vaquill_central_legislation": "central",
                    "vaquill_state_legislation": "state",
                    "vaquill_regulators": "regulator",
                    "vaquill_tribunals": "tribunal",
                }
                cats = [cat_map[sid] for sid in sorted(vaquill_selected) if sid in cat_map]
            t0 = time.monotonic()
            if fixture:
                vq_res = vq_fetcher.sync_packs(
                    work_dir,
                    categories=cats,
                    dry_run=dry_run,
                    fixture_sha256sums={"in_central_legislation.parquet": "a" * 64},
                    max_workers=min(6, ingest_workers),
                )
            else:
                vq_res = vq_fetcher.sync_packs(
                    work_dir,
                    categories=cats,
                    dry_run=dry_run,
                    max_workers=min(6, ingest_workers),
                )
            summary_sources["vaquill"] = {
                "status": "succeeded",
                "duration_s": round(time.monotonic() - t0, 3),
                "downloaded": len(vq_res.downloaded_files),
                "skipped_unchanged": len(vq_res.skipped_unchanged),
            }

        if "dattam_sc_judgments" in selected_ids:
            t0 = time.monotonic()
            if fixture:
                sc_res = s3_fetcher.sync_bucket(
                    "indian-supreme-court-judgments",
                    work_dir,
                    dry_run=dry_run,
                    fixture_xml=_SAMPLE_FIXTURE_S3_XML,
                )
            else:
                sc_res = s3_fetcher.sync_bucket(
                    "indian-supreme-court-judgments",
                    work_dir,
                    prefixes=["metadata/parquet/"],
                    dry_run=dry_run,
                    max_workers=ingest_workers,
                )
            summary_sources["dattam_sc_judgments"] = {
                "status": "succeeded",
                "duration_s": round(time.monotonic() - t0, 3),
                "downloaded": len(sc_res.downloaded_keys),
                "skipped_unchanged": len(sc_res.delta.unchanged),
            }

        if "dattam_hc_judgments" in selected_ids:
            t0 = time.monotonic()
            if fixture:
                hc_res = s3_fetcher.sync_bucket(
                    "indian-high-court-judgments",
                    work_dir,
                    year_from=hc_year_from,
                    year_to=hc_year_to,
                    dry_run=dry_run,
                    fixture_xml=_SAMPLE_FIXTURE_HC_S3_XML,
                )
            else:
                hc_res = s3_fetcher.sync_bucket(
                    "indian-high-court-judgments",
                    work_dir,
                    prefixes=["metadata/parquet/", "metadata/parquet_case_details/"],
                    year_from=hc_year_from,
                    year_to=hc_year_to,
                    dry_run=dry_run,
                    max_workers=ingest_workers,
                )
            summary_sources["dattam_hc_judgments"] = {
                "status": "succeeded",
                "duration_s": round(time.monotonic() - t0, 3),
                "downloaded": len(hc_res.downloaded_keys),
                "skipped_unchanged": len(hc_res.delta.unchanged),
            }

        for sid in OFFICIAL_SOURCE_IDS:
            if sid == "cad_debates":
                continue
            if sid in selected_ids:
                _sync_auxiliary_source(
                    official_fetcher,
                    sid,
                    work_dir=work_dir,
                    dry_run=dry_run,
                    fixture=fixture,
                    bulk_sync=bulk_sync,
                    summary_records=summary_sources,
                )

        if "cad_debates" in selected_ids:
            cad_fetcher = (
                CadOfficialFetcher(http_fetcher=http_fetcher)
                if http_fetcher is not None
                else CadOfficialFetcher()
            )
            _run_auxiliary_sync(
                "cad_debates",
                lambda: cad_fetcher.sync_all_volumes(
                    work_dir,
                    fixture=fixture,
                    dry_run=dry_run,
                ),
                bulk_sync=bulk_sync,
                summary_records=summary_sources,
            )

        for sid in RESEARCH_SOURCE_IDS:
            if sid in ("ddl_81m", "ildc"):
                continue
            if sid in selected_ids:
                _sync_auxiliary_source(
                    research_fetcher,
                    sid,
                    work_dir=work_dir,
                    dry_run=dry_run,
                    fixture=fixture,
                    bulk_sync=bulk_sync,
                    summary_records=summary_sources,
                )

        backfill_fetcher = TribunalBackfillFetcher(
            transport=getattr(http_fetcher, "_transport", None) if http_fetcher is not None else None
        )

        if "nclat_orders" in selected_ids:
            _run_auxiliary_sync(
                "nclat_orders",
                lambda: backfill_fetcher.sync_nclat_orders(
                    work_dir,
                    dry_run=dry_run,
                    fixture=fixture,
                ),
                bulk_sync=bulk_sync,
                summary_records=summary_sources,
            )

        if "overthelex_decisions" in selected_ids:
            _run_auxiliary_sync(
                "overthelex_decisions",
                lambda: backfill_fetcher.sync_overthelex_decisions(
                    work_dir,
                    dry_run=dry_run,
                    fixture=fixture,
                ),
                bulk_sync=bulk_sync,
                summary_records=summary_sources,
            )

        if "ildc" in selected_ids and not commercial_safe_only:
            _run_auxiliary_sync(
                "ildc",
                lambda: backfill_fetcher.sync_iltur_and_nyayaanumana(
                    work_dir,
                    dry_run=dry_run,
                    fixture=fixture,
                ),
                bulk_sync=bulk_sync,
                summary_records=summary_sources,
            )

        if "opennyai_legal_nlp" in selected_ids:
            _run_auxiliary_sync(
                "opennyai_legal_nlp",
                lambda: backfill_fetcher.sync_opennyai_enrichment(
                    work_dir,
                    dry_run=dry_run,
                    fixture=fixture,
                ),
                bulk_sync=bulk_sync,
                summary_records=summary_sources,
            )

        if "ddl_81m" in selected_ids:
            _run_auxiliary_sync(
                "ddl_81m",
                lambda: research_fetcher.sync_ddl_archive(
                    work_dir=work_dir,
                    dry_run=dry_run,
                    fixture=fixture,
                ),
                bulk_sync=bulk_sync,
                summary_records=summary_sources,
            )

        if "india_public_courts" in selected_ids:
            _run_auxiliary_sync(
                "india_public_courts",
                lambda: research_fetcher.sync_india_public_courts(
                    work_dir=work_dir,
                    dry_run=dry_run,
                    fixture=fixture,
                ),
                bulk_sync=bulk_sync,
                summary_records=summary_sources,
            )

        if "lecnet_citations" in selected_ids:
            lecnet_uri = lock.get_source("lecnet_citations").uri
            _run_auxiliary_sync(
                "lecnet_citations",
                lambda: _sync_lecnet_citations(
                    http_fetcher=resolved_http,
                    uri=lecnet_uri,
                    work_dir=work_dir,
                    dry_run=dry_run,
                    fixture=fixture,
                ),
                bulk_sync=bulk_sync,
                summary_records=summary_sources,
            )

        if summary_out is not None:
            summary_payload = {
                "tier": tier,
                "bulk_sync": bulk_sync,
                "fixture": fixture,
                "dry_run": dry_run,
                "duration_s": round(time.monotonic() - sync_started, 3),
                "sources": summary_sources,
            }
            summary_out.parent.mkdir(parents=True, exist_ok=True)
            tmp_summary = summary_out.with_name(f"{summary_out.name}.tmp")
            tmp_summary.write_text(json.dumps(summary_payload, indent=2), encoding="utf-8")
            tmp_summary.replace(summary_out)
        log.info(
            "Sync finished in %.2fs (%d source entries recorded)",
            time.monotonic() - sync_started,
            len(summary_sources),
        )
    finally:
        if http_fetcher is None:
            resolved_http.close()
        state.close()
    return 0


def _resolve_publish_clients(
    *,
    target: PublishTarget,
    tag: str,
    dry_run: bool,
) -> tuple[UploadClient | None, UploadClient | None]:
    if dry_run:
        return InMemoryUploadClient(), InMemoryUploadClient()

    bucket_client: UploadClient | None = None
    public_client: UploadClient | None = None

    if target in ("railway-bucket", "all"):
        endpoint = os.environ.get("NYAYA_BUCKET_ENDPOINT", "").strip()
        bucket_name = os.environ.get("NYAYA_BUCKET_NAME", "").strip()
        access_key = os.environ.get("NYAYA_BUCKET_ACCESS_KEY_ID", "").strip()
        secret_key = os.environ.get("NYAYA_BUCKET_SECRET_ACCESS_KEY", "").strip()
        region = (os.environ.get("NYAYA_BUCKET_REGION") or "auto").strip() or "auto"
        url_style = (os.environ.get("NYAYA_BUCKET_URL_STYLE") or "vhost").strip() or "vhost"
        if endpoint and bucket_name and access_key and secret_key:
            bucket_client = Boto3BucketUploadClient(
                endpoint_url=endpoint,
                bucket_name=bucket_name,
                access_key_id=access_key,
                secret_access_key=secret_key,
                region_name=region,
                url_style=url_style,
            )
        elif target == "railway-bucket":
            raise RuntimeError(
                "Missing NYAYA_BUCKET_* credentials for railway-bucket publish."
            )

    if target in ("gh-release", "all"):
        has_gh = shutil.which("gh") is not None and bool(
            os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        )
        if has_gh or target == "gh-release":
            public_client = GitHubReleaseUploadClient(tag=tag)

    if target == "all" and bucket_client is None and public_client is None:
        raise RuntimeError(
            "No publish upload clients configured for target='all' "
            "(missing NYAYA_BUCKET_* and gh/GITHUB_TOKEN)."
        )

    return bucket_client, public_client


def _parse_csv_set(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    items = {part.strip() for part in str(raw).split(",") if part.strip()}
    return items or None


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    cmd = str(args.command)

    if cmd in ("fetch", "sync"):
        return _cmd_sync(
            lockfile=args.lockfile,
            work_dir=args.work_dir,
            tier=str(args.tier),
            sources=str(args.sources),
            hc_year_from=args.hc_year_from,
            hc_year_to=args.hc_year_to,
            vaquill_categories=args.vaquill_categories,
            commercial_safe_only=bool(args.commercial_safe_only),
            fixture=bool(args.fixture),
            dry_run=bool(args.dry_run),
            summary_out=args.summary_out,
        )

    if cmd == "extract":
        if args.pdf is not None and Path(args.pdf).is_file():
            res = extract_pdf_file(args.pdf)
            if args.out is not None:
                Path(args.out).parent.mkdir(parents=True, exist_ok=True)
                Path(args.out).write_text(res.full_text, encoding="utf-8")
        return 0

    if cmd == "build-sqlite":
        bundle = (
            create_mini_ingest_input()
            if args.fixture
            else load_staged_ingest_bundle(
                args.work_dir,
                commercial_safe_only=bool(args.commercial_safe_only),
                include_hc=False,
                include_ddl=False,
            )
        )
        build_sqlite_core(
            args.out,
            input_data=bundle,
            lockfile_path=args.lockfile,
            commercial_safe_only=bool(args.commercial_safe_only),
        )
        return 0

    if cmd in ("build-lance", "build-lance-fts"):
        hc_cand = Path(args.work_dir) / "raw" / "indian-high-court-judgments"
        hc_staged_dir = hc_cand if (not args.fixture and hc_cand.is_dir()) else None
        bundle = (
            create_mini_ingest_input()
            if args.fixture
            else load_staged_ingest_bundle(
                args.work_dir,
                commercial_safe_only=bool(args.commercial_safe_only),
                include_hc=hc_staged_dir is None,
                include_ddl=False,
            )
        )
        with_embeddings = bool(args.with_embeddings) or bool(args.embedding_model)
        eff_embedder: EmbeddingProvider | None = None
        if with_embeddings:
            fe = FastEmbedEmbeddingProvider(
                model_name=str(args.embedding_model or DEFAULT_FASTEMBED_MODEL),
            )
            eff_embedder = fe if fe.is_available() else HashedNgramEmbeddingProvider()
        build_lance_fts_tables(
            args.out,
            input_data=bundle,
            commercial_safe_only=bool(args.commercial_safe_only),
            hot_hc_limit=int(args.hot_hc_limit),
            embedding_provider=eff_embedder,
            compute_embeddings=with_embeddings,
            vector_dtype="float16",
            hc_staged_dir=hc_staged_dir,
            duckdb_memory_limit=args.duckdb_memory_limit,
            duckdb_threads=int(args.duckdb_threads),
            tables=_parse_csv_set(args.lance_tables),
            tmp_root=Path(args.work_dir),
        )
        return 0

    if cmd == "build-embeddings":
        import lancedb

        fe = FastEmbedEmbeddingProvider(
            model_name=str(args.embedding_model or DEFAULT_FASTEMBED_MODEL),
        )
        embedder: EmbeddingProvider = fe if fe.is_available() else HashedNgramEmbeddingProvider()
        out_dir = Path(args.out)
        existing_tables: list[str] = []
        if not args.fixture and out_dir.is_dir():
            db = lancedb.connect(str(out_dir))
            if hasattr(db, "list_tables"):
                tbl_listing = db.list_tables()
                existing_tables = list(getattr(tbl_listing, "tables", tbl_listing))
            else:
                existing_tables = list(db.table_names())
        else:
            db = None

        if existing_tables and db is not None:
            requested = (
                [t.strip() for t in str(args.tables).split(",") if t.strip()]
                if args.tables
                else existing_tables
            )
            batch_sz = max(1, int(args.batch_size))
            arrow_dtype = pa.float16() if args.vector_dtype == "float16" else pa.float32()
            summary_counts: dict[str, int] = {}
            for tbl_name in requested:
                if tbl_name not in existing_tables:
                    continue
                tbl = db.open_table(tbl_name)
                total_rows = int(tbl.count_rows()) if hasattr(tbl, "count_rows") else None
                base_fields = [f for f in tbl.schema if f.name != "vector"]
                vec_schema = pa.schema([*base_fields, pa.field("vector", pa.list_(arrow_dtype, embedder.dim))])
                if total_rows == 0:
                    db.create_table(
                        tbl_name,
                        data=pa.Table.from_pylist([], schema=vec_schema),
                        mode="overwrite",
                    )
                    summary_counts[tbl_name] = 0
                    continue
                staging_name = f"{tbl_name}__emb_staging"
                staging_path = out_dir / f"{staging_name}.lance"
                shutil.rmtree(staging_path, ignore_errors=True)
                new_tbl = None
                written = 0
                try:
                    for rec_batch in tbl.search().limit(None).to_batches(batch_sz):
                        chunk = rec_batch.to_pylist()
                        if not chunk:
                            continue
                        texts = [
                            (f"{str(r.get('title') or '').strip()}\n{str(r.get('text') or '').strip()}").strip()
                            for r in chunk
                        ]
                        vecs = embedder.embed(texts)
                        for rec, vec in zip(chunk, vecs, strict=True):
                            rec["vector"] = [float(x) for x in vec]
                        pa_chunk = pa.Table.from_pylist(chunk, schema=vec_schema)
                        if new_tbl is None:
                            new_tbl = db.create_table(staging_name, data=pa_chunk, mode="overwrite")
                        else:
                            new_tbl.add(pa_chunk)
                        written += len(chunk)
                    if new_tbl is None:
                        db.create_table(
                            staging_name,
                            data=pa.Table.from_pylist([], schema=vec_schema),
                            mode="overwrite",
                        )
                    else:
                        new_tbl.create_fts_index("text", replace=True, with_position=True)
                    del new_tbl
                    del tbl
                    final_path = out_dir / f"{tbl_name}.lance"
                    backup_path = out_dir / f"{tbl_name}__emb_backup.lance"
                    shutil.rmtree(backup_path, ignore_errors=True)
                    if final_path.exists():
                        final_path.replace(backup_path)
                    try:
                        staging_path.replace(final_path)
                    except Exception:
                        if backup_path.exists() and not final_path.exists():
                            backup_path.replace(final_path)
                        raise
                    shutil.rmtree(backup_path, ignore_errors=True)
                except Exception:
                    shutil.rmtree(staging_path, ignore_errors=True)
                    raise
                summary_counts[tbl_name] = written
            print(json.dumps(summary_counts, indent=2))
            return 0

        hc_cand = Path(args.work_dir) / "raw" / "indian-high-court-judgments"
        hc_staged_dir = hc_cand if (not args.fixture and hc_cand.is_dir()) else None
        bundle = (
            create_mini_ingest_input()
            if args.fixture
            else load_staged_ingest_bundle(
                args.work_dir,
                commercial_safe_only=bool(args.commercial_safe_only),
                include_hc=hc_staged_dir is None,
                include_ddl=False,
            )
        )
        counts = build_lance_fts_tables(
            out_dir,
            input_data=bundle,
            commercial_safe_only=bool(args.commercial_safe_only),
            hot_hc_limit=int(args.hot_hc_limit),
            embedding_provider=embedder,
            compute_embeddings=True,
            vector_dtype=args.vector_dtype,
            hc_staged_dir=hc_staged_dir,
        )
        print(json.dumps(counts, indent=2))
        return 0

    if cmd in ("build-parquet", "compact-parquet"):
        raw_dir = Path(args.work_dir) / "raw"
        ddl_cand = raw_dir / "ddl_81m"
        hc_cand = raw_dir / "indian-high-court-judgments"
        ddl_staged_dir = (
            ddl_cand
            if (not args.fixture and not args.commercial_safe_only and ddl_cand.is_dir())
            else None
        )
        hc_staged_dir = hc_cand if (not args.fixture and hc_cand.is_dir()) else None
        bundle = (
            create_mini_ingest_input()
            if args.fixture
            else load_staged_ingest_bundle(
                args.work_dir,
                commercial_safe_only=bool(args.commercial_safe_only),
                include_hc=hc_staged_dir is None,
                include_ddl=ddl_staged_dir is None,
            )
        )
        out_root = Path(args.out)
        if out_root.name == "parquet":
            out_root = out_root.parent
        build_compacted_parquets(
            out_root,
            input_data=bundle,
            commercial_safe_only=bool(args.commercial_safe_only),
            ddl_staged_dir=ddl_staged_dir,
            hc_staged_dir=hc_staged_dir,
            memory_limit=args.duckdb_memory_limit,
            zstd_level=int(args.zstd_level),
            tmp_root=Path(args.work_dir),
            datasets=_parse_csv_set(args.datasets),
            hc_year_from=args.hc_year_from,
            hc_year_to=args.hc_year_to,
            baseline_manifest=args.baseline_manifest,
        )
        return 0

    if cmd == "build-citations":
        sqlite_path = Path(args.sqlite)
        work_dir = Path(args.work_dir)
        summary: dict[str, Any] = {}
        if not args.skip_s3:
            summary["s3_extraction"] = extract_sc_s3_pdf_citations(
                sqlite_path,
                work_dir,
                max_workers=int(args.max_workers),
                limit=args.limit,
                fixture=bool(args.fixture),
            )
        lecnet_dir = work_dir / "raw" / "lecnet_citations"
        lecnet_edges: list[dict[str, Any]] = []
        if not args.skip_lecnet and lecnet_dir.is_dir():
            sc_rows: list[dict[str, Any]] = []
            if sqlite_path.is_file():
                all_j, _, _ = _load_sqlite_corpus_inputs(sqlite_path)
                sc_rows = [j for j in all_j if j.get("tier") == "sc"]
            lecnet_edges = load_lecnet_edges(lecnet_dir, sc_rows)
            inserted_lecnet = 0
            updated_lecnet = 0
            if lecnet_edges and sqlite_path.is_file():
                inserted_lecnet, updated_lecnet = _merge_edges_into_sqlite(
                    sqlite_path,
                    lecnet_edges,
                )
            summary["lecnet"] = {
                "loaded_edges": len(lecnet_edges),
                "inserted_edges": inserted_lecnet,
                "updated_cited_by": updated_lecnet,
            }
        if args.out is not None:
            out_path = Path(args.out)
            pq_target = out_path if out_path.suffix.lower() == ".parquet" else (out_path / "extracted_edges.parquet")
            default_pq = work_dir / "citations" / "extracted_edges.parquet"
            if default_pq.is_file() and not lecnet_edges:
                pq_target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(default_pq, pq_target)
            elif lecnet_edges or not default_pq.is_file():
                combined: list[dict[str, Any]] = []
                if default_pq.is_file():
                    import pyarrow.parquet as pq

                    combined.extend(pq.read_table(default_pq).to_pylist())
                combined.extend(lecnet_edges)
                _write_edges_parquet(combined, pq_target)
        print(json.dumps(summary, indent=2))
        return 0

    if cmd == "sync-cause-lists":
        cl_fetcher = CauseListPortalFetcher()
        cl_summary = cl_fetcher.sync_all(
            args.work_dir,
            fixture=bool(args.fixture),
            dry_run=bool(args.dry_run),
        )
        if args.out is not None and not args.dry_run and cl_summary.output_path.is_file():
            out_path = Path(args.out)
            dest = out_path if out_path.suffix.lower() == ".jsonl" else (out_path / "cause_lists.jsonl")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cl_summary.output_path, dest)
        pub_res = None
        if args.publish_bucket:
            pub_res = publish_cause_lists_to_bucket(
                cl_summary.output_path,
                dry_run=bool(args.dry_run),
            )
        payload = {
            "total_entries": cl_summary.total_entries,
            "by_forum": cl_summary.by_forum,
            "errors": cl_summary.errors,
            "output_path": str(cl_summary.output_path),
            "published": pub_res.published if pub_res is not None else False,
        }
        print(json.dumps(payload, indent=2))
        return 0

    if cmd in ("gate", "verify-gate"):
        report = run_quality_gate(
            args.build_dir,
            strict_landmarks=bool(args.strict),
            write_gate_pass=True,
            baseline_manifest=args.baseline_manifest,
            delta_mode=bool(args.delta_mode),
            expected_lance_tables=_parse_csv_set(args.lance_tables),
            min_retention_ratio=float(args.min_retention_ratio),
            allow_regression=bool(args.allow_regression),
        )
        if args.report is not None:
            Path(args.report).parent.mkdir(parents=True, exist_ok=True)
            Path(args.report).write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
        if not report.passed:
            for err in report.all_errors:
                print(err, file=sys.stderr)
            return 1
        return 0

    if cmd == "fetch-baseline":
        endpoint = os.environ.get("NYAYA_BUCKET_ENDPOINT", "").strip()
        bucket_name = os.environ.get("NYAYA_BUCKET_NAME", "").strip()
        access_key = os.environ.get("NYAYA_BUCKET_ACCESS_KEY_ID", "").strip()
        secret_key = os.environ.get("NYAYA_BUCKET_SECRET_ACCESS_KEY", "").strip()
        region = (os.environ.get("NYAYA_BUCKET_REGION") or "auto").strip() or "auto"
        url_style = (os.environ.get("NYAYA_BUCKET_URL_STYLE") or "vhost").strip() or "vhost"
        if not (endpoint and bucket_name and access_key and secret_key):
            log.warning("Bucket credentials incomplete; skipping baseline manifest fetch.")
            return 0
        baseline_client = Boto3BucketUploadClient(
            endpoint_url=endpoint,
            bucket_name=bucket_name,
            access_key_id=access_key,
            secret_access_key=secret_key,
            region_name=region,
            url_style=url_style,
        )
        raw = baseline_client.download_bytes("current/manifest.json")
        if raw is None:
            log.info("No current/manifest.json found in bucket %s.", bucket_name)
            return 0
        manifest = CorpusManifest.model_validate(json.loads(raw.decode("utf-8")))
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = out_path.with_name(f"{out_path.name}.tmp")
        tmp_path.write_text(json.dumps(manifest.model_dump(), indent=2), encoding="utf-8")
        tmp_path.replace(out_path)
        log.info(
            "Fetched baseline manifest from s3://%s/current/manifest.json (tag=%s, datasets=%d)",
            bucket_name,
            manifest.release_tag,
            len(manifest.datasets),
        )
        return 0

    if cmd == "publish":
        bucket_client, public_client = _resolve_publish_clients(
            target=args.target,
            tag=args.tag,
            dry_run=bool(args.dry_run),
        )
        publish_release(
            args.build_dir,
            tag=args.tag,
            target=args.target,
            bucket_client=bucket_client,
            public_client=public_client,
            dry_run=bool(args.dry_run),
            baseline_manifest=args.baseline_manifest,
            merge_baseline=bool(args.merge_baseline),
            delta_mode=bool(args.delta_mode),
            keep_releases=int(args.keep_releases),
        )
        return 0

    if cmd == "all":
        _cmd_sync(
            lockfile=args.lockfile,
            work_dir=args.work_dir,
            hc_year_from=args.hc_year_from,
            hc_year_to=args.hc_year_to,
            vaquill_categories=args.vaquill_categories,
            commercial_safe_only=bool(args.commercial_safe_only),
            fixture=bool(args.fixture),
            dry_run=bool(args.dry_run),
        )
        raw_dir = Path(args.work_dir) / "raw"
        ddl_cand = raw_dir / "ddl_81m"
        hc_cand = raw_dir / "indian-high-court-judgments"
        ddl_staged_dir = (
            ddl_cand
            if (not args.fixture and not args.commercial_safe_only and ddl_cand.is_dir())
            else None
        )
        hc_staged_dir = hc_cand if (not args.fixture and hc_cand.is_dir()) else None
        bundle = (
            create_mini_ingest_input()
            if args.fixture
            else load_staged_ingest_bundle(
                args.work_dir,
                commercial_safe_only=bool(args.commercial_safe_only),
                include_hc=hc_staged_dir is None,
                include_ddl=ddl_staged_dir is None,
            )
        )
        build_dir = Path(args.build_dir)
        build_sqlite_core(
            build_dir / "nyaya-core.sqlite",
            input_data=bundle,
            lockfile_path=args.lockfile,
            commercial_safe_only=bool(args.commercial_safe_only),
        )
        build_lance_fts_tables(
            build_dir / "lancedb",
            input_data=bundle,
            commercial_safe_only=bool(args.commercial_safe_only),
            hc_staged_dir=hc_staged_dir,
            tmp_root=Path(args.work_dir),
        )
        build_compacted_parquets(
            build_dir,
            input_data=bundle,
            commercial_safe_only=bool(args.commercial_safe_only),
            ddl_staged_dir=ddl_staged_dir,
            hc_staged_dir=hc_staged_dir,
            tmp_root=Path(args.work_dir),
        )
        report = run_quality_gate(
            build_dir,
            strict_landmarks=not bool(args.fixture),
            write_gate_pass=True,
        )
        if not report.passed:
            for err in report.all_errors:
                print(err, file=sys.stderr)
            return 1
        bucket_client, public_client = _resolve_publish_clients(
            target=args.target,
            tag=args.tag,
            dry_run=bool(args.dry_run),
        )
        publish_release(
            build_dir,
            tag=args.tag,
            target=args.target,
            bucket_client=bucket_client,
            public_client=public_client,
            dry_run=bool(args.dry_run),
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
