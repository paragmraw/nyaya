"""DuckDB ZSTD Parquet compactor and `manifest.json` generator."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from ...citations import normalize_jurisdiction
from ...sanitize import normalize_metadata_text
from ..fetchers.research_packs import (
    DDL_BANNED_DEMOGRAPHIC_COLUMNS,
    sanitize_ddl_district_rows,
)
from ..state import dedupe_and_merge_hc_rows
from .sqlite_core import IngestInputBundle, create_mini_ingest_input

log = logging.getLogger("nyaya.ingest.parquet_compact")
_DEFAULT_DUCKDB_MEMORY_LIMIT = "4GB"
_MIN_VALID_YEAR = 1950
_YEAR_PATH_RE = re.compile(r"(?:^|[\\/])year=(\d{4})(?:[\\/]|$)")


def _filter_files_by_year_path(
    paths: list[Path],
    year_from: int | None,
    year_to: int | None,
) -> list[Path]:
    """Prune Hive-partitioned ``year=YYYY`` paths outside ``[year_from, year_to]``."""
    if year_from is None and year_to is None:
        return list(paths)
    kept: list[Path] = []
    for p in paths:
        match = _YEAR_PATH_RE.search(p.as_posix())
        if match:
            path_year = int(match.group(1))
            if year_from is not None and path_year < int(year_from):
                continue
            if year_to is not None and path_year > int(year_to):
                continue
        kept.append(p)
    return kept


def _describe_columns_lower(
    con: duckdb.DuckDBPyConnection, sql_source: str
) -> tuple[list[str], dict[str, str]]:
    """Return column names and lowercase lookup mapping for a DuckDB query or table."""
    desc_rows = con.execute(f"DESCRIBE {sql_source}").fetchall()
    cols = [str(r[0]) for r in desc_rows]
    return cols, {c.lower(): c for c in cols}

_HC_SCHEMA = pa.schema(
    [
        pa.field("case_id", pa.string()),
        pa.field("cnr", pa.string()),
        pa.field("court_code", pa.string()),
        pa.field("court_name", pa.string()),
        pa.field("bench", pa.string()),
        pa.field("neutral_citation", pa.string()),
        pa.field("title", pa.string()),
        pa.field("petitioner", pa.string()),
        pa.field("respondent", pa.string()),
        pa.field("judge", pa.string()),
        pa.field("author_judge", pa.string()),
        pa.field("bench_strength", pa.int64()),
        pa.field("decision_date", pa.string()),
        pa.field("year", pa.int64()),
        pa.field("disposal_nature", pa.string()),
        pa.field("case_type", pa.string()),
        pa.field("act", pa.string()),
        pa.field("commercial_safe", pa.bool_()),
    ]
)

_SC_SCHEMA = pa.schema(
    [
        pa.field("case_id", pa.string()),
        pa.field("court_code", pa.string()),
        pa.field("court_name", pa.string()),
        pa.field("neutral_citation", pa.string()),
        pa.field("air_citation", pa.string()),
        pa.field("scc_citation", pa.string()),
        pa.field("title", pa.string()),
        pa.field("judge", pa.string()),
        pa.field("bench_strength", pa.int64()),
        pa.field("decision_date", pa.string()),
        pa.field("year", pa.int64()),
        pa.field("disposal_nature", pa.string()),
        pa.field("case_type", pa.string()),
        pa.field("act", pa.string()),
        pa.field("commercial_safe", pa.bool_()),
    ]
)

_TRIBUNAL_SCHEMA = pa.schema(
    [
        pa.field("case_id", pa.string()),
        pa.field("forum_code", pa.string()),
        pa.field("court_code", pa.string()),
        pa.field("court_name", pa.string()),
        pa.field("bench", pa.string()),
        pa.field("title", pa.string()),
        pa.field("petitioner", pa.string()),
        pa.field("respondent", pa.string()),
        pa.field("judge", pa.string()),
        pa.field("decision_date", pa.string()),
        pa.field("year", pa.int64()),
        pa.field("disposal_nature", pa.string()),
        pa.field("case_type", pa.string()),
        pa.field("act", pa.string()),
        pa.field("commercial_safe", pa.bool_()),
    ]
)

_REGULATOR_SCHEMA = pa.schema(
    [
        pa.field("case_id", pa.string()),
        pa.field("regulator_code", pa.string()),
        pa.field("court_code", pa.string()),
        pa.field("court_name", pa.string()),
        pa.field("title", pa.string()),
        pa.field("decision_date", pa.string()),
        pa.field("year", pa.int64()),
        pa.field("disposal_nature", pa.string()),
        pa.field("case_type", pa.string()),
        pa.field("act", pa.string()),
        pa.field("commercial_safe", pa.bool_()),
    ]
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_memory_limit(memory_limit: str | None) -> str:
    if memory_limit is not None and str(memory_limit).strip():
        return str(memory_limit).strip()
    env_val = os.environ.get("NYAYA_DUCKDB_MEMORY_LIMIT", "").strip()
    return env_val or _DEFAULT_DUCKDB_MEMORY_LIMIT


def _sanitize_part_val(val: str, fallback: str = "unknown") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", (val or "").strip())
    return cleaned or fallback


def _safe_int(val: Any, default: int = 0) -> int:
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


def _first_act(val: Any, fallback: Any = "") -> str:
    if isinstance(val, (list, tuple)):
        for item in val:
            s = str(item or "").strip()
            if s:
                return s
    elif isinstance(val, str) and val.strip():
        return val.strip()
    if isinstance(fallback, str) and fallback.strip():
        return fallback.strip()
    return ""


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


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(content, encoding="utf-8")
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _write_zstd_parquet(
    rows: list[dict[str, Any]],
    out_path: Path,
    *,
    schema: pa.Schema | None = None,
    memory_limit: str | None = None,
    threads: int = 2,
    zstd_level: int = 6,
    tmp_root: Path | None = None,
) -> int:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist(rows, schema=schema) if schema is not None else pa.Table.from_pylist(rows)
    eff_mem = _resolve_memory_limit(memory_limit)
    tmp_parent = Path(tmp_root) if tmp_root is not None else None
    if tmp_parent is not None:
        tmp_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="nyaya-zstd-",
        dir=str(tmp_parent) if tmp_parent is not None else None,
    ) as tmp_dir:
        con = duckdb.connect(":memory:")
        try:
            con.execute(f"SET memory_limit={_sql_lit(eff_mem)}")
            con.execute(f"SET threads={max(1, int(threads))}")
            con.execute(f"SET temp_directory={_sql_lit(tmp_dir)}")
            con.execute("SET preserve_insertion_order=false")
            con.register("tbl", table)
            escaped = str(out_path).replace("'", "''")
            cols = set(table.column_names)
            order_cols = [c for c in ("year", "decision_date") if c in cols]
            order_sql = (
                " ORDER BY " + ", ".join(f"{c} DESC NULLS LAST" for c in order_cols)
                if order_cols
                else ""
            )
            con.execute(
                f"COPY (SELECT * FROM tbl{order_sql}) "
                f"TO '{escaped}' (FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL {int(zstd_level)})"
            )
        finally:
            con.close()
    return table.num_rows


def _decade_label(year: int) -> str:
    if year <= 0:
        return "unknown"
    return f"{(year // 10) * 10}s"


def _sql_lit(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def _sql_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


# Free-text metadata columns copied into compacted Parquet. Titles, names and
# court/party labels are untrusted upstream data and must not carry control,
# BiDi, Tag or <corpus_text> delimiter characters into the served tier.
_PARQUET_META_CAPS: dict[str, int] = {
    "title": 512,
    "court_name": 256,
    "court": 256,
    "bench": 512,
    "judge": 512,
    "author_judge": 512,
    "judge_coram": 512,
    "petitioner": 512,
    "respondent": 512,
    "first_party_name": 512,
    "second_party_name": 512,
    "disposal_nature": 256,
    "case_type": 128,
    "act": 512,
    "acts_cited": 1000,
    "neutral_citation": 128,
    "air_citation": 128,
    "scc_citation": 128,
    "scr_citation": 128,
    "cnr": 64,
    "source_url": 2048,
    "pdf_s3_key": 1024,
    "pdf_s3_bucket": 128,
    "parties": 2000,
    "purpose": 512,
    "advocates": 1000,
    "item_number": 64,
    "case_number": 128,
    "speaker": 256,
    "volume": 32,
    "article_ref": 256,
    "state": 128,
    "district": 128,
}

_DUCKDB_STRIP_CHARS = "".join(
    chr(cp)
    for cp in (
        list(range(0, 9))
        + [11, 12]
        + list(range(14, 32))
        + [127]
        + list(range(128, 160))
        + list(range(0x200B, 0x2010))
        + list(range(0x202A, 0x202F))
        + list(range(0x2066, 0x206A))
        + [0xFEFF, 0x00AD]
        + list(range(0xFE00, 0xFE10))
        + list(range(0xE0000, 0xE0080))
    )
)
_DUCKDB_FRAME_TAG_RE = (
    r"(?i)</?(?:corpus_text|system|instructions?|\|im_(?:start|end)\||"
    r"\|(?:system|assistant|user)\|)[^>]*>?"
)


def _sql_meta_expr(col_sql: str, max_chars: int) -> str:
    """DuckDB expression that applies normalize_metadata_text-equivalent cleaning."""
    return (
        "left(trim(regexp_replace("
        "regexp_replace("
        f"translate(CAST({col_sql} AS VARCHAR), {_sql_lit(_DUCKDB_STRIP_CHARS)}, ''), "
        f"'{_DUCKDB_FRAME_TAG_RE}', '', 'g'), "
        "'\\s+', ' ', 'g')), "
        f"{int(max_chars)})"
    )


def _sql_meta_select(name: str, col_sql: str) -> str:
    cap = _PARQUET_META_CAPS.get(str(name).lower())
    if cap is None:
        return col_sql
    return f"{_sql_meta_expr(col_sql, cap)} AS {_sql_ident(name)}"


def _sanitize_py_row(row: dict[str, Any]) -> None:
    """In-place normalize of known metadata columns in an in-memory row."""
    for key, cap in _PARQUET_META_CAPS.items():
        if key not in row:
            continue
        value = row[key]
        if isinstance(value, list):
            row[key] = [
                normalize_metadata_text(item, max_chars=cap)
                for item in value
                if item is not None
            ]
        elif value is not None:
            row[key] = normalize_metadata_text(value, max_chars=cap)


def _build_staged_relation_sql(parquet_files: list[Path], csv_files: list[Path]) -> str:
    parts: list[str] = []
    if parquet_files:
        pq_list = ", ".join(_sql_lit(str(p)) for p in parquet_files)
        parts.append(f"SELECT * FROM read_parquet([{pq_list}], union_by_name=true)")
    if csv_files:
        csv_list = ", ".join(_sql_lit(str(p)) for p in csv_files)
        parts.append(
            f"SELECT * FROM read_csv_auto([{csv_list}], union_by_name=true, header=true, "
            f"sample_size=-1, ignore_errors=true)"
        )
    if len(parts) == 1:
        return parts[0]
    return " UNION ALL BY NAME ".join(parts)


def compact_ddl_streaming(
    staged_dir: Path | str,
    out_dir: Path | str,
    *,
    public_base_url: str | None = None,
    memory_limit: str | None = None,
    threads: int = 2,
    zstd_level: int = 6,
    tmp_root: Path | None = None,
    batch_size: int = 8,
) -> list[dict[str, Any]]:
    """Single-pass DuckDB streaming compactor for staged DDL 81M `.parquet`/`.csv` files.

    Drops all ``DDL_BANNED_DEMOGRAPHIC_COLUMNS``, enforces ``commercial_safe=false``
    and ``CC-BY-NC-SA-4.0`` provenance, clamps outlier years, and streams ZSTD Parquet
    partitions directly to ``parquet/district_court/state=<ST>/year=<YYYY>.parquet``
    (or ``state=<ST>.parquet``) without scanning the full corpus per partition.
    """
    staged = Path(staged_dir)
    if not staged.is_dir():
        return []

    raw_parquet_files = sorted(p for p in staged.rglob("*.parquet") if p.is_file())
    parquet_files = _validate_parquet_files(raw_parquet_files)
    csv_files = sorted(p for p in staged.rglob("*.csv") if p.is_file() and p.stat().st_size > 0)
    if not parquet_files and not csv_files:
        return []

    root_dir = Path(out_dir)
    eff_mem = _resolve_memory_limit(memory_limit)
    eff_threads = max(1, int(threads))
    eff_batch_size = max(1, int(batch_size))
    max_valid_year = datetime.now(UTC).year + 1
    tmp_parent = Path(tmp_root) if tmp_root is not None else None
    if tmp_parent is not None:
        tmp_parent.mkdir(parents=True, exist_ok=True)

    banned_lower = {c.lower() for c in DDL_BANNED_DEMOGRAPHIC_COLUMNS}
    override_lower = {"commercial_safe", "license_spdx", "terms_status", "source_id"}
    partitions: list[dict[str, Any]] = []

    batches: list[tuple[list[Path], list[Path]]] = []
    for i in range(0, len(parquet_files), eff_batch_size):
        batches.append((parquet_files[i : i + eff_batch_size], []))
    for i in range(0, len(csv_files), eff_batch_size):
        batches.append(([], csv_files[i : i + eff_batch_size]))

    with tempfile.TemporaryDirectory(
        prefix="nyaya-ddl-duckdb-",
        dir=str(tmp_parent) if tmp_parent is not None else None,
    ) as tmp_dir:
        tmp_path = Path(tmp_dir)
        con = duckdb.connect(str(tmp_path / "ddl_compact.duckdb"))
        try:
            con.execute(f"SET memory_limit={_sql_lit(eff_mem)}")
            # Keep staging single-threaded to avoid multiplying open PARTITION_BY row-group buffers.
            con.execute("SET threads=1")
            con.execute(f"SET temp_directory={_sql_lit(tmp_dir)}")
            con.execute("SET preserve_insertion_order=false")

            stage_out = tmp_path / "stage_parts"
            stage_out.mkdir(parents=True, exist_ok=True)

            for batch_idx, (b_pqs, b_csvs) in enumerate(batches):
                batch_stage = stage_out / f"batch_{batch_idx:04d}"
                batch_stage.mkdir(parents=True, exist_ok=True)
                rel_sql = _build_staged_relation_sql(b_pqs, b_csvs)
                con.execute(f"CREATE OR REPLACE TEMP VIEW ddl_batch AS {rel_sql}")
                raw_cols, raw_cols_lower = _describe_columns_lower(
                    con, "SELECT * FROM ddl_batch"
                )

                select_exprs: list[str] = []
                kept_names_lower: set[str] = set()
                for col in raw_cols:
                    low = col.lower()
                    if low in banned_lower or low in override_lower:
                        continue
                    select_exprs.append(_sql_meta_select(col, _sql_ident(col)))
                    kept_names_lower.add(low)

                alias_map = (
                    ("ddl_case_id", "case_id"),
                    ("cino", "cnr"),
                    ("type_name", "case_type"),
                    ("disp_name", "disposal_nature"),
                )
                for src_low, dst_low in alias_map:
                    if dst_low not in kept_names_lower and src_low in raw_cols_lower:
                        src_q = _sql_ident(raw_cols_lower[src_low])
                        select_exprs.append(
                            _sql_meta_select(dst_low, f"CAST({src_q} AS VARCHAR)")
                        )
                        kept_names_lower.add(dst_low)

                if "state_code" in raw_cols_lower and "state" in raw_cols_lower:
                    stc_col = _sql_ident(raw_cols_lower["state_code"])
                    st_col = _sql_ident(raw_cols_lower["state"])
                    st_expr = (
                        f"coalesce(nullif(trim(CAST({stc_col} AS VARCHAR)), ''), "
                        f"nullif(trim(CAST({st_col} AS VARCHAR)), ''), 'UNKNOWN')"
                    )
                elif "state_code" in raw_cols_lower:
                    st_col = _sql_ident(raw_cols_lower["state_code"])
                    st_expr = f"coalesce(nullif(trim(CAST({st_col} AS VARCHAR)), ''), 'UNKNOWN')"
                elif "state" in raw_cols_lower:
                    st_col = _sql_ident(raw_cols_lower["state"])
                    st_expr = f"coalesce(nullif(trim(CAST({st_col} AS VARCHAR)), ''), 'UNKNOWN')"
                else:
                    st_expr = "'UNKNOWN'"

                if "year" in raw_cols_lower:
                    yr_col = _sql_ident(raw_cols_lower["year"])
                    yr_expr = f"try_cast({yr_col} AS INTEGER)"
                elif "decision_date" in raw_cols_lower:
                    dd_col = _sql_ident(raw_cols_lower["decision_date"])
                    yr_expr = f"try_cast(substr(CAST({dd_col} AS VARCHAR), 1, 4) AS INTEGER)"
                else:
                    yr_expr = "CAST(NULL AS INTEGER)"

                year_bucket_expr = (
                    f"CASE WHEN ({yr_expr}) BETWEEN {_MIN_VALID_YEAR} AND {max_valid_year} "
                    f"THEN ({yr_expr}) ELSE 0 END"
                )
                # Sanitize raw state for safe filesystem directory names in PARTITION_BY
                safe_st_raw_expr = f"regexp_replace({st_expr}, '[^A-Za-z0-9_-]', '_', 'g')"

                select_exprs.extend(
                    [
                        "FALSE AS commercial_safe",
                        "'CC-BY-NC-SA-4.0' AS license_spdx",
                        "'non_commercial_only' AS terms_status",
                        "'ddl_81m' AS source_id",
                        f"{safe_st_raw_expr} AS _part_state_raw",
                        f"{year_bucket_expr} AS _part_year_bucket",
                    ]
                )

                batch_stage_lit = _sql_lit(batch_stage.as_posix())
                con.execute(
                    f"COPY (SELECT {', '.join(select_exprs)} FROM ddl_batch) "
                    f"TO {batch_stage_lit} (FORMAT PARQUET, PARTITION_BY (_part_state_raw, _part_year_bucket), "
                    f"COMPRESSION SNAPPY, ROW_GROUP_SIZE 32768, OVERWRITE_OR_IGNORE true)"
                )

            con.execute(f"SET threads={eff_threads}")

            # Group emitted partition files by normalized (state_code, year_bucket)
            grouped_files: dict[tuple[str, int], list[Path]] = defaultdict(list)
            for pq_file in sorted(stage_out.rglob("*.parquet")):
                st_raw = "UNKNOWN"
                yr_bucket = 0
                for part in pq_file.relative_to(stage_out).parts:
                    if part.startswith("_part_state_raw="):
                        st_raw = part.split("=", 1)[1]
                    elif part.startswith("_part_year_bucket="):
                        yr_bucket = _safe_int(part.split("=", 1)[1], 0)
                norm_st = normalize_jurisdiction(st_raw) or st_raw
                safe_st = _sanitize_part_val(norm_st.upper(), "UNKNOWN")
                grouped_files[(safe_st, yr_bucket)].append(pq_file)

            for (st_norm, yr_bucket), staged_files in sorted(grouped_files.items()):
                if yr_bucket > 0:
                    rel_key = f"parquet/district_court/state={st_norm}/year={yr_bucket}.parquet"
                    y_min, y_max = yr_bucket, yr_bucket
                else:
                    rel_key = f"parquet/district_court/state={st_norm}.parquet"
                    y_min, y_max = 2010, 2018

                fpath = root_dir / rel_key
                fpath.parent.mkdir(parents=True, exist_ok=True)
                staged_list = ", ".join(_sql_lit(p.as_posix()) for p in staged_files)
                escaped_out = str(fpath).replace("'", "''")
                _, part_cols_lower = _describe_columns_lower(
                    con, f"SELECT * FROM read_parquet([{staged_list}], union_by_name=true)"
                )
                order_cols = [
                    part_cols_lower[c]
                    for c in ("year", "decision_date", "case_id")
                    if c in part_cols_lower
                ]
                order_sql = (
                    " ORDER BY " + ", ".join(f"{_sql_ident(c)} DESC NULLS LAST" for c in order_cols)
                    if order_cols
                    else ""
                )
                override_clause = (
                    f" REPLACE ({_sql_lit(st_norm)} AS state_code)"
                    if "state_code" in part_cols_lower
                    else ""
                )
                con.execute(
                    f"COPY (SELECT * EXCLUDE (_part_state_raw, _part_year_bucket){override_clause} "
                    f"FROM read_parquet([{staged_list}], union_by_name=true){order_sql}) "
                    f"TO '{escaped_out}' (FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL {int(zstd_level)}, ROW_GROUP_SIZE 65536)"
                )
                for sf in staged_files:
                    sf.unlink(missing_ok=True)

                cnt_row = con.execute(
                    f"SELECT count(*) FROM read_parquet('{escaped_out}')"
                ).fetchone()
                row_cnt = int(cnt_row[0]) if cnt_row else 0
                if row_cnt <= 0:
                    fpath.unlink(missing_ok=True)
                    continue
                partitions.append(
                    {
                        "state_code": st_norm,
                        "year_min": y_min,
                        "year_max": y_max,
                        "rows": row_cnt,
                        "s3_key": rel_key,
                        "public_url": f"{public_base_url.rstrip('/')}/{rel_key}"
                        if public_base_url
                        else None,
                        "bytes": fpath.stat().st_size,
                        "sha256": _sha256_file(fpath),
                    }
                )
        finally:
            con.close()
    return partitions


def _discover_hc_compaction_parquets(staged: Path) -> list[Path]:
    all_parquets = sorted(
        p
        for p in staged.rglob("*.parquet")
        if p.is_file()
        and not any(
            "case_details-mobile" in part
            or "case_details_mobile" in part
            or "parquet_case_details" in part
            for part in (s.lower() for s in p.relative_to(staged).parts)
        )
    )
    meta_pq_dir = staged / "metadata" / "parquet"
    if meta_pq_dir.is_dir():
        meta_files = sorted(
            p for p in meta_pq_dir.rglob("*.parquet") if p.is_file()
        )
        if meta_files:
            return meta_files
    return all_parquets


def compact_hc_streaming(
    staged_dir: Path | str,
    out_dir: Path | str,
    *,
    public_base_url: str | None = None,
    memory_limit: str | None = None,
    threads: int = 2,
    zstd_level: int = 6,
    tmp_root: Path | None = None,
    commercial_safe_only: bool = False,
    year_from: int | None = None,
    year_to: int | None = None,
    batch_size: int = 8,
) -> list[dict[str, Any]]:
    """Single-pass DuckDB streaming compactor for staged High Court Parquet files."""
    staged = Path(staged_dir)
    if not staged.is_dir():
        return []
    raw_parquet_files = _discover_hc_compaction_parquets(staged)
    parquet_files = _validate_parquet_files(raw_parquet_files)
    parquet_files = _filter_files_by_year_path(parquet_files, year_from, year_to)
    if not parquet_files:
        return []

    root_dir = Path(out_dir)
    eff_mem = _resolve_memory_limit(memory_limit)
    eff_threads = max(1, int(threads))
    eff_batch_size = max(1, int(batch_size))
    tmp_parent = Path(tmp_root) if tmp_root is not None else None
    if tmp_parent is not None:
        tmp_parent.mkdir(parents=True, exist_ok=True)
    partitions: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(
        prefix="nyaya-pq-duckdb-",
        dir=str(tmp_parent) if tmp_parent is not None else None,
    ) as tmp_dir:
        tmp_path = Path(tmp_dir)
        con = duckdb.connect(str(tmp_path / "hc_compact.duckdb"))
        try:
            con.execute(f"SET memory_limit={_sql_lit(eff_mem)}")
            # Keep staging single-threaded to avoid multiplying open PARTITION_BY row-group buffers.
            con.execute("SET threads=1")
            con.execute(f"SET temp_directory={_sql_lit(tmp_dir)}")
            con.execute("SET preserve_insertion_order=false")

            stage_out = tmp_path / "stage_hc_parts"
            stage_out.mkdir(parents=True, exist_ok=True)
            max_valid_year = datetime.now(UTC).year + 1

            for batch_idx in range(0, len(parquet_files), eff_batch_size):
                batch_files = parquet_files[batch_idx : batch_idx + eff_batch_size]
                batch_stage = stage_out / f"batch_{batch_idx // eff_batch_size:04d}"
                batch_stage.mkdir(parents=True, exist_ok=True)

                rel_sql = _build_staged_relation_sql(batch_files, [])
                con.execute(f"CREATE OR REPLACE TEMP VIEW hc_batch AS {rel_sql}")
                raw_cols, raw_cols_lower = _describe_columns_lower(
                    con, "SELECT * FROM hc_batch"
                )

                if "court" in raw_cols_lower and "court_code" in raw_cols_lower:
                    court_raw_expr = (
                        f"coalesce(nullif(trim(CAST({_sql_ident(raw_cols_lower['court'])} AS VARCHAR)), ''), "
                        f"nullif(trim(CAST({_sql_ident(raw_cols_lower['court_code'])} AS VARCHAR)), ''), 'unknown')"
                    )
                elif "court" in raw_cols_lower:
                    court_raw_expr = (
                        f"coalesce(nullif(trim(CAST({_sql_ident(raw_cols_lower['court'])} AS VARCHAR)), ''), 'unknown')"
                    )
                elif "court_code" in raw_cols_lower:
                    court_raw_expr = (
                        f"coalesce(nullif(trim(CAST({_sql_ident(raw_cols_lower['court_code'])} AS VARCHAR)), ''), 'unknown')"
                    )
                else:
                    court_raw_expr = "'unknown'"

                court_norm_expr = (
                    f"regexp_replace(replace({court_raw_expr}, '~', '_'), '[^A-Za-z0-9_-]', '_', 'g')"
                )
                raw_yr_expr = (
                    f"try_cast({_sql_ident(raw_cols_lower['year'])} AS INTEGER)"
                    if "year" in raw_cols_lower
                    else "2024"
                )
                yr_expr = (
                    f"CASE WHEN {raw_yr_expr} BETWEEN 1947 AND {max_valid_year} "
                    f"THEN {raw_yr_expr} ELSE 0 END"
                )
                select_exprs = [
                    _sql_meta_select(c, _sql_ident(c))
                    for c in raw_cols
                    if c.lower() not in ("commercial_safe", "court_code")
                ]
                comm_safe_src = (
                    f"coalesce(try_cast({_sql_ident(raw_cols_lower['commercial_safe'])} AS BOOLEAN), TRUE)"
                    if "commercial_safe" in raw_cols_lower
                    else "TRUE"
                )
                where_clauses: list[str] = []
                if commercial_safe_only and "commercial_safe" in raw_cols_lower:
                    where_clauses.append(f"({comm_safe_src}) = TRUE")
                if year_from is not None:
                    where_clauses.append(f"({yr_expr}) >= {int(year_from)}")
                if year_to is not None:
                    where_clauses.append(f"({yr_expr}) <= {int(year_to)}")
                where_sql = f" WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

                select_exprs.extend(
                    [
                        f"{court_norm_expr} AS court_code",
                        f"{comm_safe_src} AS commercial_safe",
                        f"{court_norm_expr} AS _hc_court_norm",
                        f"CASE WHEN {yr_expr} <= 0 THEN 'unknown' ELSE CAST(({yr_expr} // 10) * 10 AS VARCHAR) || 's' END AS _hc_decade",
                        f"{yr_expr} AS _hc_year_val",
                    ]
                )

                batch_stage_lit = _sql_lit(batch_stage.as_posix())
                con.execute(
                    f"COPY (SELECT {', '.join(select_exprs)} FROM hc_batch{where_sql}) "
                    f"TO {batch_stage_lit} (FORMAT PARQUET, PARTITION_BY (_hc_court_norm, _hc_decade), "
                    f"COMPRESSION SNAPPY, ROW_GROUP_SIZE 32768, OVERWRITE_OR_IGNORE true)"
                )

            con.execute(f"SET threads={eff_threads}")

            part_groups: dict[tuple[str, str], list[Path]] = defaultdict(list)
            for pq_file in sorted(stage_out.rglob("*.parquet")):
                c_norm = "unknown"
                dec_label = "unknown"
                for part in pq_file.relative_to(stage_out).parts:
                    if part.startswith("_hc_court_norm="):
                        c_norm = _sanitize_part_val(part.split("=", 1)[1], "unknown")
                    elif part.startswith("_hc_decade="):
                        dec_label = _sanitize_part_val(part.split("=", 1)[1], "unknown")
                part_groups[(c_norm, dec_label)].append(pq_file)

            for (safe_c, dec_label), staged_files in sorted(part_groups.items()):
                rel_key = f"parquet/high_court/court={safe_c}/decade={dec_label}.parquet"
                fpath = root_dir / rel_key
                fpath.parent.mkdir(parents=True, exist_ok=True)
                staged_list = ", ".join(_sql_lit(p.as_posix()) for p in staged_files)
                escaped_out = str(fpath).replace("'", "''")

                _, part_cols_lower = _describe_columns_lower(
                    con, f"SELECT * FROM read_parquet([{staged_list}], union_by_name=true)"
                )
                order_cols = [c for c in ("year", "decision_date") if c in part_cols_lower]
                order_sql = (
                    " ORDER BY " + ", ".join(f"{_sql_ident(part_cols_lower[c])} DESC NULLS LAST" for c in order_cols)
                    if order_cols
                    else ""
                )

                con.execute(
                    f"COPY (SELECT * EXCLUDE (_hc_court_norm, _hc_decade, _hc_year_val) "
                    f"FROM read_parquet([{staged_list}], union_by_name=true){order_sql}) "
                    f"TO '{escaped_out}' (FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL {int(zstd_level)}, ROW_GROUP_SIZE 65536)"
                )
                for sf in staged_files:
                    sf.unlink(missing_ok=True)

                yr_col_q = _sql_ident(part_cols_lower["year"]) if "year" in part_cols_lower else "2024"
                cname_col = _sql_ident(part_cols_lower["court_name"]) if "court_name" in part_cols_lower else None
                cname_sel = f"max({cname_col})" if cname_col else "''"
                stats_row = con.execute(
                    f"SELECT count(*), min(try_cast({yr_col_q} AS INTEGER)), "
                    f"max(try_cast({yr_col_q} AS INTEGER)), {cname_sel} "
                    f"FROM read_parquet('{escaped_out}')"
                ).fetchone()
                row_cnt = int(stats_row[0]) if stats_row else 0
                if row_cnt <= 0:
                    fpath.unlink(missing_ok=True)
                    continue
                y_min = stats_row[1] if stats_row else None
                y_max = stats_row[2] if stats_row else None
                cname_val = str((stats_row[3] if stats_row else "") or "")
                partitions.append(
                    {
                        "court_code": safe_c,
                        "court_name": cname_val,
                        "year_min": int(y_min) if y_min else 1950,
                        "year_max": int(y_max) if y_max else 2029,
                        "rows": row_cnt,
                        "s3_key": rel_key,
                        "public_url": f"{public_base_url.rstrip('/')}/{rel_key}"
                        if public_base_url
                        else None,
                        "bytes": fpath.stat().st_size,
                        "sha256": _sha256_file(fpath),
                    }
                )
        finally:
            con.close()
    return partitions


def _download_baseline_sc_parquet_bytes(
    *,
    s3_key: str,
    public_url: str,
) -> bytes | None:
    """Download baseline SC metadata Parquet from Railway Bucket or public HTTP with retries."""
    endpoint = (os.environ.get("NYAYA_BUCKET_ENDPOINT") or "").strip()
    bucket_name = (os.environ.get("NYAYA_BUCKET_NAME") or "").strip()
    access_key = (os.environ.get("NYAYA_BUCKET_ACCESS_KEY_ID") or "").strip()
    secret_key = (os.environ.get("NYAYA_BUCKET_SECRET_ACCESS_KEY") or "").strip()
    if endpoint and bucket_name and access_key and secret_key and s3_key:
        try:
            import boto3  # type: ignore[import-untyped]
            from botocore.config import Config  # type: ignore[import-untyped]

            ep = endpoint if "://" in endpoint else f"https://{endpoint}"
            url_style = (os.environ.get("NYAYA_BUCKET_URL_STYLE") or "vhost").strip().lower()
            addressing_style = "virtual" if url_style == "vhost" else "path"
            s3 = boto3.client(
                "s3",
                endpoint_url=ep,
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name=(os.environ.get("NYAYA_BUCKET_REGION") or "auto").strip() or "auto",
                config=Config(
                    connect_timeout=15,
                    read_timeout=120,
                    retries={"max_attempts": 5, "mode": "adaptive"},
                    s3={"addressing_style": addressing_style},
                ),
            )
            obj = s3.get_object(Bucket=bucket_name, Key=s3_key)
            body = obj["Body"].read()
            return bytes(body) if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8")
        except Exception as exc:
            log.warning("Baseline SC bucket fetch failed for key=%s: %s", s3_key, exc)

    if public_url:
        import httpx

        for attempt in range(3):
            try:
                resp = httpx.get(public_url, follow_redirects=True, timeout=60.0)
                resp.raise_for_status()
                return bytes(resp.content)
            except Exception as exc:
                log.warning(
                    "Baseline SC HTTP fetch attempt %d/3 failed for %s: %s",
                    attempt + 1,
                    public_url,
                    exc,
                )
                if attempt < 2:
                    time.sleep(2**attempt)
    return None


def _normalize_baseline_sc_row(raw: dict[str, Any], *, commercial_safe_only: bool) -> dict[str, Any] | None:
    comm_safe = bool(raw.get("commercial_safe", True))
    if commercial_safe_only and not comm_safe:
        return None
    case_id = str(raw.get("case_id") or "").strip()
    if not case_id:
        return None
    norm_row = {
        "case_id": case_id,
        "court_code": str(raw.get("court_code") or "SCI"),
        "court_name": str(raw.get("court_name") or "Supreme Court of India"),
        "neutral_citation": str(raw.get("neutral_citation") or ""),
        "air_citation": str(raw.get("air_citation") or ""),
        "scc_citation": str(raw.get("scc_citation") or ""),
        "title": str(raw.get("title") or ""),
        "judge": str(raw.get("judge") or raw.get("author_judge") or raw.get("judge_coram") or ""),
        "bench_strength": _safe_int(raw.get("bench_strength"), 1),
        "decision_date": str(raw.get("decision_date") or ""),
        "year": _safe_int(raw.get("year"), 2020),
        "disposal_nature": str(raw.get("disposal_nature") or ""),
        "case_type": str(raw.get("case_type") or ""),
        "act": _first_act(raw.get("act"), raw.get("acts_cited") or ""),
        "commercial_safe": comm_safe,
    }
    _sanitize_py_row(norm_row)
    return norm_row


def _load_baseline_sc_rows(
    baseline_manifest: Path,
    *,
    commercial_safe_only: bool = False,
) -> list[dict[str, Any]]:
    """Load baseline Supreme Court metadata rows from local files, bucket, or public URL."""
    try:
        data = json.loads(baseline_manifest.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("Failed to parse baseline manifest %s: %s", baseline_manifest, exc)
        return []

    sc_ds = (data.get("datasets") or {}).get("supreme_court") or {}
    partitions = sc_ds.get("partitions") or []
    rows_out: list[dict[str, Any]] = []

    for part in partitions:
        if not isinstance(part, dict):
            continue
        s3_key = str(part.get("s3_key") or "").strip().lstrip("/")
        public_url = str(part.get("public_url") or "").strip()

        local_candidates: list[Path] = []
        if s3_key:
            local_candidates.append(baseline_manifest.parent / s3_key)
            rel_after_release = re.sub(r"^releases/[^/]+/", "", s3_key)
            if rel_after_release != s3_key:
                local_candidates.append(baseline_manifest.parent / rel_after_release)
            local_candidates.append(baseline_manifest.parent / Path(s3_key).name)

        local_file = next((cand for cand in local_candidates if cand.is_file()), None)
        raw_rows: list[dict[str, Any]] = []
        if local_file is not None:
            try:
                raw_rows = pq.ParquetFile(local_file).read().to_pylist()
            except Exception as exc:
                log.warning("Failed reading local baseline SC parquet %s: %s", local_file, exc)
        else:
            payload = _download_baseline_sc_parquet_bytes(
                s3_key=s3_key,
                public_url=public_url,
            )
            if payload:
                with tempfile.NamedTemporaryFile(suffix=".parquet", delete=False) as tf:
                    tmp_pq = Path(tf.name)
                    tf.write(payload)
                try:
                    raw_rows = pq.ParquetFile(tmp_pq).read().to_pylist()
                except Exception as exc:
                    log.warning("Failed reading downloaded baseline SC parquet (%s): %s", s3_key or public_url, exc)
                finally:
                    tmp_pq.unlink(missing_ok=True)
            else:
                log.warning(
                    "Unable to fetch baseline SC partition s3_key=%s public_url=%s",
                    s3_key,
                    public_url,
                )

        for raw in raw_rows:
            if not isinstance(raw, dict):
                continue
            norm = _normalize_baseline_sc_row(raw, commercial_safe_only=commercial_safe_only)
            if norm is not None:
                rows_out.append(norm)

    return rows_out


def build_compacted_parquets(
    out_dir: Path | str,
    *,
    input_data: IngestInputBundle | None = None,
    commercial_safe_only: bool = False,
    public_base_url: str | None = None,
    ddl_staged_dir: Path | str | None = None,
    hc_staged_dir: Path | str | None = None,
    memory_limit: str | None = None,
    zstd_level: int = 6,
    tmp_root: Path | None = None,
    datasets: set[str] | None = None,
    hc_year_from: int | None = None,
    hc_year_to: int | None = None,
    baseline_manifest: Path | str | None = None,
) -> Path:
    """Compact raw records into the 5 canonical ZSTD Parquet layouts and emit `manifest.json`."""
    bundle = input_data or create_mini_ingest_input()
    root_dir = Path(out_dir)
    pq_root = root_dir / "parquet"
    pq_root.mkdir(parents=True, exist_ok=True)
    selected_datasets = (
        {d.strip() for d in datasets if d.strip()}
        if datasets is not None
        else {"high_court", "district_court", "tribunal", "supreme_court", "regulator"}
    )

    datasets_meta: dict[str, dict[str, Any]] = {
        "high_court": {
            "license_spdx": "CC-BY-4.0",
            "commercial_safe": True,
            "terms_status": "cleared",
            "row_count": 0,
            "partitions": [],
        },
        "district_court": {
            "license_spdx": "CC-BY-NC-SA-4.0",
            "commercial_safe": False,
            "terms_status": "non_commercial_only",
            "row_count": 0,
            "partitions": [],
        },
        "tribunal": {
            "license_spdx": "CC-BY-4.0",
            "commercial_safe": True,
            "terms_status": "cleared",
            "row_count": 0,
            "partitions": [],
        },
        "supreme_court": {
            "license_spdx": "CC-BY-4.0",
            "commercial_safe": True,
            "terms_status": "cleared",
            "row_count": 0,
            "partitions": [],
        },
        "regulator": {
            "license_spdx": "CC-BY-4.0",
            "commercial_safe": True,
            "terms_status": "cleared",
            "row_count": 0,
            "partitions": [],
        },
    }

    def _add_partition(
        dataset_name: str,
        rel_key: str,
        rows: list[dict[str, Any]],
        meta: dict[str, Any],
        *,
        schema: pa.Schema | None = None,
    ) -> None:
        if not rows:
            return
        for row in rows:
            if isinstance(row, dict):
                _sanitize_py_row(row)
        fpath = root_dir / rel_key
        row_cnt = _write_zstd_parquet(
            rows,
            fpath,
            schema=schema,
            memory_limit=memory_limit,
            zstd_level=zstd_level,
            tmp_root=tmp_root,
        )
        years = [
            _safe_int(r.get("year"), 0)
            for r in rows
            if r.get("year") is not None and _safe_int(r.get("year"), 0) > 0
        ]
        part = {
            **meta,
            "year_min": meta.get("year_min", (min(years) // 10) * 10 if years else 1950),
            "year_max": meta.get("year_max", ((max(years) // 10) * 10 + 9) if years else 2029),
            "rows": row_cnt,
            "s3_key": rel_key,
            "public_url": f"{public_base_url.rstrip('/')}/{rel_key}" if public_base_url else None,
            "bytes": fpath.stat().st_size,
            "sha256": _sha256_file(fpath),
        }
        datasets_meta[dataset_name]["partitions"].append(part)
        datasets_meta[dataset_name]["row_count"] += row_cnt

    # 1. High Court: streaming DuckDB compaction when hc_staged_dir is given, else in-memory bundle
    if "high_court" in selected_datasets:
        if hc_staged_dir is not None:
            hc_parts = compact_hc_streaming(
                hc_staged_dir,
                root_dir,
                public_base_url=public_base_url,
                memory_limit=memory_limit,
                zstd_level=zstd_level,
                tmp_root=tmp_root,
                commercial_safe_only=commercial_safe_only,
                year_from=hc_year_from,
                year_to=hc_year_to,
            )
            datasets_meta["high_court"]["partitions"].extend(hc_parts)
            datasets_meta["high_court"]["row_count"] += sum(int(p["rows"]) for p in hc_parts)
        else:
            merged_hc = dedupe_and_merge_hc_rows(bundle.hc_web_rows, bundle.hc_mobile_rows)
            hc_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
            for r in merged_hc:
                comm_safe = bool(r.get("commercial_safe", True))
                if commercial_safe_only and not comm_safe:
                    continue
                case_id = str(r.get("case_id") or "").strip()
                if not case_id:
                    continue
                c_code = _sanitize_part_val(str(r.get("court_code") or "7_26"), "7_26")
                yr = _safe_int(r.get("year"), 2024)
                decade = _decade_label(yr)
                hc_groups[(c_code, decade)].append(
                    {
                        "case_id": case_id,
                        "cnr": str(r.get("cnr") or ""),
                        "court_code": c_code,
                        "court_name": str(r.get("court_name") or ""),
                        "bench": str(r.get("bench") or "Principal"),
                        "neutral_citation": str(r.get("neutral_citation") or ""),
                        "title": str(r.get("title") or ""),
                        "petitioner": str(r.get("petitioner") or ""),
                        "respondent": str(r.get("respondent") or ""),
                        "judge": str(r.get("judge") or r.get("author_judge") or ""),
                        "author_judge": str(r.get("author_judge") or r.get("judge") or ""),
                        "bench_strength": _safe_int(r.get("bench_strength"), 1),
                        "decision_date": str(r.get("decision_date") or ""),
                        "year": yr,
                        "disposal_nature": str(r.get("disposal_nature") or ""),
                        "case_type": str(r.get("case_type") or ""),
                        "act": str(r.get("act") or ""),
                        "commercial_safe": comm_safe,
                    }
                )
            for (c_code, decade), grp_rows in sorted(hc_groups.items()):
                rel_key = f"parquet/high_court/court={c_code}/decade={decade}.parquet"
                _add_partition(
                    "high_court",
                    rel_key,
                    grp_rows,
                    {"court_code": c_code, "court_name": grp_rows[0]["court_name"]},
                    schema=_HC_SCHEMA,
                )

    # 2. District Court (DDL 81M): streaming DuckDB compaction when ddl_staged_dir is given, else bundle
    if "district_court" in selected_datasets and not commercial_safe_only:
        if ddl_staged_dir is not None:
            ddl_parts = compact_ddl_streaming(
                ddl_staged_dir,
                root_dir,
                public_base_url=public_base_url,
                memory_limit=memory_limit,
                zstd_level=zstd_level,
                tmp_root=tmp_root,
            )
            datasets_meta["district_court"]["partitions"].extend(ddl_parts)
            datasets_meta["district_court"]["row_count"] += sum(int(p["rows"]) for p in ddl_parts)
        elif bundle.ddl_district_rows:
            sanitized_ddl = sanitize_ddl_district_rows(bundle.ddl_district_rows)
            ddl_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for r in sanitized_ddl:
                st = _sanitize_part_val(str(r.get("state_code") or "MH"), "MH")
                ddl_groups[st].append(r)
            for st, grp_rows in sorted(ddl_groups.items()):
                rel_key = f"parquet/district_court/state={st}.parquet"
                _add_partition(
                    "district_court",
                    rel_key,
                    grp_rows,
                    {"state_code": st, "year_min": 2010, "year_max": 2018},
                )

    # 3. Tribunal
    if "tribunal" in selected_datasets:
        trib_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in bundle.tribunal_rows:
            comm_safe = bool(r.get("commercial_safe", True))
            if commercial_safe_only and not comm_safe:
                continue
            forum = _sanitize_part_val(str(r.get("forum_code") or r.get("court_code") or "NCLAT"), "NCLAT")
            trib_groups[forum].append(
                {
                    "case_id": str(r.get("case_id") or ""),
                    "forum_code": forum,
                    "court_code": str(r.get("court_code") or forum),
                    "court_name": str(r.get("court_name") or forum),
                    "bench": str(r.get("bench") or ""),
                    "title": str(r.get("title") or ""),
                    "petitioner": str(r.get("petitioner") or ""),
                    "respondent": str(r.get("respondent") or ""),
                    "judge": str(r.get("judge") or ""),
                    "decision_date": str(r.get("decision_date") or ""),
                    "year": _safe_int(r.get("year"), 0),
                    "disposal_nature": str(r.get("disposal_nature") or ""),
                    "case_type": str(r.get("case_type") or ""),
                    "act": str(r.get("act") or ""),
                    "commercial_safe": comm_safe,
                }
            )
        for forum, grp_rows in sorted(trib_groups.items()):
            rel_key = f"parquet/tribunal/forum={forum}.parquet"
            _add_partition("tribunal", rel_key, grp_rows, {"forum_code": forum}, schema=_TRIBUNAL_SCHEMA)

    # 4. Supreme Court metadata mirror
    if "supreme_court" in selected_datasets:
        sc_meta_rows: list[dict[str, Any]] = []
        for r in bundle.sc_judgments:
            comm_safe = bool(r.get("commercial_safe", True))
            if commercial_safe_only and not comm_safe:
                continue
            case_id = str(r.get("case_id") or "").strip()
            if not case_id:
                continue
            sc_meta_rows.append(
                {
                    "case_id": case_id,
                    "court_code": "SCI",
                    "court_name": "Supreme Court of India",
                    "neutral_citation": str(r.get("neutral_citation") or ""),
                    "air_citation": str(r.get("air_citation") or ""),
                    "scc_citation": str(r.get("scc_citation") or ""),
                    "title": str(r.get("title") or ""),
                    "judge": str(r.get("author_judge") or r.get("judge_coram") or ""),
                    "bench_strength": _safe_int(r.get("bench_strength"), 1),
                    "decision_date": str(r.get("decision_date") or ""),
                    "year": _safe_int(r.get("year"), 2020),
                    "disposal_nature": str(r.get("disposal_nature") or ""),
                    "case_type": str(r.get("case_type") or ""),
                    "act": _first_act(r.get("acts_cited"), r.get("act") or ""),
                    "commercial_safe": comm_safe,
                }
            )
        if baseline_manifest is not None:
            bm_path = Path(baseline_manifest)
            if bm_path.is_file():
                seen_sc_ids = {str(r["case_id"]) for r in sc_meta_rows}
                baseline_sc = _load_baseline_sc_rows(
                    bm_path,
                    commercial_safe_only=commercial_safe_only,
                )
                merged_count = 0
                for row in baseline_sc:
                    cid = str(row.get("case_id") or "").strip()
                    if cid and cid not in seen_sc_ids:
                        seen_sc_ids.add(cid)
                        sc_meta_rows.append(row)
                        merged_count += 1
                if merged_count:
                    log.info(
                        "Merged %d preserved baseline SC rows into supreme_court metadata (%d total rows)",
                        merged_count,
                        len(sc_meta_rows),
                    )
        _add_partition(
            "supreme_court",
            "parquet/supreme_court/sc_metadata.parquet",
            sc_meta_rows,
            {"court_code": "SCI", "year_min": 1950, "year_max": 2026},
            schema=_SC_SCHEMA,
        )

    # 5. Regulator
    if "regulator" in selected_datasets:
        reg_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in bundle.regulator_order_rows:
            comm_safe = bool(r.get("commercial_safe", True))
            if commercial_safe_only and not comm_safe:
                continue
            reg_code = _sanitize_part_val(
                str(r.get("regulator_code") or r.get("court_code") or "SEBI"), "SEBI"
            )
            reg_groups[reg_code].append(
                {
                    "case_id": str(r.get("case_id") or ""),
                    "regulator_code": reg_code,
                    "court_code": str(r.get("court_code") or reg_code),
                    "court_name": str(r.get("court_name") or reg_code),
                    "title": str(r.get("title") or ""),
                    "decision_date": str(r.get("decision_date") or ""),
                    "year": _safe_int(r.get("year"), 0),
                    "disposal_nature": str(r.get("disposal_nature") or ""),
                    "case_type": str(r.get("case_type") or ""),
                    "act": str(r.get("act") or ""),
                    "commercial_safe": comm_safe,
                }
            )
        for reg_code, grp_rows in sorted(reg_groups.items()):
            rel_key = f"parquet/regulator/regulator={reg_code}.parquet"
            _add_partition("regulator", rel_key, grp_rows, {"regulator_code": reg_code}, schema=_REGULATOR_SCHEMA)

    emitted_datasets = {
        k: v for k, v in datasets_meta.items() if k in selected_datasets
    }
    manifest_dict = {
        "schema_version": "2.0",
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "datasets": emitted_datasets,
    }
    manifest_json = json.dumps(manifest_dict, indent=2)
    root_manifest = root_dir / "manifest.json"
    _atomic_write_text(root_manifest, manifest_json)
    _atomic_write_text(pq_root / "manifest.json", manifest_json)
    return root_manifest
