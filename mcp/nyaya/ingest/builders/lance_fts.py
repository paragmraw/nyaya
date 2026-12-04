"""LanceDB native Rust BM25 FTS + optional vector table builder for SC, HC, State/Regulators, Tribunals, and CAD Debates."""

from __future__ import annotations

import hashlib
import re
import tempfile
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

import duckdb
import lancedb
import pyarrow as pa

from ...retrieval.hybrid import (
    EmbeddingProvider,
    FastEmbedEmbeddingProvider,
    HashedNgramEmbeddingProvider,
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
from ..extract.normalize import normalize_legal_record
from ..state import IngestState, dedupe_and_merge_hc_rows
from .sqlite_core import IngestInputBundle, create_mini_ingest_input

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
    r"\b(?:SCC\s+Online|Manupatra|AIR\s+Headnote)\b",
    re.IGNORECASE,
)


def _sql_lit(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def _sql_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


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

    if total > 0:
        tbl.create_fts_index("text", replace=True, with_position=True)
    return total


def _iter_sc_records(
    bundle: IngestInputBundle,
    *,
    commercial_safe_only: bool,
    state: IngestState | None,
) -> Iterator[dict[str, Any]]:
    sc_inputs = [*bundle.sc_judgments, *bundle.ildc_rows]
    for j in sc_inputs:
        comm_safe = bool(j.get("commercial_safe", True))
        if commercial_safe_only and not comm_safe:
            continue
        case_id = str(j["case_id"])
        raw_text = str(j.get("text") or j.get("title") or "")
        norm = normalize_legal_record(raw_text, doc_id=case_id, metadata=j)
        if norm.blocked_by_publication_ban or not norm.cleaned_text:
            continue

        chunks = chunk_legal_text(norm.cleaned_text, doc_id=case_id)
        for ch in chunks:
            yield {
                "chunk_id": f"{case_id}:{ch.chunk_index}",
                "case_id": case_id,
                "year": int(j.get("year") or 2020),
                "decision_date": str(j.get("decision_date") or ""),
                "title": str(j.get("title") or ""),
                "neutral_citation": str(j.get("neutral_citation") or ""),
                "air_citation": str(j.get("air_citation") or ""),
                "scc_citation": str(j.get("scc_citation") or ""),
                "author_judge": str(j.get("author_judge") or j.get("judge") or ""),
                "bench_strength": int(j.get("bench_strength") or 1),
                "opinion_type": "majority",
                "para_start": int(ch.para_start),
                "para_end": int(ch.para_end),
                "page_start": int(ch.page_start),
                "page_end": int(ch.page_end),
                "acts_cited": [str(a) for a in (j.get("acts_cited") or [])],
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
                "source_url": str(
                    j.get("source_url")
                    or "https://indian-supreme-court-judgments.s3.ap-south-1.amazonaws.com"
                ),
                "text_sha256": ch.chunk_sha256,
            }
        if state is not None:
            state.mark_doc_indexed(case_id, norm.text_sha256)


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
                    int(r.get("bench_strength") or 0),
                    1 if str(r.get("text") or "").strip() else 0,
                    int(r.get("year") or 0),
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

    for j in merged_hc:
        comm_safe = bool(j.get("commercial_safe", True))
        if commercial_safe_only and not comm_safe:
            continue
        case_id = str(j["case_id"])
        raw_text = str(j.get("text") or j.get("title") or "")
        norm = normalize_legal_record(raw_text, doc_id=case_id, metadata=j)
        if norm.blocked_by_publication_ban or not norm.cleaned_text:
            continue
        chunks = chunk_legal_text(norm.cleaned_text, doc_id=case_id)
        for ch in chunks:
            yield {
                "chunk_id": f"{case_id}:{ch.chunk_index}",
                "case_id": case_id,
                "year": int(j.get("year") or 2024),
                "decision_date": str(j.get("decision_date") or ""),
                "title": str(j.get("title") or ""),
                "neutral_citation": str(j.get("neutral_citation") or ""),
                "air_citation": str(j.get("air_citation") or ""),
                "scc_citation": str(j.get("scc_citation") or ""),
                "author_judge": str(j.get("author_judge") or j.get("judge") or ""),
                "bench_strength": int(j.get("bench_strength") or 1),
                "opinion_type": "majority",
                "para_start": int(ch.para_start),
                "para_end": int(ch.para_end),
                "page_start": int(ch.page_start),
                "page_end": int(ch.page_end),
                "acts_cited": [str(a) for a in (j.get("acts_cited") or [])],
                "text": ch.text,
                "commercial_safe": comm_safe,
                "terms_status": str(j.get("terms_status") or "cleared"),
                "license_spdx": str(j.get("license_spdx") or "CC-BY-4.0"),
                "source_id": str(j.get("source_id") or "dattam_hc_judgments"),
                "source_url": str(
                    j.get("source_url")
                    or "https://indian-high-court-judgments.s3.ap-south-1.amazonaws.com"
                ),
                "text_sha256": ch.chunk_sha256,
                "court_code": str(j.get("court_code") or "7_26"),
                "bench": str(j.get("bench") or "Principal"),
                "cnr": str(j.get("cnr") or ""),
                "disposal_nature": str(j.get("disposal_nature") or ""),
                "is_reportable": bool(j.get("is_reportable", True)),
            }
        if state is not None:
            state.mark_doc_indexed(case_id, norm.text_sha256)


def _iter_hc_records_streaming(
    hc_staged_dir: Path | str,
    *,
    commercial_safe_only: bool,
    hot_hc_limit: int,
    state: IngestState | None,
    memory_limit: str = "512MB",
    threads: int = 2,
) -> Iterator[dict[str, Any]]:
    """Zero-OOM DuckDB streaming selector for staged High Court Parquet files."""
    if hot_hc_limit <= 0:
        return
    hc_root = Path(hc_staged_dir)
    web_files, mobile_files = _discover_hc_parquets(hc_root)
    if not web_files:
        return

    with tempfile.TemporaryDirectory(prefix="nyaya-lance-duckdb-") as tmp_dir:
        con = duckdb.connect(":memory:")
        try:
            con.execute(f"SET memory_limit={_sql_lit(memory_limit)}")
            con.execute(f"SET threads={max(1, int(threads))}")
            con.execute(f"SET temp_directory={_sql_lit(tmp_dir)}")
            con.execute("SET preserve_insertion_order=false")

            web_list = ", ".join(_sql_lit(str(p)) for p in web_files)
            con.execute(
                f"CREATE OR REPLACE TEMP VIEW hc_web_raw AS "
                f"SELECT * FROM read_parquet([{web_list}], union_by_name=true)"
            )
            desc_rows = con.execute("DESCRIBE SELECT * FROM hc_web_raw").fetchall()
            cols = {str(r[0]).lower(): _sql_ident(str(r[0])) for r in desc_rows}

            def _str_col(name: str, default_sql: str = "''") -> str:
                if name in cols:
                    return f"coalesce(trim(CAST({cols[name]} AS VARCHAR)), {default_sql})"
                return default_sql

            if "court" in cols and "court_code" in cols:
                court_expr = (
                    f"replace(coalesce(nullif(trim(CAST({cols['court']} AS VARCHAR)), ''), "
                    f"nullif(trim(CAST({cols['court_code']} AS VARCHAR)), ''), 'HC'), '~', '_')"
                )
            elif "court" in cols:
                court_expr = f"replace(coalesce(nullif(trim(CAST({cols['court']} AS VARCHAR)), ''), 'HC'), '~', '_')"
            elif "court_code" in cols:
                court_expr = f"replace(coalesce(nullif(trim(CAST({cols['court_code']} AS VARCHAR)), ''), 'HC'), '~', '_')"
            else:
                court_expr = "'HC'"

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
            acts_cited_expr = (
                f"CAST({cols['acts_cited']} AS VARCHAR[])"
                if "acts_cited" in cols
                else "CAST([] AS VARCHAR[])"
            )

            where_clauses = [f"{title_expr} != ''"]
            if commercial_safe_only and "commercial_safe" in cols:
                where_clauses.append(f"{comm_safe_expr} = TRUE")
            where_sql = " AND ".join(where_clauses)

            con.execute(
                f"""
                CREATE OR REPLACE TEMP TABLE hc_hot AS
                WITH deduped AS (
                    SELECT
                        {court_expr} AS _court_norm,
                        {title_expr} AS _title,
                        {raw_text_expr} AS _raw_text,
                        {cnr_expr} AS _cnr,
                        {pdf_link_expr} AS _pdf_link,
                        {case_id_col_expr} AS _raw_case_id,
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
                        {acts_cited_expr} AS _acts_cited,
                        {comm_safe_expr} AS _commercial_safe,
                        coalesce(nullif({_str_col('terms_status')}, ''), 'cleared') AS _terms_status,
                        coalesce(nullif({_str_col('license_spdx')}, ''), 'CC-BY-4.0') AS _license_spdx,
                        coalesce(nullif({_str_col('source_id')}, ''), 'dattam_hc_judgments') AS _source_id,
                        coalesce(nullif({_str_col('source_url')}, ''), 'https://indian-high-court-judgments.s3.ap-south-1.amazonaws.com') AS _source_url
                    FROM hc_web_raw
                    WHERE {where_sql}
                    QUALIFY row_number() OVER (
                        PARTITION BY {court_expr}, {dedupe_id_expr}, {dd_norm_expr}, {order_key_expr}
                        ORDER BY {has_text_expr} DESC, {year_expr} DESC
                    ) = 1
                ),
                ranked AS (
                    SELECT
                        *,
                        row_number() OVER (
                            PARTITION BY _court_norm
                            ORDER BY _is_rep DESC, _bench_strength DESC, _has_text DESC,
                                     _year DESC, _decision_date DESC, _title ASC
                        ) AS _court_rank
                    FROM deduped
                )
                SELECT * FROM ranked
                ORDER BY _court_rank ASC, _court_norm ASC
                LIMIT {int(hot_hc_limit)}
                """
            )

            mob_join_sql = ""
            mob_disp_expr = "h._disposal_nature"
            if mobile_files:
                mob_list = ", ".join(_sql_lit(str(p)) for p in mobile_files)
                con.execute(
                    f"CREATE OR REPLACE TEMP VIEW hc_mob_raw AS "
                    f"SELECT * FROM read_parquet([{mob_list}], union_by_name=true)"
                )
                mob_cols = {
                    str(r[0]).lower(): _sql_ident(str(r[0]))
                    for r in con.execute("DESCRIBE SELECT * FROM hc_mob_raw").fetchall()
                }
                if "cnr" in mob_cols and "disposal_nature" in mob_cols:
                    mob_cnr_col = mob_cols["cnr"]
                    mob_disp_col = mob_cols["disposal_nature"]
                    mob_join_sql = f"""
                    LEFT JOIN (
                        SELECT
                            upper(trim(CAST({mob_cnr_col} AS VARCHAR))) AS _mob_cnr,
                            max(nullif(trim(CAST({mob_disp_col} AS VARCHAR)), '')) AS _mob_disposal_nature
                        FROM hc_mob_raw
                        WHERE {mob_cnr_col} IS NOT NULL
                          AND upper(trim(CAST({mob_cnr_col} AS VARCHAR))) IN (
                              SELECT _cnr FROM hc_hot WHERE _cnr != ''
                          )
                        GROUP BY 1
                    ) m ON h._cnr != '' AND h._cnr = m._mob_cnr
                    """
                    mob_disp_expr = "coalesce(nullif(h._disposal_nature, ''), m._mob_disposal_nature, '')"

            cur = con.execute(
                f"""
                SELECT
                    h._court_norm,
                    h._title,
                    h._raw_text,
                    h._cnr,
                    h._pdf_link,
                    h._raw_case_id,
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
                    h._acts_cited,
                    h._commercial_safe,
                    h._terms_status,
                    h._license_spdx,
                    h._source_id,
                    h._source_url
                FROM hc_hot h
                {mob_join_sql}
                ORDER BY h._court_rank ASC, h._court_norm ASC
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
                    acts_cited,
                    comm_safe,
                    terms_status,
                    license_spdx,
                    source_id,
                    source_url,
                ) in rows:
                    yr_val = int(yr_int) if yr_int is not None else 2024
                    c_code_str = str(c_code or "HC")
                    cnr_clean = str(cnr_str or "").strip().upper()
                    pdf_l = str(pdf_link or "").strip()
                    dec_iso = _normalize_hc_date_str(dec_raw) or ""

                    case_id = str(raw_case_id or "").strip()
                    if not case_id:
                        suffix = (
                            cnr_clean
                            or hashlib.sha1(f"{raw_title}:{pdf_l}".encode()).hexdigest()[:12]
                        )
                        case_id = f"hc:{yr_val}:{c_code_str}:{suffix}"
                    if case_id in seen_case_ids:
                        digest = hashlib.sha1(
                            f"{pdf_l}:{dec_iso}:{len(seen_case_ids)}".encode()
                        ).hexdigest()[:6]
                        case_id = f"{case_id}:{digest}"
                    seen_case_ids.add(case_id)

                    title_norm = normalize_legal_record(str(raw_title or ""), doc_id=case_id)
                    if (
                        title_norm.blocked_by_publication_ban
                        or not _is_clean_hc_text(title_norm.cleaned_text)
                    ):
                        continue

                    desc_plain = _HTML_TAG_RE.sub(" ", str(raw_text or "")).strip()
                    clean_desc = ""
                    if desc_plain:
                        desc_norm = normalize_legal_record(desc_plain, doc_id=case_id)
                        if (
                            not desc_norm.blocked_by_publication_ban
                            and _is_clean_hc_text(desc_norm.cleaned_text)
                        ):
                            clean_desc = desc_norm.cleaned_text

                    body_input = clean_desc or title_norm.cleaned_text
                    row_meta = {
                        "case_id": case_id,
                        "title": title_norm.cleaned_text,
                        "commercial_safe": bool(comm_safe),
                    }
                    norm = normalize_legal_record(body_input, doc_id=case_id, metadata=row_meta)
                    if norm.blocked_by_publication_ban or not norm.cleaned_text:
                        continue

                    chunks = chunk_legal_text(norm.cleaned_text, doc_id=case_id)
                    for ch in chunks:
                        yield {
                            "chunk_id": f"{case_id}:{ch.chunk_index}",
                            "case_id": case_id,
                            "year": yr_val,
                            "decision_date": dec_iso,
                            "title": title_norm.cleaned_text,
                            "neutral_citation": str(neutral_citation or ""),
                            "air_citation": str(air_citation or ""),
                            "scc_citation": str(scc_citation or ""),
                            "author_judge": str(author_judge or judge or ""),
                            "bench_strength": int(bench_strength or 1),
                            "opinion_type": "majority",
                            "para_start": int(ch.para_start),
                            "para_end": int(ch.para_end),
                            "page_start": int(ch.page_start),
                            "page_end": int(ch.page_end),
                            "acts_cited": [str(a) for a in (acts_cited or [])],
                            "text": ch.text,
                            "commercial_safe": bool(comm_safe),
                            "terms_status": str(terms_status or "cleared"),
                            "license_spdx": str(license_spdx or "CC-BY-4.0"),
                            "source_id": str(source_id or "dattam_hc_judgments"),
                            "source_url": str(
                                source_url
                                or "https://indian-high-court-judgments.s3.ap-south-1.amazonaws.com"
                            ),
                            "text_sha256": ch.chunk_sha256,
                            "court_code": c_code_str,
                            "bench": str(bench or "Principal"),
                            "cnr": cnr_clean,
                            "disposal_nature": str(disposal_nature or ""),
                            "is_reportable": bool(is_rep),
                        }
                    if state is not None:
                        state.mark_doc_indexed(case_id, norm.text_sha256)
        finally:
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
        doc_id = str(p["doc_id"])
        norm = normalize_legal_record(str(p.get("text") or ""), doc_id=doc_id, metadata=p)
        if norm.blocked_by_publication_ban or not norm.cleaned_text:
            continue
        yield {
            "doc_id": doc_id,
            "act_id": str(p["act_id"]),
            "short_name": str(p["short_name"]),
            "jurisdiction": str(p.get("jurisdiction") or "Central"),
            "category": str(p.get("category") or "state_act"),
            "kind": str(p.get("kind") or "section"),
            "ref": str(p["ref"]),
            "title": str(p.get("title") or ""),
            "status": str(p.get("status") or "in_force"),
            "effective_date": str(p.get("effective_date") or ""),
            "text": norm.cleaned_text,
            "commercial_safe": comm_safe,
            "terms_status": str(p.get("terms_status") or "attribution_required"),
            "license_spdx": str(p.get("license_spdx") or "CC-BY-4.0"),
            "source_id": str(p.get("source_id") or "vaquill_state_legislation"),
            "source_url": str(
                p.get("source_url")
                or "https://oss-data-in.vaquill.ai/v2026.08.1/in_state_legislation.parquet"
            ),
            "text_sha256": norm.text_sha256,
        }


def _iter_tribunal_records(
    rows: Iterable[Mapping[str, Any]],
    *,
    commercial_safe_only: bool,
    state: IngestState | None,
) -> Iterator[dict[str, Any]]:
    for j in rows:
        comm_safe = bool(j.get("commercial_safe", True))
        if commercial_safe_only and not comm_safe:
            continue
        case_id = str(j.get("case_id") or "").strip()
        if not case_id:
            continue
        raw_text = str(j.get("text") or j.get("title") or "")
        norm = normalize_legal_record(raw_text, doc_id=case_id, metadata=j)
        if norm.blocked_by_publication_ban or not norm.cleaned_text:
            continue
        forum_code = str(j.get("forum_code") or j.get("court_code") or "NCLAT")
        acts_raw = j.get("acts_cited")
        if isinstance(acts_raw, (list, tuple)):
            acts_cited = [str(a) for a in acts_raw]
        elif j.get("act"):
            acts_cited = [str(j["act"])]
        else:
            acts_cited = []

        chunks = chunk_legal_text(norm.cleaned_text, doc_id=case_id)
        for ch in chunks:
            yield {
                "chunk_id": f"{case_id}:{ch.chunk_index}",
                "case_id": case_id,
                "forum_code": forum_code,
                "court_code": str(j.get("court_code") or forum_code),
                "court_name": str(j.get("court_name") or forum_code),
                "bench": str(j.get("bench") or "Principal"),
                "year": int(j.get("year") or 2024),
                "decision_date": str(j.get("decision_date") or ""),
                "title": str(j.get("title") or ""),
                "neutral_citation": str(j.get("neutral_citation") or ""),
                "author_judge": str(j.get("author_judge") or j.get("judge") or ""),
                "case_type": str(j.get("case_type") or ""),
                "disposal_nature": str(j.get("disposal_nature") or ""),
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
                "source_url": str(j.get("source_url") or "https://oss-data-in.vaquill.ai"),
                "text_sha256": ch.chunk_sha256,
            }
        if state is not None:
            state.mark_doc_indexed(case_id, norm.text_sha256)


def _iter_cad_records(
    rows: Iterable[Mapping[str, Any]],
    *,
    commercial_safe_only: bool,
    state: IngestState | None,
) -> Iterator[dict[str, Any]]:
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
        yr_raw = d.get("year")
        year = (
            int(yr_raw)
            if yr_raw is not None
            else (int(sitting_date[:4]) if sitting_date[:4].isdigit() else 1948)
        )
        chunks = chunk_legal_text(norm.cleaned_text, doc_id=debate_id)
        for ch in chunks:
            yield {
                "chunk_id": f"{debate_id}:{ch.chunk_index}",
                "debate_id": debate_id,
                "volume": str(d.get("volume") or ""),
                "sitting_date": sitting_date,
                "year": year,
                "speaker": str(d.get("speaker") or ""),
                "article_ref": str(d.get("article_ref") or d.get("article") or d.get("ref") or ""),
                "title": str(d.get("title") or ""),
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
                "source_url": str(d.get("source_url") or "https://eparlib.nic.in"),
                "text_sha256": ch.chunk_sha256,
            }
        if state is not None:
            state.mark_doc_indexed(debate_id, norm.text_sha256)


def _iter_core_provisions_records(
    bundle: IngestInputBundle,
    *,
    commercial_safe_only: bool,
) -> Iterator[dict[str, Any]]:
    for p in bundle.provisions:
        comm_safe = bool(p.get("commercial_safe", True))
        if commercial_safe_only and not comm_safe:
            continue
        doc_id = str(p["doc_id"])
        norm = normalize_legal_record(str(p.get("text") or p.get("title") or ""), doc_id=doc_id, metadata=p)
        if norm.blocked_by_publication_ban or not norm.cleaned_text:
            continue
        short_name = str(p.get("short_name") or p.get("act_short") or p.get("act_id") or "")
        category = str(
            p.get("category")
            or ("constitution" if short_name.lower() == "constitution" else "central_act")
        )
        yield {
            "doc_id": doc_id,
            "act_id": str(p["act_id"]),
            "short_name": short_name,
            "jurisdiction": str(p.get("jurisdiction") or "Central"),
            "category": category,
            "kind": str(p.get("kind") or "section"),
            "ref": str(p["ref"]),
            "title": str(p.get("title") or ""),
            "status": str(p.get("status") or "in_force"),
            "effective_date": str(p.get("effective_date") or p.get("commencement_date") or ""),
            "text": norm.cleaned_text,
            "commercial_safe": comm_safe,
            "terms_status": str(p.get("terms_status") or "cleared"),
            "license_spdx": str(p.get("license_spdx") or "CC-BY-4.0"),
            "source_id": str(p.get("source_id") or "vaquill_central_legislation"),
            "source_url": str(
                p.get("source_url")
                or "https://oss-data-in.vaquill.ai/v2026.08.1/in_central_legislation.parquet"
            ),
            "text_sha256": norm.text_sha256,
        }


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
) -> dict[str, int]:
    """Build the 6 canonical LanceDB tables (SC, HC, State/Regulators, Core Provisions, Tribunals,
    CAD Debates) with native Rust FTS indexes (``with_position=True``) and optional float16/float32 vectors.
    """
    if vector_dtype not in ("float16", "float32"):
        raise ValueError(f"Unsupported vector_dtype {vector_dtype!r}; expected 'float16' or 'float32'.")

    bundle = input_data or create_mini_ingest_input()
    out_dir = Path(lance_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    db = lancedb.connect(str(out_dir))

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

    sc_count = _write_lance_table_batched(
        db,
        SC_CHUNKS_TABLE,
        _iter_sc_records(bundle, commercial_safe_only=commercial_safe_only, state=state),
        _SC_CHUNKS_SCHEMA,
        batch_size=batch_size,
        embedding_provider=eff_embedder,
        vector_dtype=vector_dtype,
    )
    hc_records_iter = (
        _iter_hc_records_streaming(
            hc_staged_dir,
            commercial_safe_only=commercial_safe_only,
            hot_hc_limit=hot_hc_limit,
            state=state,
        )
        if hc_staged_dir is not None
        else _iter_hc_records(
            bundle,
            commercial_safe_only=commercial_safe_only,
            hot_hc_limit=hot_hc_limit,
            state=state,
        )
    )
    hc_count = _write_lance_table_batched(
        db,
        HC_HOT_CHUNKS_TABLE,
        hc_records_iter,
        _HC_HOT_CHUNKS_SCHEMA,
        batch_size=batch_size,
        embedding_provider=eff_embedder,
        vector_dtype=vector_dtype,
    )
    sr_count = _write_lance_table_batched(
        db,
        STATE_ACTS_REGULATORS_TABLE,
        _iter_state_reg_records(bundle, commercial_safe_only=commercial_safe_only),
        _STATE_ACTS_REGULATORS_SCHEMA,
        batch_size=batch_size,
        embedding_provider=eff_embedder,
        vector_dtype=vector_dtype,
    )
    core_count = _write_lance_table_batched(
        db,
        CORE_PROVISIONS_TABLE,
        _iter_core_provisions_records(bundle, commercial_safe_only=commercial_safe_only),
        _CORE_PROVISIONS_SCHEMA,
        batch_size=batch_size,
        embedding_provider=eff_embedder,
        vector_dtype=vector_dtype,
    )
    trib_count = _write_lance_table_batched(
        db,
        TRIBUNAL_CHUNKS_TABLE,
        _iter_tribunal_records(
            eff_tribunals,
            commercial_safe_only=commercial_safe_only,
            state=state,
        ),
        _TRIBUNAL_CHUNKS_SCHEMA,
        batch_size=batch_size,
        embedding_provider=eff_embedder,
        vector_dtype=vector_dtype,
    )
    cad_count = _write_lance_table_batched(
        db,
        CAD_DEBATES_TABLE,
        _iter_cad_records(
            eff_cad,
            commercial_safe_only=commercial_safe_only,
            state=state,
        ),
        _CAD_DEBATES_SCHEMA,
        batch_size=batch_size,
        embedding_provider=eff_embedder,
        vector_dtype=vector_dtype,
    )

    return {
        SC_CHUNKS_TABLE: sc_count,
        HC_HOT_CHUNKS_TABLE: hc_count,
        STATE_ACTS_REGULATORS_TABLE: sr_count,
        CORE_PROVISIONS_TABLE: core_count,
        TRIBUNAL_CHUNKS_TABLE: trib_count,
        CAD_DEBATES_TABLE: cad_count,
    }
