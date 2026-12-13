"""LanceDB native Rust BM25 FTS + optional vector table builder for SC, HC, State/Regulators, Tribunals, and CAD Debates."""

from __future__ import annotations

import gc
import hashlib
import json
import logging
import math
import os
import re
import shutil
import tempfile
import unicodedata
import warnings
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import duckdb
import lancedb
import pyarrow as pa
import pyarrow.parquet as pq

from ...retrieval.hybrid import (
    EmbeddingProvider,
    FastEmbedEmbeddingProvider,
    HashedNgramEmbeddingProvider,
)
from ...sanitize import (
    escape_corpus_delimiters,
    normalize_identifier,
    normalize_metadata_text,
    strip_control_chars,
)
from ...storage.lance_store import (
    CAD_DEBATES_TABLE,
    CORE_PROVISIONS_TABLE,
    HC_HOT_CHUNKS_TABLE,
    SC_CHUNKS_TABLE,
    STATE_ACTS_REGULATORS_TABLE,
    TRIBUNAL_CHUNKS_TABLE,
)
from ..extract.chunker import chunk_legal_text
from ..extract.normalize import normalize_legal_record, strip_commercial_headnotes
from ..state import IngestState, dedupe_and_merge_hc_rows
from .sqlite_core import IngestInputBundle, create_mini_ingest_input

log = logging.getLogger("nyaya.ingest.lance_fts")
_DEFAULT_DUCKDB_MEMORY_LIMIT = "4GB"
_STATE_COMMIT_BATCH = 5_000

_SC_CHUNKS_SCHEMA = pa.schema(
    [
        pa.field("chunk_id", pa.string()),
        pa.field("case_id", pa.string()),
        pa.field("year", pa.int64()),
        pa.field("decision_date", pa.string()),
        pa.field("title", pa.string()),
        pa.field("neutral_citation", pa.string()),
        pa.field("air_citation", pa.string()),
        pa.field("scc_citation", pa.string()),
        pa.field("author_judge", pa.string()),
        pa.field("bench_strength", pa.int64()),
        pa.field("opinion_type", pa.string()),
        pa.field("para_start", pa.int64()),
        pa.field("para_end", pa.int64()),
        pa.field("page_start", pa.int64()),
        pa.field("page_end", pa.int64()),
        pa.field("acts_cited", pa.list_(pa.string())),
        pa.field("text", pa.string()),
        pa.field("commercial_safe", pa.bool_()),
        pa.field("terms_status", pa.string()),
        pa.field("license_spdx", pa.string()),
        pa.field("source_id", pa.string()),
        pa.field("source_url", pa.string()),
        pa.field("text_sha256", pa.string()),
    ]
)

_HC_HOT_CHUNKS_SCHEMA = pa.schema(
    [
        *_SC_CHUNKS_SCHEMA,
        pa.field("court_code", pa.string()),
        pa.field("bench", pa.string()),
        pa.field("cnr", pa.string()),
        pa.field("disposal_nature", pa.string()),
        pa.field("is_reportable", pa.bool_()),
    ]
)

_STATE_ACTS_REGULATORS_SCHEMA = pa.schema(
    [
        pa.field("doc_id", pa.string()),
        pa.field("act_id", pa.string()),
        pa.field("short_name", pa.string()),
        pa.field("jurisdiction", pa.string()),
        pa.field("category", pa.string()),
        pa.field("kind", pa.string()),
        pa.field("ref", pa.string()),
        pa.field("title", pa.string()),
        pa.field("status", pa.string()),
        pa.field("effective_date", pa.string()),
        pa.field("text", pa.string()),
        pa.field("commercial_safe", pa.bool_()),
        pa.field("terms_status", pa.string()),
        pa.field("license_spdx", pa.string()),
        pa.field("source_id", pa.string()),
        pa.field("source_url", pa.string()),
        pa.field("text_sha256", pa.string()),
    ]
)

_TRIBUNAL_CHUNKS_SCHEMA = pa.schema(
    [
        pa.field("chunk_id", pa.string()),
        pa.field("case_id", pa.string()),
        pa.field("forum_code", pa.string()),
        pa.field("court_code", pa.string()),
        pa.field("court_name", pa.string()),
        pa.field("bench", pa.string()),
        pa.field("year", pa.int64()),
        pa.field("decision_date", pa.string()),
        pa.field("title", pa.string()),
        pa.field("neutral_citation", pa.string()),
        pa.field("author_judge", pa.string()),
        pa.field("case_type", pa.string()),
        pa.field("disposal_nature", pa.string()),
        pa.field("acts_cited", pa.list_(pa.string())),
        pa.field("para_start", pa.int64()),
        pa.field("para_end", pa.int64()),
        pa.field("text", pa.string()),
        pa.field("commercial_safe", pa.bool_()),
        pa.field("terms_status", pa.string()),
        pa.field("license_spdx", pa.string()),
        pa.field("source_id", pa.string()),
        pa.field("source_url", pa.string()),
        pa.field("text_sha256", pa.string()),
    ]
)

_CAD_DEBATES_SCHEMA = pa.schema(
    [
        pa.field("chunk_id", pa.string()),
        pa.field("debate_id", pa.string()),
        pa.field("volume", pa.string()),
        pa.field("sitting_date", pa.string()),
        pa.field("year", pa.int64()),
        pa.field("speaker", pa.string()),
        pa.field("article_ref", pa.string()),
        pa.field("title", pa.string()),
        pa.field("text", pa.string()),
        pa.field("commercial_safe", pa.bool_()),
        pa.field("terms_status", pa.string()),
        pa.field("license_spdx", pa.string()),
        pa.field("source_id", pa.string()),
        pa.field("source_url", pa.string()),
        pa.field("text_sha256", pa.string()),
    ]
)


_CORE_PROVISIONS_SCHEMA = _STATE_ACTS_REGULATORS_SCHEMA

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_OR_ERROR_PREFIX_RE = re.compile(
    r"^\s*(?:<html\b|<!DOCTYPE\b|\{\s*\"error\"|404\s+Not\s+Found)",
    re.IGNORECASE,
)
_COMMERCIAL_HEADNOTE_RE = re.compile(
    r"\b(?:SCC\s+OnLine\s*(?:Headnote|Editorial|Digest|Copyright|Summary|Disclaimer|:)|Manupatra|AIR\s+Headnote)\b",
    re.IGNORECASE,
)


def _sql_lit(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def _sql_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _resolve_duckdb_memory_limit(memory_limit: str | None) -> str:
    if memory_limit is not None and str(memory_limit).strip():
        return str(memory_limit).strip()
    env_val = os.environ.get("NYAYA_DUCKDB_MEMORY_LIMIT", "").strip()
    return env_val or _DEFAULT_DUCKDB_MEMORY_LIMIT


def _safe_int(val: Any, default: int) -> int:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    raw = str(val).strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        try:
            return int(float(raw))
        except ValueError:
            return default


def _safe_str(mapping: Mapping[str, Any], key: str, default: str = "") -> str:
    val = mapping.get(key)
    if val is None:
        return default
    return str(val).strip()


def _meta(value: Any, max_chars: int = 512) -> str:
    """Normalize an untrusted metadata field for LanceDB storage."""
    if value is None:
        return ""
    return normalize_metadata_text(value, max_chars=max_chars)


def _safe_acts_cited(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, (list, tuple)):
        return [str(x).strip() for x in val if x is not None and str(x).strip()]
    if isinstance(val, str):
        raw = val.strip()
        if not raw:
            return []
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if x is not None and str(x).strip()]
            except json.JSONDecodeError:
                pass
        return [raw]
    s = str(val).strip()
    return [s] if s else []


def _clean_hc_title_light(raw_title: str) -> str:
    nfc = unicodedata.normalize("NFC", raw_title or "")
    cleaned = strip_control_chars(nfc)
    cleaned = strip_commercial_headnotes(cleaned)
    cleaned = escape_corpus_delimiters(cleaned)
    return cleaned.replace("\r\n", "\n").replace("\r", "\n").strip()


def _validate_parquet_files(paths: list[Path]) -> list[Path]:
    valid: list[Path] = []
    for p in paths:
        try:
            if not p.is_file() or p.stat().st_size <= 0:
                log.warning("Skipping 0-byte or missing parquet file: %s", p)
                continue
            pq.ParquetFile(p)
            valid.append(p)
        except Exception as exc:
            log.warning("Skipping corrupt/unreadable parquet file %s: %s", p, exc)
    return valid


def _extract_court_partition(path: Path, root: Path) -> str | None:
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        parts = path.parts
    for part in parts:
        low = part.lower()
        if low.startswith("court="):
            raw = part.split("=", 1)[1].strip().replace("~", "_")
            if raw:
                return raw
    return None


def _flush_state_batch(
    state: IngestState | None,
    pending: list[tuple[str, str]],
) -> None:
    if state is None or not pending:
        return
    if hasattr(state, "mark_docs_indexed_batch"):
        state.mark_docs_indexed_batch(pending)
    else:
        for doc_id, sha in pending:
            state.mark_doc_indexed(doc_id, sha)
    pending.clear()


def _is_clean_hc_text(text: str) -> bool:
    if not text or not text.strip():
        return False
    if _HTML_OR_ERROR_PREFIX_RE.search(text):
        return False
    if _COMMERCIAL_HEADNOTE_RE.search(text):
        return False
    printable = sum(1 for ch in text if ch.isprintable() or ch in "\n\r\t")
    return (printable / len(text)) >= 0.90


def _normalize_hc_date_str(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    raw = str(val).strip()
    if not raw or raw.lower() in ("none", "null", "nat", "nan"):
        return None
    if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
        try:
            date.fromisoformat(raw[:10])
            return raw[:10]
        except ValueError:
            pass
    m = re.match(r"^(\d{2})[-/](\d{2})[-/](\d{4})", raw)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return None
    return None


def _is_hc_mobile_parquet(path: Path, root: Path) -> bool:
    parts_low = [part.lower() for part in path.relative_to(root).parts]
    return any(
        "case_details-mobile" in part
        or "case_details_mobile" in part
        or "parquet_case_details" in part
        for part in parts_low
    )


def _discover_hc_parquets(hc_staged_dir: Path) -> tuple[list[Path], list[Path]]:
    if not hc_staged_dir.is_dir():
        return [], []
    all_parquets = sorted(p for p in hc_staged_dir.rglob("*.parquet") if p.is_file())
    mobile_files = [p for p in all_parquets if _is_hc_mobile_parquet(p, hc_staged_dir)]
    mobile_set = set(mobile_files)

    meta_pq_dir = hc_staged_dir / "metadata" / "parquet"
    if meta_pq_dir.is_dir():
        web_files = sorted(
            p for p in meta_pq_dir.rglob("*.parquet") if p.is_file() and p not in mobile_set
        )
        if web_files:
            return web_files, mobile_files

    web_files = [p for p in all_parquets if p not in mobile_set]
    return web_files, mobile_files


def _schema_with_optional_vector(
    base_schema: pa.Schema,
    embedding_provider: EmbeddingProvider | None,
    *,
    vector_dtype: Literal["float16", "float32"] = "float16",
) -> pa.Schema:
    if embedding_provider is None:
        return base_schema
    if vector_dtype not in ("float16", "float32"):
        raise ValueError(f"Unsupported vector_dtype {vector_dtype!r}; expected 'float16' or 'float32'.")
    arrow_dtype = pa.float16() if vector_dtype == "float16" else pa.float32()
    return pa.schema([*base_schema, pa.field("vector", pa.list_(arrow_dtype, embedding_provider.dim))])


def _attach_embeddings(
    batch: list[dict[str, Any]],
    embedding_provider: EmbeddingProvider | None,
) -> None:
    if embedding_provider is None or not batch:
        return
    texts: list[str] = []
    for rec in batch:
        title = str(rec.get("title") or "").strip()
        body = str(rec.get("text") or "").strip()
        texts.append(f"{title}\n{body}".strip() if title else body)
    vecs = embedding_provider.embed(texts)
    for rec, vec in zip(batch, vecs, strict=True):
        rec["vector"] = [float(x) for x in vec]


def _write_lance_table_batched(
    db: Any,
    table_name: str,
    records: Iterable[dict[str, Any]],
    schema: pa.Schema,
    *,
    batch_size: int = 10_000,
    embedding_provider: EmbeddingProvider | None = None,
    vector_dtype: Literal["float16", "float32"] = "float16",
) -> int:
    eff_schema = _schema_with_optional_vector(
        schema,
        embedding_provider,
        vector_dtype=vector_dtype,
    )
    tbl: Any = None
    batch: list[dict[str, Any]] = []
    total = 0

    for rec in records:
        batch.append(rec)
        if len(batch) >= batch_size:
            _attach_embeddings(batch, embedding_provider)
            pa_tbl = pa.Table.from_pylist(batch, schema=eff_schema)
            if tbl is None:
                tbl = db.create_table(table_name, data=pa_tbl, mode="overwrite")
            else:
                tbl.add(pa_tbl)
            total += len(batch)
            batch.clear()

    if batch:
        _attach_embeddings(batch, embedding_provider)
        pa_tbl = pa.Table.from_pylist(batch, schema=eff_schema)
        if tbl is None:
            tbl = db.create_table(table_name, data=pa_tbl, mode="overwrite")
        else:
            tbl.add(pa_tbl)
        total += len(batch)

    if tbl is None:
        tbl = db.create_table(
            table_name,
            data=pa.Table.from_pylist([], schema=eff_schema),
            mode="overwrite",
        )

    if total > 0 and hasattr(tbl, "optimize"):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                tbl.optimize(cleanup_older_than=timedelta(0))
        except Exception as exc:
            log.warning("LanceDB pre-FTS optimize skipped for %s: %s", table_name, exc)

    try:
        tbl.create_fts_index("text", replace=True, with_position=True)
    except Exception as exc:
        if total > 0:
            raise
        log.warning("LanceDB 0-row FTS index creation failed for %s: %s", table_name, exc)

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            if hasattr(tbl, "optimize"):
                tbl.optimize(cleanup_older_than=timedelta(0))
            elif hasattr(tbl, "cleanup_old_versions"):
                tbl.cleanup_old_versions(older_than=timedelta(0))
    except Exception as exc:
        log.warning("LanceDB optimize/cleanup skipped for %s: %s", table_name, exc)

    return total


def _iter_sc_records(
    bundle: IngestInputBundle,
    *,
    commercial_safe_only: bool,
    state: IngestState | None,
) -> Iterator[dict[str, Any]]:
    sc_inputs = [*bundle.sc_judgments, *bundle.ildc_rows]
    pending_state: list[tuple[str, str]] = []
    try:
        for j in sc_inputs:
            comm_safe = bool(j.get("commercial_safe", True))
            if commercial_safe_only and not comm_safe:
                continue
            case_id = _safe_str(j, "case_id")
            if not case_id:
                log.warning("Skipping SC record missing case_id")
                continue
            raw_text = str(j.get("text") or j.get("title") or "")
            norm = normalize_legal_record(raw_text, doc_id=case_id, metadata=j)
            if norm.blocked_by_publication_ban or not norm.cleaned_text:
                continue

            year_val = _safe_int(j.get("year"), 2020)
            bench_val = _safe_int(j.get("bench_strength"), 1)
            acts_cited = [_meta(a, 128) for a in _safe_acts_cited(j.get("acts_cited"))]
            chunks = chunk_legal_text(norm.cleaned_text, doc_id=case_id)
            for ch in chunks:
                yield {
                    "chunk_id": f"{case_id}:{ch.chunk_index}",
                    "case_id": case_id,
                    "year": year_val,
                    "decision_date": str(j.get("decision_date") or ""),
                    "title": _meta(j.get("title")),
                    "neutral_citation": _meta(j.get("neutral_citation"), 128),
                    "air_citation": _meta(j.get("air_citation"), 128),
                    "scc_citation": _meta(j.get("scc_citation"), 128),
                    "author_judge": _meta(j.get("author_judge") or j.get("judge")),
                    "bench_strength": bench_val,
                    "opinion_type": "majority",
                    "para_start": int(ch.para_start),
                    "para_end": int(ch.para_end),
                    "page_start": int(ch.page_start),
                    "page_end": int(ch.page_end),
                    "acts_cited": acts_cited,
                    "text": ch.text,
                    "commercial_safe": comm_safe,
                    "terms_status": str(
                        j.get("terms_status")
                        or ("cleared" if comm_safe else "non_commercial_only")
                    ),
                    "license_spdx": str(
                        j.get("license_spdx") or ("CC-BY-4.0" if comm_safe else "CC-BY-NC-4.0")
                    ),
                    "source_id": str(
                        j.get("source_id") or ("dattam_sc_judgments" if comm_safe else "ildc")
                    ),
                    "source_url": _meta(
                        j.get("source_url")
                        or "https://indian-supreme-court-judgments.s3.ap-south-1.amazonaws.com",
                        2048,
                    ),
                    "text_sha256": ch.chunk_sha256,
                }
            if state is not None:
                pending_state.append((case_id, norm.text_sha256))
                if len(pending_state) >= _STATE_COMMIT_BATCH:
                    _flush_state_batch(state, pending_state)
    finally:
        _flush_state_batch(state, pending_state)


def _iter_hc_records(
    bundle: IngestInputBundle,
    *,
    commercial_safe_only: bool,
    hot_hc_limit: int,
    state: IngestState | None,
) -> Iterator[dict[str, Any]]:
    merged_hc = dedupe_and_merge_hc_rows(bundle.hc_web_rows, bundle.hc_mobile_rows)
    if len(merged_hc) > hot_hc_limit:
        by_court: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in merged_hc:
            if commercial_safe_only and not bool(r.get("commercial_safe", True)):
                continue
            cc = str(r.get("court_code") or "HC")
            by_court[cc].append(r)
        for court_rows in by_court.values():
            court_rows.sort(
                key=lambda r: (
                    1 if bool(r.get("is_reportable")) else 0,
                    _safe_int(r.get("bench_strength"), 0),
                    1 if str(r.get("text") or "").strip() else 0,
                    _safe_int(r.get("year"), 0),
                    str(r.get("decision_date") or ""),
                ),
                reverse=True,
            )
        court_iters = [iter(by_court[cc]) for cc in sorted(by_court.keys())]
        selected: list[dict[str, Any]] = []
        while len(selected) < hot_hc_limit and court_iters:
            next_iters = []
            for it in court_iters:
                item = next(it, None)
                if item is not None:
                    selected.append(item)
                    next_iters.append(it)
                    if len(selected) >= hot_hc_limit:
                        break
            court_iters = next_iters
        merged_hc = selected

    pending_state: list[tuple[str, str]] = []
    try:
        for j in merged_hc:
            comm_safe = bool(j.get("commercial_safe", True))
            if commercial_safe_only and not comm_safe:
                continue
            case_id = normalize_identifier(_safe_str(j, "case_id"), max_chars=256)
            if not case_id:
                log.warning("Skipping HC record missing case_id")
                continue
            raw_text = str(j.get("text") or j.get("title") or "")
            norm = normalize_legal_record(raw_text, doc_id=case_id, metadata=j)
            if norm.blocked_by_publication_ban or not norm.cleaned_text:
                continue
            year_val = _safe_int(j.get("year"), 2024)
            bench_val = _safe_int(j.get("bench_strength"), 1)
            acts_cited = [_meta(a, 128) for a in _safe_acts_cited(j.get("acts_cited"))]
            chunks = chunk_legal_text(norm.cleaned_text, doc_id=case_id)
            for ch in chunks:
                yield {
                    "chunk_id": f"{case_id}:{ch.chunk_index}",
                    "case_id": case_id,
                    "year": year_val,
                    "decision_date": str(j.get("decision_date") or ""),
                    "title": _meta(j.get("title")),
                    "neutral_citation": _meta(j.get("neutral_citation"), 128),
                    "air_citation": _meta(j.get("air_citation"), 128),
                    "scc_citation": _meta(j.get("scc_citation"), 128),
                    "author_judge": _meta(j.get("author_judge") or j.get("judge")),
                    "bench_strength": bench_val,
                    "opinion_type": "majority",
                    "para_start": int(ch.para_start),
                    "para_end": int(ch.para_end),
                    "page_start": int(ch.page_start),
                    "page_end": int(ch.page_end),
                    "acts_cited": acts_cited,
                    "text": ch.text,
                    "commercial_safe": comm_safe,
                    "terms_status": str(j.get("terms_status") or "cleared"),
                    "license_spdx": str(j.get("license_spdx") or "CC-BY-4.0"),
                    "source_id": str(j.get("source_id") or "dattam_hc_judgments"),
                    "source_url": _meta(
                        j.get("source_url")
                        or "https://indian-high-court-judgments.s3.ap-south-1.amazonaws.com",
                        2048,
                    ),
                    "text_sha256": ch.chunk_sha256,
                    "court_code": normalize_identifier(
                        str(j.get("court_code") or "7_26"), max_chars=64
                    ),
                    "bench": _meta(j.get("bench") or "Principal"),
                    "cnr": _meta(j.get("cnr"), 64),
                    "disposal_nature": _meta(j.get("disposal_nature"), 256),
                    "is_reportable": bool(j.get("is_reportable", True)),
                }
            if state is not None:
                pending_state.append((case_id, norm.text_sha256))
                if len(pending_state) >= _STATE_COMMIT_BATCH:
                    _flush_state_batch(state, pending_state)
    finally:
        _flush_state_batch(state, pending_state)


def _iter_hc_records_streaming(
    hc_staged_dir: Path | str,
    *,
    commercial_safe_only: bool,
    hot_hc_limit: int,
    state: IngestState | None,
    memory_limit: str | None = None,
    threads: int | None = None,
    duckdb_memory_limit: str | None = None,
    duckdb_threads: int = 2,
    tmp_root: Path | None = None,
) -> Iterator[dict[str, Any]]:
    """Zero-OOM per-court DuckDB streaming selector for staged High Court Parquet files."""
    if hot_hc_limit <= 0:
        return
    hc_root = Path(hc_staged_dir)
    raw_web_files, raw_mobile_files = _discover_hc_parquets(hc_root)
    web_files = _validate_parquet_files(raw_web_files)
    if not web_files:
        return
    mobile_files = _validate_parquet_files(raw_mobile_files)

    eff_mem = _resolve_duckdb_memory_limit(
        duckdb_memory_limit if duckdb_memory_limit is not None else memory_limit
    )
    eff_threads = max(1, int(threads if threads is not None else duckdb_threads))
    tmp_parent = Path(tmp_root) if tmp_root is not None else None
    if tmp_parent is not None:
        tmp_parent.mkdir(parents=True, exist_ok=True)

    # Group web_files and mobile_files by court partition
    part_web_by_court: dict[str, list[Path]] = defaultdict(list)
    unpart_web_files: list[Path] = []
    for p in web_files:
        cc = _extract_court_partition(p, hc_root)
        if cc:
            part_web_by_court[cc].append(p)
        else:
            unpart_web_files.append(p)

    mob_by_court: dict[str, list[Path]] = defaultdict(list)
    unpart_mob_files: list[Path] = []
    for p in mobile_files:
        cc = _extract_court_partition(p, hc_root)
        if cc:
            mob_by_court[cc].append(p)
        else:
            unpart_mob_files.append(p)

    def _build_court_expr(cols: dict[str, str]) -> str:
        if "court" in cols and "court_code" in cols:
            return (
                f"replace(coalesce(nullif(trim(CAST({cols['court']} AS VARCHAR)), ''), "
                f"nullif(trim(CAST({cols['court_code']} AS VARCHAR)), ''), 'HC'), '~', '_')"
            )
        if "court" in cols:
            return f"replace(coalesce(nullif(trim(CAST({cols['court']} AS VARCHAR)), ''), 'HC'), '~', '_')"
        if "court_code" in cols:
            return f"replace(coalesce(nullif(trim(CAST({cols['court_code']} AS VARCHAR)), ''), 'HC'), '~', '_')"
        return "'HC'"

    with tempfile.TemporaryDirectory(
        prefix="nyaya-lance-duckdb-",
        dir=str(tmp_parent) if tmp_parent is not None else None,
    ) as tmp_dir:
        db_file = Path(tmp_dir) / "hc_stream.duckdb"
        con = duckdb.connect(str(db_file))
        pending_state: list[tuple[str, str]] = []
        try:
            con.execute(f"SET memory_limit={_sql_lit(eff_mem)}")
            con.execute(f"SET threads={eff_threads}")
            con.execute(f"SET temp_directory={_sql_lit(tmp_dir)}")
            con.execute("SET preserve_insertion_order=false")

            unpart_by_court: dict[str, list[Path]] = defaultdict(list)
            if unpart_web_files:
                unpart_list = ", ".join(_sql_lit(str(p)) for p in unpart_web_files)
                con.execute(
                    f"CREATE OR REPLACE TEMP VIEW hc_unpart_scan AS "
                    f"SELECT * FROM read_parquet([{unpart_list}], union_by_name=true)"
                )
                u_cols = {
                    str(r[0]).lower(): _sql_ident(str(r[0]))
                    for r in con.execute("DESCRIBE SELECT * FROM hc_unpart_scan").fetchall()
                }
                u_court_expr = _build_court_expr(u_cols)
                for (c_val,) in con.execute(
                    f"SELECT DISTINCT {u_court_expr} FROM hc_unpart_scan"
                ).fetchall():
                    cc_str = str(c_val or "HC").strip().replace("~", "_") or "HC"
                    unpart_by_court[cc_str].extend(unpart_web_files)

            all_courts = sorted(set(part_web_by_court.keys()) | set(unpart_by_court.keys()))
            if not all_courts:
                return

            con.execute(
                """
                CREATE TABLE hc_candidates (
                    _court_norm VARCHAR,
                    _title VARCHAR,
                    _raw_text VARCHAR,
                    _cnr VARCHAR,
                    _pdf_link VARCHAR,
                    _raw_case_id VARCHAR,
                    _dedupe_id VARCHAR,
                    _order_key VARCHAR,
                    _year INTEGER,
                    _decision_date VARCHAR,
                    _is_rep INTEGER,
                    _bench_strength BIGINT,
                    _author_judge VARCHAR,
                    _judge VARCHAR,
                    _bench VARCHAR,
                    _disposal_nature VARCHAR,
                    _neutral_citation VARCHAR,
                    _air_citation VARCHAR,
                    _scc_citation VARCHAR,
                    _acts_cited_json VARCHAR,
                    _commercial_safe BOOLEAN,
                    _terms_status VARCHAR,
                    _license_spdx VARCHAR,
                    _source_id VARCHAR,
                    _source_url VARCHAR,
                    _court_rank BIGINT
                )
                """
            )

            def _populate_court_candidates(
                court_code: str,
                limit_n: int,
                *,
                min_rank: int = 1,
                cur_threads: int = eff_threads,
            ) -> int:
                c_part_files = part_web_by_court.get(court_code, [])
                c_unpart_files = unpart_by_court.get(court_code, [])
                c_mob_files = mob_by_court.get(court_code, []) or unpart_mob_files
                con.execute(f"SET threads={max(1, int(cur_threads))}")

                union_parts: list[str] = []
                if c_part_files:
                    p_list = ", ".join(_sql_lit(str(p)) for p in c_part_files)
                    union_parts.append(
                        f"SELECT * FROM read_parquet([{p_list}], union_by_name=true)"
                    )
                if c_unpart_files:
                    u_list = ", ".join(_sql_lit(str(p)) for p in c_unpart_files)
                    con.execute(
                        f"CREATE OR REPLACE TEMP VIEW hc_court_unpart AS "
                        f"SELECT * FROM read_parquet([{u_list}], union_by_name=true)"
                    )
                    cu_cols = {
                        str(r[0]).lower(): _sql_ident(str(r[0]))
                        for r in con.execute("DESCRIBE SELECT * FROM hc_court_unpart").fetchall()
                    }
                    cu_expr = _build_court_expr(cu_cols)
                    union_parts.append(
                        f"SELECT * FROM hc_court_unpart WHERE {cu_expr} = {_sql_lit(court_code)}"
                    )

                if not union_parts:
                    return 0
                rel_sql = (
                    union_parts[0]
                    if len(union_parts) == 1
                    else " UNION ALL BY NAME ".join(union_parts)
                )
                con.execute(f"CREATE OR REPLACE TEMP VIEW hc_court_raw AS {rel_sql}")
                desc_rows = con.execute("DESCRIBE SELECT * FROM hc_court_raw").fetchall()
                cols = {str(r[0]).lower(): _sql_ident(str(r[0])) for r in desc_rows}
                col_types = {str(r[0]).lower(): str(r[1]).upper() for r in desc_rows}

                def _str_col(name: str, default_sql: str = "''") -> str:
                    if name in cols:
                        return f"coalesce(trim(CAST({cols[name]} AS VARCHAR)), {default_sql})"
                    return default_sql

                court_expr = _build_court_expr(cols)
                title_expr = _str_col("title")
                if "text" in cols and "description" in cols:
                    raw_text_expr = (
                        f"coalesce(nullif(trim(CAST({cols['text']} AS VARCHAR)), ''), "
                        f"trim(CAST({cols['description']} AS VARCHAR)), '')"
                    )
                elif "text" in cols:
                    raw_text_expr = _str_col("text")
                elif "description" in cols:
                    raw_text_expr = _str_col("description")
                else:
                    raw_text_expr = "''"

                cnr_expr = f"upper({_str_col('cnr')})"
                pdf_link_expr = _str_col("pdf_link")
                case_id_col_expr = _str_col("case_id")
                year_expr = (
                    f"coalesce(try_cast({cols['year']} AS INTEGER), 2024)"
                    if "year" in cols
                    else "2024"
                )
                if "decision_date" in cols:
                    dd_str = f"trim(CAST({cols['decision_date']} AS VARCHAR))"
                    dd_norm_expr = (
                        f"coalesce("
                        f"strftime(try_strptime(substr({dd_str}, 1, 10), '%Y-%m-%d'), '%Y-%m-%d'), "
                        f"strftime(try_strptime(substr({dd_str}, 1, 10), '%d-%m-%Y'), '%Y-%m-%d'), "
                        f"strftime(try_strptime(substr({dd_str}, 1, 10), '%d/%m/%Y'), '%Y-%m-%d'), "
                        f"coalesce({dd_str}, ''))"
                    )
                else:
                    dd_norm_expr = "''"

                is_rep_expr = (
                    f"CASE WHEN coalesce(try_cast({cols['is_reportable']} AS BOOLEAN), TRUE) THEN 1 ELSE 0 END"
                    if "is_reportable" in cols
                    else "1"
                )
                bench_str_expr = (
                    f"coalesce(try_cast({cols['bench_strength']} AS BIGINT), 1)"
                    if "bench_strength" in cols
                    else "1"
                )
                comm_safe_expr = (
                    f"coalesce(try_cast({cols['commercial_safe']} AS BOOLEAN), TRUE)"
                    if "commercial_safe" in cols
                    else "TRUE"
                )
                has_text_expr = f"CASE WHEN trim({raw_text_expr}) != '' THEN 1 ELSE 0 END"
                dedupe_id_expr = (
                    f"CASE WHEN {cnr_expr} != '' THEN {cnr_expr} "
                    f"ELSE coalesce(nullif({case_id_col_expr}, ''), {title_expr} || '|' || {pdf_link_expr}) END"
                )
                order_key_expr = (
                    f"coalesce(nullif({_str_col('order_number')}, ''), nullif({pdf_link_expr}, ''), '1')"
                )

                judge_expr = _str_col("judge")
                author_judge_expr = (
                    f"coalesce(nullif({_str_col('author_judge')}, ''), {judge_expr})"
                    if "author_judge" in cols
                    else judge_expr
                )
                if "acts_cited" in cols:
                    ac_type = col_types.get("acts_cited", "")
                    if "[]" in ac_type or "LIST" in ac_type:
                        acts_cited_expr = (
                            f"coalesce(CAST(to_json(CAST({cols['acts_cited']} AS VARCHAR[])) AS VARCHAR), '[]')"
                        )
                    else:
                        acts_cited_expr = f"coalesce(CAST({cols['acts_cited']} AS VARCHAR), '')"
                else:
                    acts_cited_expr = "'[]'"

                where_clauses = [f"{title_expr} != ''"]
                if commercial_safe_only and "commercial_safe" in cols:
                    where_clauses.append(f"{comm_safe_expr} = TRUE")
                where_sql = " AND ".join(where_clauses)

                con.execute(
                    f"""
                    CREATE OR REPLACE TEMP TABLE hc_court_hot AS
                    WITH deduped AS (
                        SELECT
                            {court_expr} AS _court_norm,
                            {title_expr} AS _title,
                            {raw_text_expr} AS _raw_text,
                            {cnr_expr} AS _cnr,
                            {pdf_link_expr} AS _pdf_link,
                            {case_id_col_expr} AS _raw_case_id,
                            {dedupe_id_expr} AS _dedupe_id,
                            {order_key_expr} AS _order_key,
                            {year_expr} AS _year,
                            {dd_norm_expr} AS _decision_date,
                            {is_rep_expr} AS _is_rep,
                            {bench_str_expr} AS _bench_strength,
                            {has_text_expr} AS _has_text,
                            {author_judge_expr} AS _author_judge,
                            {judge_expr} AS _judge,
                            coalesce(nullif({_str_col('bench')}, ''), 'Principal') AS _bench,
                            {_str_col('disposal_nature')} AS _disposal_nature,
                            {_str_col('neutral_citation')} AS _neutral_citation,
                            {_str_col('air_citation')} AS _air_citation,
                            {_str_col('scc_citation')} AS _scc_citation,
                            {acts_cited_expr} AS _acts_cited_json,
                            {comm_safe_expr} AS _commercial_safe,
                            coalesce(nullif({_str_col('terms_status')}, ''), 'cleared') AS _terms_status,
                            coalesce(nullif({_str_col('license_spdx')}, ''), 'CC-BY-4.0') AS _license_spdx,
                            coalesce(nullif({_str_col('source_id')}, ''), 'dattam_hc_judgments') AS _source_id,
                            coalesce(nullif({_str_col('source_url')}, ''), 'https://indian-high-court-judgments.s3.ap-south-1.amazonaws.com') AS _source_url
                        FROM hc_court_raw
                        WHERE {where_sql}
                        QUALIFY row_number() OVER (
                            PARTITION BY _dedupe_id, _decision_date, _order_key
                            ORDER BY _has_text DESC, _year DESC
                        ) = 1
                    )
                    SELECT
                        *,
                        row_number() OVER () AS _court_rank
                    FROM (
                        SELECT * FROM deduped
                        ORDER BY _is_rep DESC, _bench_strength DESC, _has_text DESC,
                                 _year DESC, _decision_date DESC, _title ASC,
                                 _dedupe_id ASC, _order_key ASC
                        LIMIT {int(limit_n)}
                    )
                    """
                )

                mob_join_sql = ""
                mob_disp_expr = "h._disposal_nature"
                if c_mob_files:
                    mob_list = ", ".join(_sql_lit(str(p)) for p in c_mob_files)
                    con.execute(
                        f"CREATE OR REPLACE TEMP VIEW hc_court_mob AS "
                        f"SELECT * FROM read_parquet([{mob_list}], union_by_name=true)"
                    )
                    mob_cols = {
                        str(r[0]).lower(): _sql_ident(str(r[0]))
                        for r in con.execute("DESCRIBE SELECT * FROM hc_court_mob").fetchall()
                    }
                    if "cnr" in mob_cols and "disposal_nature" in mob_cols:
                        mob_cnr_col = mob_cols["cnr"]
                        mob_disp_col = mob_cols["disposal_nature"]
                        mob_join_sql = f"""
                        LEFT JOIN (
                            SELECT
                                upper(trim(CAST({mob_cnr_col} AS VARCHAR))) AS _mob_cnr,
                                max(nullif(trim(CAST({mob_disp_col} AS VARCHAR)), '')) AS _mob_disposal_nature
                            FROM hc_court_mob
                            WHERE {mob_cnr_col} IS NOT NULL
                              AND upper(trim(CAST({mob_cnr_col} AS VARCHAR))) IN (
                                  SELECT _cnr FROM hc_court_hot WHERE _cnr != ''
                              )
                            GROUP BY 1
                        ) m ON h._cnr != '' AND h._cnr = m._mob_cnr
                        """
                        mob_disp_expr = (
                            "coalesce(nullif(h._disposal_nature, ''), m._mob_disposal_nature, '')"
                        )

                con.execute(
                    f"""
                    INSERT INTO hc_candidates
                    SELECT
                        h._court_norm,
                        h._title,
                        h._raw_text,
                        h._cnr,
                        h._pdf_link,
                        h._raw_case_id,
                        h._dedupe_id,
                        h._order_key,
                        h._year,
                        h._decision_date,
                        h._is_rep,
                        h._bench_strength,
                        h._author_judge,
                        h._judge,
                        h._bench,
                        {mob_disp_expr} AS _disposal_nature,
                        h._neutral_citation,
                        h._air_citation,
                        h._scc_citation,
                        h._acts_cited_json,
                        h._commercial_safe,
                        h._terms_status,
                        h._license_spdx,
                        h._source_id,
                        h._source_url,
                        h._court_rank
                    FROM hc_court_hot h
                    {mob_join_sql}
                    WHERE h._court_rank >= {int(min_rank)}
                    """
                )
                cnt_row = con.execute(
                    f"SELECT count(*) FROM hc_court_hot WHERE _court_rank >= {int(min_rank)}"
                ).fetchone()
                con.execute("DROP TABLE IF EXISTS hc_court_hot")
                return int(cnt_row[0]) if cnt_row else 0

            def _run_court_with_oom_retry(
                court_code: str,
                limit_n: int,
                *,
                min_rank: int = 1,
            ) -> int:
                try:
                    return _populate_court_candidates(
                        court_code, limit_n, min_rank=min_rank, cur_threads=eff_threads
                    )
                except duckdb.OutOfMemoryException:
                    if eff_threads <= 1:
                        raise
                    log.warning(
                        "DuckDB OOM on court=%s with threads=%d; retrying with threads=1",
                        court_code,
                        eff_threads,
                    )
                    return _populate_court_candidates(
                        court_code, limit_n, min_rank=min_rank, cur_threads=1
                    )

            per_court_cap = math.ceil(hot_hc_limit / max(1, len(all_courts)))
            court_counts: dict[str, int] = {}
            for cc in all_courts:
                court_counts[cc] = _run_court_with_oom_retry(cc, per_court_cap, min_rank=1)

            total_collected = sum(court_counts.values())
            if total_collected < hot_hc_limit:
                saturated = [cc for cc, cnt in court_counts.items() if cnt >= per_court_cap]
                if saturated:
                    needed = hot_hc_limit - total_collected
                    extra_per_court = math.ceil(needed / len(saturated))
                    for cc in saturated:
                        _run_court_with_oom_retry(
                            cc,
                            per_court_cap + extra_per_court,
                            min_rank=per_court_cap + 1,
                        )

            cur = con.execute(
                f"""
                SELECT
                    _court_norm,
                    _title,
                    _raw_text,
                    _cnr,
                    _pdf_link,
                    _raw_case_id,
                    _dedupe_id,
                    _order_key,
                    _year,
                    _decision_date,
                    _is_rep,
                    _bench_strength,
                    _author_judge,
                    _judge,
                    _bench,
                    _disposal_nature,
                    _neutral_citation,
                    _air_citation,
                    _scc_citation,
                    _acts_cited_json,
                    _commercial_safe,
                    _terms_status,
                    _license_spdx,
                    _source_id,
                    _source_url
                FROM hc_candidates
                ORDER BY _court_rank ASC, _court_norm ASC
                LIMIT {int(hot_hc_limit)}
                """
            )

            seen_case_ids: set[str] = set()
            while True:
                rows = cur.fetchmany(10_000)
                if not rows:
                    break
                for (
                    c_code,
                    raw_title,
                    raw_text,
                    cnr_str,
                    pdf_link,
                    raw_case_id,
                    dedupe_id,
                    order_key,
                    yr_int,
                    dec_raw,
                    is_rep,
                    bench_strength,
                    author_judge,
                    judge,
                    bench,
                    disposal_nature,
                    neutral_citation,
                    air_citation,
                    scc_citation,
                    acts_cited_raw,
                    comm_safe,
                    terms_status,
                    license_spdx,
                    source_id,
                    source_url,
                ) in rows:
                    yr_val = _safe_int(yr_int, 2024)
                    # Upstream court/case identifiers are untrusted metadata:
                    # strip controls/BiDi/Tag characters before they are served.
                    c_code_str = normalize_identifier(str(c_code or "HC"), max_chars=64)
                    cnr_clean = str(cnr_str or "").strip().upper()
                    pdf_l = str(pdf_link or "").strip()
                    dec_iso = _normalize_hc_date_str(dec_raw) or ""
                    raw_title_str = str(raw_title or "").strip()
                    dedupe_str = str(dedupe_id or "").strip()
                    order_str = str(order_key or "").strip()

                    case_id = normalize_identifier(
                        str(raw_case_id or "").strip(), max_chars=256
                    )
                    if not case_id:
                        suffix = (
                            cnr_clean
                            or hashlib.sha1(f"{raw_title_str}:{pdf_l}".encode()).hexdigest()[:12]
                        )
                        case_id = normalize_identifier(
                            f"hc:{yr_val}:{c_code_str}:{suffix}", max_chars=256
                        )
                    if case_id in seen_case_ids:
                        digest = hashlib.sha1(
                            f"{c_code_str}|{dedupe_str}|{dec_iso}|{order_str}|{raw_title_str}".encode()
                        ).hexdigest()[:8]
                        case_id = normalize_identifier(f"{case_id}:{digest}", max_chars=256)
                    seen_case_ids.add(case_id)

                    clean_title = _meta(_clean_hc_title_light(raw_title_str))
                    if not _is_clean_hc_text(clean_title):
                        continue

                    desc_plain = _HTML_TAG_RE.sub(" ", str(raw_text or "")).strip()
                    if desc_plain and not _is_clean_hc_text(desc_plain):
                        desc_plain = ""

                    body_input = desc_plain or clean_title
                    row_meta = {
                        "case_id": case_id,
                        "title": clean_title,
                        "commercial_safe": bool(comm_safe),
                    }
                    norm = normalize_legal_record(body_input, doc_id=case_id, metadata=row_meta)
                    if norm.blocked_by_publication_ban or not norm.cleaned_text:
                        continue

                    acts_cited = [_meta(a, 128) for a in _safe_acts_cited(acts_cited_raw)]
                    bench_val = _safe_int(bench_strength, 1)
                    chunks = chunk_legal_text(norm.cleaned_text, doc_id=case_id)
                    for ch in chunks:
                        yield {
                            "chunk_id": f"{case_id}:{ch.chunk_index}",
                            "case_id": case_id,
                            "year": yr_val,
                            "decision_date": dec_iso,
                            "title": clean_title,
                            "neutral_citation": _meta(neutral_citation, 128),
                            "air_citation": _meta(air_citation, 128),
                            "scc_citation": _meta(scc_citation, 128),
                            "author_judge": _meta(author_judge or judge),
                            "bench_strength": bench_val,
                            "opinion_type": "majority",
                            "para_start": int(ch.para_start),
                            "para_end": int(ch.para_end),
                            "page_start": int(ch.page_start),
                            "page_end": int(ch.page_end),
                            "acts_cited": acts_cited,
                            "text": ch.text,
                            "commercial_safe": bool(comm_safe),
                            "terms_status": str(terms_status or "cleared"),
                            "license_spdx": str(license_spdx or "CC-BY-4.0"),
                            "source_id": str(source_id or "dattam_hc_judgments"),
                            "source_url": _meta(
                                source_url
                                or "https://indian-high-court-judgments.s3.ap-south-1.amazonaws.com",
                                2048,
                            ),
                            "text_sha256": ch.chunk_sha256,
                            "court_code": c_code_str,
                            "bench": _meta(bench or "Principal"),
                            "cnr": _meta(cnr_clean, 64),
                            "disposal_nature": _meta(disposal_nature, 256),
                            "is_reportable": bool(is_rep),
                        }
                    if state is not None:
                        pending_state.append((case_id, norm.text_sha256))
                        if len(pending_state) >= _STATE_COMMIT_BATCH:
                            _flush_state_batch(state, pending_state)
        finally:
            _flush_state_batch(state, pending_state)
            con.close()


def _iter_state_reg_records(
    bundle: IngestInputBundle,
    *,
    commercial_safe_only: bool,
) -> Iterator[dict[str, Any]]:
    for p in bundle.state_regulator_provisions:
        comm_safe = bool(p.get("commercial_safe", True))
        if commercial_safe_only and not comm_safe:
            continue
        doc_id = _safe_str(p, "doc_id")
        act_id = _safe_str(p, "act_id")
        short_name = _safe_str(p, "short_name")
        ref = _safe_str(p, "ref")
        if not doc_id or not act_id or not short_name or not ref:
            log.warning("Skipping state/regulator provision missing required keys: doc_id=%r", doc_id)
            continue
        norm = normalize_legal_record(str(p.get("text") or ""), doc_id=doc_id, metadata=p)
        if norm.blocked_by_publication_ban or not norm.cleaned_text:
            continue
        yield {
            "doc_id": doc_id,
            "act_id": act_id,
            "short_name": _meta(short_name, 128),
            "jurisdiction": str(p.get("jurisdiction") or "Central"),
            "category": str(p.get("category") or "state_act"),
            "kind": str(p.get("kind") or "section"),
            "ref": ref,
            "title": _meta(p.get("title")),
            "status": str(p.get("status") or "in_force"),
            "effective_date": str(p.get("effective_date") or ""),
            "text": norm.cleaned_text,
            "commercial_safe": comm_safe,
            "terms_status": str(p.get("terms_status") or "attribution_required"),
            "license_spdx": str(p.get("license_spdx") or "CC-BY-4.0"),
            "source_id": str(p.get("source_id") or "vaquill_state_legislation"),
            "source_url": _meta(
                p.get("source_url")
                or "https://oss-data-in.vaquill.ai/v2026.08.1/in_state_legislation.parquet",
                2048,
            ),
            "text_sha256": norm.text_sha256,
        }


def _iter_tribunal_records(
    rows: Iterable[Mapping[str, Any]],
    *,
    commercial_safe_only: bool,
    state: IngestState | None,
) -> Iterator[dict[str, Any]]:
    pending_state: list[tuple[str, str]] = []
    try:
        for j in rows:
            comm_safe = bool(j.get("commercial_safe", True))
            if commercial_safe_only and not comm_safe:
                continue
            case_id = _safe_str(j, "case_id")
            if not case_id:
                continue
            raw_text = str(j.get("text") or j.get("title") or "")
            norm = normalize_legal_record(raw_text, doc_id=case_id, metadata=j)
            if norm.blocked_by_publication_ban or not norm.cleaned_text:
                continue
            forum_code = str(j.get("forum_code") or j.get("court_code") or "NCLAT")
            acts_cited = [_meta(a, 128) for a in _safe_acts_cited(j.get("acts_cited"))]
            if not acts_cited and j.get("act"):
                acts_cited = [_meta(j["act"], 128)]

            year_val = _safe_int(j.get("year"), 2024)
            chunks = chunk_legal_text(norm.cleaned_text, doc_id=case_id)
            for ch in chunks:
                yield {
                    "chunk_id": f"{case_id}:{ch.chunk_index}",
                    "case_id": case_id,
                    "forum_code": forum_code,
                    "court_code": str(j.get("court_code") or forum_code),
                    "court_name": _meta(j.get("court_name") or forum_code, 256),
                    "bench": _meta(j.get("bench") or "Principal"),
                    "year": year_val,
                    "decision_date": str(j.get("decision_date") or ""),
                    "title": _meta(j.get("title")),
                    "neutral_citation": _meta(j.get("neutral_citation"), 128),
                    "author_judge": _meta(j.get("author_judge") or j.get("judge")),
                    "case_type": _meta(j.get("case_type"), 128),
                    "disposal_nature": _meta(j.get("disposal_nature"), 256),
                    "acts_cited": acts_cited,
                    "para_start": int(ch.para_start),
                    "para_end": int(ch.para_end),
                    "text": ch.text,
                    "commercial_safe": comm_safe,
                    "terms_status": str(
                        j.get("terms_status")
                        or ("cleared" if comm_safe else "non_commercial_only")
                    ),
                    "license_spdx": str(
                        j.get("license_spdx") or ("CC-BY-4.0" if comm_safe else "CC-BY-NC-4.0")
                    ),
                    "source_id": str(j.get("source_id") or "vaquill_tribunals"),
                    "source_url": _meta(j.get("source_url") or "https://oss-data-in.vaquill.ai", 2048),
                    "text_sha256": ch.chunk_sha256,
                }
            if state is not None:
                pending_state.append((case_id, norm.text_sha256))
                if len(pending_state) >= _STATE_COMMIT_BATCH:
                    _flush_state_batch(state, pending_state)
    finally:
        _flush_state_batch(state, pending_state)


def _iter_cad_records(
    rows: Iterable[Mapping[str, Any]],
    *,
    commercial_safe_only: bool,
    state: IngestState | None,
) -> Iterator[dict[str, Any]]:
    pending_state: list[tuple[str, str]] = []
    try:
        for d in rows:
            comm_safe = bool(d.get("commercial_safe", True))
            if commercial_safe_only and not comm_safe:
                continue
            debate_id = str(d.get("debate_id") or d.get("doc_id") or d.get("id") or "").strip()
            if not debate_id:
                continue
            raw_text = str(d.get("text") or d.get("title") or "")
            norm = normalize_legal_record(raw_text, doc_id=debate_id, metadata=d)
            if norm.blocked_by_publication_ban or not norm.cleaned_text:
                continue
            sitting_date = str(d.get("sitting_date") or d.get("date") or "")
            fallback_yr = int(sitting_date[:4]) if sitting_date[:4].isdigit() else 1948
            year = _safe_int(d.get("year"), fallback_yr)
            chunks = chunk_legal_text(norm.cleaned_text, doc_id=debate_id)
            for ch in chunks:
                yield {
                    "chunk_id": f"{debate_id}:{ch.chunk_index}",
                    "debate_id": debate_id,
                    "volume": _meta(d.get("volume"), 32),
                    "sitting_date": sitting_date,
                    "year": year,
                    "speaker": _meta(d.get("speaker"), 256),
                    "article_ref": _meta(
                        d.get("article_ref") or d.get("article") or d.get("ref"), 256
                    ),
                    "title": _meta(d.get("title")),
                    "text": ch.text,
                    "commercial_safe": comm_safe,
                    "terms_status": str(
                        d.get("terms_status")
                        or ("cleared" if comm_safe else "non_commercial_only")
                    ),
                    "license_spdx": str(
                        d.get("license_spdx") or ("IN-S52-1-q" if comm_safe else "CC-BY-NC-4.0")
                    ),
                    "source_id": str(d.get("source_id") or "cad_debates"),
                    "source_url": _meta(d.get("source_url") or "https://eparlib.nic.in", 2048),
                    "text_sha256": ch.chunk_sha256,
                }
            if state is not None:
                pending_state.append((debate_id, norm.text_sha256))
                if len(pending_state) >= _STATE_COMMIT_BATCH:
                    _flush_state_batch(state, pending_state)
    finally:
        _flush_state_batch(state, pending_state)


def _iter_core_provisions_records(
    bundle: IngestInputBundle,
    *,
    commercial_safe_only: bool,
) -> Iterator[dict[str, Any]]:
    for p in bundle.provisions:
        comm_safe = bool(p.get("commercial_safe", True))
        if commercial_safe_only and not comm_safe:
            continue
        doc_id = _safe_str(p, "doc_id")
        act_id = _safe_str(p, "act_id")
        ref = _safe_str(p, "ref")
        if not doc_id or not act_id or not ref:
            log.warning("Skipping core provision missing required keys: doc_id=%r", doc_id)
            continue
        norm = normalize_legal_record(str(p.get("text") or p.get("title") or ""), doc_id=doc_id, metadata=p)
        if norm.blocked_by_publication_ban or not norm.cleaned_text:
            continue
        short_name = _meta(p.get("short_name") or p.get("act_short") or act_id, 128)
        category = str(
            p.get("category")
            or ("constitution" if short_name.lower() == "constitution" else "central_act")
        )
        yield {
            "doc_id": doc_id,
            "act_id": act_id,
            "short_name": short_name,
            "jurisdiction": str(p.get("jurisdiction") or "Central"),
            "category": category,
            "kind": str(p.get("kind") or "section"),
            "ref": ref,
            "title": _meta(p.get("title")),
            "status": str(p.get("status") or "in_force"),
            "effective_date": str(p.get("effective_date") or p.get("commencement_date") or ""),
            "text": norm.cleaned_text,
            "commercial_safe": comm_safe,
            "terms_status": str(p.get("terms_status") or "cleared"),
            "license_spdx": str(p.get("license_spdx") or "CC-BY-4.0"),
            "source_id": str(p.get("source_id") or "vaquill_central_legislation"),
            "source_url": _meta(
                p.get("source_url")
                or "https://oss-data-in.vaquill.ai/v2026.08.1/in_central_legislation.parquet",
                2048,
            ),
            "text_sha256": norm.text_sha256,
        }


def _swap_dir_atomic(staging_dir: Path, target_dir: Path) -> None:
    if not target_dir.exists():
        staging_dir.replace(target_dir)
        return
    backup_dir = target_dir.with_name(f"{target_dir.name}.old.{os.getpid()}")
    shutil.rmtree(backup_dir, ignore_errors=True)
    target_dir.replace(backup_dir)
    try:
        staging_dir.replace(target_dir)
    except Exception:
        if not target_dir.exists() and backup_dir.exists():
            backup_dir.replace(target_dir)
        raise
    shutil.rmtree(backup_dir, ignore_errors=True)


def build_lance_fts_tables(
    lance_dir: Path | str,
    *,
    input_data: IngestInputBundle | None = None,
    state: IngestState | None = None,
    commercial_safe_only: bool = False,
    hot_hc_limit: int = 500_000,
    batch_size: int = 10_000,
    tribunal_rows: Iterable[Mapping[str, Any]] | None = None,
    cad_debates: Iterable[Mapping[str, Any]] | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    compute_embeddings: bool = False,
    vector_dtype: Literal["float16", "float32"] = "float16",
    hc_staged_dir: Path | str | None = None,
    duckdb_memory_limit: str | None = None,
    duckdb_threads: int = 2,
    tables: set[str] | None = None,
    tmp_root: Path | None = None,
) -> dict[str, int]:
    """Build the canonical LanceDB tables (SC, HC, State/Regulators, Core Provisions, Tribunals,
    CAD Debates) atomically via a staging directory with native Rust FTS indexes and optional vectors.
    """
    if vector_dtype not in ("float16", "float32"):
        raise ValueError(f"Unsupported vector_dtype {vector_dtype!r}; expected 'float16' or 'float32'.")

    bundle = input_data or create_mini_ingest_input()
    out_dir = Path(lance_dir)
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = out_dir.with_name(f"{out_dir.name}.staging")
    shutil.rmtree(staging_dir, ignore_errors=True)
    staging_dir.mkdir(parents=True, exist_ok=True)

    eff_embedder = embedding_provider
    if eff_embedder is None and compute_embeddings:
        fe = FastEmbedEmbeddingProvider()
        eff_embedder = fe if fe.is_available() else HashedNgramEmbeddingProvider()

    eff_tribunals = bundle.tribunal_rows if tribunal_rows is None else tribunal_rows
    eff_cad = (
        (getattr(bundle, "cad_debates", None) or getattr(bundle, "cad_debate_rows", None) or ())
        if cad_debates is None
        else cad_debates
    )

    all_table_names = (
        SC_CHUNKS_TABLE,
        HC_HOT_CHUNKS_TABLE,
        STATE_ACTS_REGULATORS_TABLE,
        CORE_PROVISIONS_TABLE,
        TRIBUNAL_CHUNKS_TABLE,
        CAD_DEBATES_TABLE,
    )
    selected_tables = set(all_table_names) if tables is None else set(tables)
    eff_mem = _resolve_duckdb_memory_limit(duckdb_memory_limit)
    results: dict[str, int] = {}

    try:
        db = lancedb.connect(str(staging_dir))

        def _build_one(
            conn: Any,
            tbl_name: str,
            iterator: Iterable[dict[str, Any]],
            schema: pa.Schema,
        ) -> None:
            if tbl_name not in selected_tables:
                return
            results[tbl_name] = _write_lance_table_batched(
                conn,
                tbl_name,
                iterator,
                schema,
                batch_size=batch_size,
                embedding_provider=eff_embedder,
                vector_dtype=vector_dtype,
            )
            gc.collect()
            pa.default_memory_pool().release_unused()

        _build_one(
            db,
            SC_CHUNKS_TABLE,
            _iter_sc_records(bundle, commercial_safe_only=commercial_safe_only, state=state),
            _SC_CHUNKS_SCHEMA,
        )
        if HC_HOT_CHUNKS_TABLE in selected_tables:
            hc_records_iter = (
                _iter_hc_records_streaming(
                    hc_staged_dir,
                    commercial_safe_only=commercial_safe_only,
                    hot_hc_limit=hot_hc_limit,
                    state=state,
                    duckdb_memory_limit=eff_mem,
                    duckdb_threads=duckdb_threads,
                    tmp_root=tmp_root,
                )
                if hc_staged_dir is not None
                else _iter_hc_records(
                    bundle,
                    commercial_safe_only=commercial_safe_only,
                    hot_hc_limit=hot_hc_limit,
                    state=state,
                )
            )
            _build_one(db, HC_HOT_CHUNKS_TABLE, hc_records_iter, _HC_HOT_CHUNKS_SCHEMA)
        _build_one(
            db,
            STATE_ACTS_REGULATORS_TABLE,
            _iter_state_reg_records(bundle, commercial_safe_only=commercial_safe_only),
            _STATE_ACTS_REGULATORS_SCHEMA,
        )
        _build_one(
            db,
            CORE_PROVISIONS_TABLE,
            _iter_core_provisions_records(bundle, commercial_safe_only=commercial_safe_only),
            _CORE_PROVISIONS_SCHEMA,
        )
        _build_one(
            db,
            TRIBUNAL_CHUNKS_TABLE,
            _iter_tribunal_records(
                eff_tribunals,
                commercial_safe_only=commercial_safe_only,
                state=state,
            ),
            _TRIBUNAL_CHUNKS_SCHEMA,
        )
        _build_one(
            db,
            CAD_DEBATES_TABLE,
            _iter_cad_records(
                eff_cad,
                commercial_safe_only=commercial_safe_only,
                state=state,
            ),
            _CAD_DEBATES_SCHEMA,
        )

        # Release db handle before swapping directories (important on Windows)
        del db
        gc.collect()

        if tables is None:
            _swap_dir_atomic(staging_dir, out_dir)
        else:
            out_dir.mkdir(parents=True, exist_ok=True)
            for tbl_name in results:
                src_tbl = staging_dir / f"{tbl_name}.lance"
                dst_tbl = out_dir / f"{tbl_name}.lance"
                if src_tbl.exists():
                    _swap_dir_atomic(src_tbl, dst_tbl)
            shutil.rmtree(staging_dir, ignore_errors=True)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return results
