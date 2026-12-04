"""DuckDB ZSTD Parquet compactor and `manifest.json` generator."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from ...citations import normalize_jurisdiction
from ..fetchers.research_packs import (
    DDL_BANNED_DEMOGRAPHIC_COLUMNS,
    sanitize_ddl_district_rows,
)
from ..state import dedupe_and_merge_hc_rows
from .sqlite_core import IngestInputBundle, create_mini_ingest_input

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


def _write_zstd_parquet(
    rows: list[dict[str, Any]],
    out_path: Path,
    *,
    schema: pa.Schema | None = None,
) -> int:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist(rows, schema=schema) if schema is not None else pa.Table.from_pylist(rows)
    con = duckdb.connect(":memory:")
    try:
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
            f"TO '{escaped}' (FORMAT PARQUET, COMPRESSION ZSTD)"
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


def _build_staged_relation_sql(parquet_files: list[Path], csv_files: list[Path]) -> str:
    parts: list[str] = []
    if parquet_files:
        pq_list = ", ".join(_sql_lit(str(p)) for p in parquet_files)
        parts.append(f"SELECT * FROM read_parquet([{pq_list}], union_by_name=true)")
    if csv_files:
        csv_list = ", ".join(_sql_lit(str(p)) for p in csv_files)
        parts.append(
            f"SELECT * FROM read_csv_auto([{csv_list}], union_by_name=true, header=true)"
        )
    if len(parts) == 1:
        return parts[0]
    return " UNION ALL BY NAME ".join(parts)


def compact_ddl_streaming(
    staged_dir: Path | str,
    out_dir: Path | str,
    *,
    public_base_url: str | None = None,
    memory_limit: str = "512MB",
    threads: int = 2,
) -> list[dict[str, Any]]:
    """Zero-OOM DuckDB streaming compactor for staged DDL 81M `.parquet`/`.csv` files.

    Drops all ``DDL_BANNED_DEMOGRAPHIC_COLUMNS``, enforces ``commercial_safe=false``
    and ``CC-BY-NC-SA-4.0`` provenance, and streams ZSTD Parquet partitions directly
    to ``parquet/district_court/state=<ST>/year=<YYYY>.parquet`` (or ``state=<ST>.parquet``)
    without loading rows into Python memory.
    """
    staged = Path(staged_dir)
    if not staged.is_dir():
        return []

    parquet_files = sorted(p for p in staged.rglob("*.parquet") if p.is_file())
    csv_files = sorted(p for p in staged.rglob("*.csv") if p.is_file())
    if not parquet_files and not csv_files:
        return []

    root_dir = Path(out_dir)
    tmp_dir = root_dir / ".duckdb_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    banned_lower = {c.lower() for c in DDL_BANNED_DEMOGRAPHIC_COLUMNS}
    override_lower = {"commercial_safe", "license_spdx", "terms_status", "source_id"}

    con = duckdb.connect(":memory:")
    partitions: list[dict[str, Any]] = []
    try:
        con.execute(f"SET memory_limit={_sql_lit(memory_limit)}")
        con.execute(f"SET threads={max(1, int(threads))}")
        con.execute(f"SET temp_directory={_sql_lit(str(tmp_dir))}")
        con.execute("SET preserve_insertion_order=false")

        rel_sql = _build_staged_relation_sql(parquet_files, csv_files)
        con.execute(f"CREATE OR REPLACE TEMP VIEW ddl_raw AS {rel_sql}")
        desc_rows = con.execute("DESCRIBE SELECT * FROM ddl_raw").fetchall()
        raw_cols = [str(r[0]) for r in desc_rows]
        raw_cols_lower = {c.lower(): c for c in raw_cols}

        select_exprs: list[str] = []
        kept_names_lower: set[str] = set()
        for col in raw_cols:
            low = col.lower()
            if low in banned_lower or low in override_lower:
                continue
            quoted = '"' + col.replace('"', '""') + '"'
            select_exprs.append(quoted)
            kept_names_lower.add(low)

        # Map common raw DDL Stata aliases when canonical target column is absent
        alias_map = (
            ("ddl_case_id", "case_id"),
            ("cino", "cnr"),
            ("type_name", "case_type"),
            ("disp_name", "disposal_nature"),
        )
        for src_low, dst_low in alias_map:
            if dst_low not in kept_names_lower and src_low in raw_cols_lower:
                src_q = '"' + raw_cols_lower[src_low].replace('"', '""') + '"'
                select_exprs.append(f"CAST({src_q} AS VARCHAR) AS {dst_low}")
                kept_names_lower.add(dst_low)

        if "state_code" in raw_cols_lower:
            st_col = '"' + raw_cols_lower["state_code"].replace('"', '""') + '"'
            st_expr = f"coalesce(nullif(trim(CAST({st_col} AS VARCHAR)), ''), 'UNKNOWN')"
        elif "state" in raw_cols_lower:
            st_col = '"' + raw_cols_lower["state"].replace('"', '""') + '"'
            st_expr = f"coalesce(nullif(trim(CAST({st_col} AS VARCHAR)), ''), 'UNKNOWN')"
        else:
            st_expr = "'UNKNOWN'"

        if "year" in raw_cols_lower:
            yr_col = '"' + raw_cols_lower["year"].replace('"', '""') + '"'
            yr_expr = f"try_cast({yr_col} AS INTEGER)"
        elif "decision_date" in raw_cols_lower:
            dd_col = '"' + raw_cols_lower["decision_date"].replace('"', '""') + '"'
            yr_expr = f"try_cast(substr(CAST({dd_col} AS VARCHAR), 1, 4) AS INTEGER)"
        else:
            yr_expr = "CAST(NULL AS INTEGER)"

        select_exprs.extend(
            [
                "FALSE AS commercial_safe",
                "'CC-BY-NC-SA-4.0' AS license_spdx",
                "'non_commercial_only' AS terms_status",
                "'ddl_81m' AS source_id",
                f"{st_expr} AS _part_state_raw",
                f"{yr_expr} AS _part_year_val",
            ]
        )

        con.execute(
            f"CREATE OR REPLACE TEMP VIEW ddl_clean AS SELECT {', '.join(select_exprs)} FROM ddl_raw"
        )
        distinct_pairs = con.execute(
            "SELECT DISTINCT _part_state_raw, _part_year_val FROM ddl_clean "
            "ORDER BY _part_state_raw, _part_year_val NULLS LAST"
        ).fetchall()

        # Group by normalized (state_code, year) so variants like 'Delhi' and 'DL' merge cleanly
        grouped_raw_states: dict[tuple[str, int | None], list[str]] = defaultdict(list)
        for st_raw, yr_raw in distinct_pairs:
            st_str = str(st_raw or "UNKNOWN")
            norm_st = normalize_jurisdiction(st_str) or st_str
            safe_st = re.sub(r"[^A-Za-z0-9_-]", "_", norm_st.strip().upper()) or "UNKNOWN"
            yr_int = int(yr_raw) if yr_raw is not None and int(yr_raw) > 0 else None
            grouped_raw_states[(safe_st, yr_int)].append(st_str)

        order_cols = [
            c
            for c in ("year", "decision_date", "case_id")
            if c in kept_names_lower
        ]
        order_sql = (
            " ORDER BY " + ", ".join(f"{c} DESC NULLS LAST" for c in order_cols)
            if order_cols
            else ""
        )

        for (st_norm, yr_int), raw_st_list in sorted(
            grouped_raw_states.items(), key=lambda kv: (kv[0][0], kv[0][1] or 0)
        ):
            if yr_int is not None:
                rel_key = f"parquet/district_court/state={st_norm}/year={yr_int}.parquet"
                yr_cond = f"_part_year_val = {yr_int}"
                y_min, y_max = yr_int, yr_int
            else:
                rel_key = f"parquet/district_court/state={st_norm}.parquet"
                yr_cond = "(_part_year_val IS NULL OR _part_year_val <= 0)"
                y_min, y_max = 2010, 2018

            fpath = root_dir / rel_key
            fpath.parent.mkdir(parents=True, exist_ok=True)
            st_in_sql = ", ".join(_sql_lit(s) for s in raw_st_list)
            escaped_out = str(fpath).replace("'", "''")
            state_override_sql = (
                " REPLACE (" + _sql_lit(st_norm) + " AS state_code)"
                if "state_code" in kept_names_lower
                else ""
            )
            con.execute(
                f"COPY (SELECT * EXCLUDE (_part_state_raw, _part_year_val){state_override_sql} "
                f"FROM ddl_clean WHERE _part_state_raw IN ({st_in_sql}) AND {yr_cond}{order_sql}) "
                f"TO '{escaped_out}' (FORMAT PARQUET, COMPRESSION ZSTD)"
            )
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


def compact_hc_streaming(
    staged_dir: Path | str,
    out_dir: Path | str,
    *,
    public_base_url: str | None = None,
    memory_limit: str = "512MB",
    threads: int = 2,
) -> list[dict[str, Any]]:
    """Zero-OOM DuckDB streaming compactor for staged High Court Parquet files."""
    staged = Path(staged_dir)
    if not staged.is_dir():
        return []
    parquet_files = sorted(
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
    if not parquet_files:
        return []

    root_dir = Path(out_dir)
    partitions: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="nyaya-pq-duckdb-") as tmp_dir:
        con = duckdb.connect(":memory:")
        try:
            con.execute(f"SET memory_limit={_sql_lit(memory_limit)}")
            con.execute(f"SET threads={max(1, int(threads))}")
            con.execute(f"SET temp_directory={_sql_lit(tmp_dir)}")
            con.execute("SET preserve_insertion_order=false")

            rel_sql = _build_staged_relation_sql(parquet_files, [])
            con.execute(f"CREATE OR REPLACE TEMP VIEW hc_raw AS {rel_sql}")
            desc_rows = con.execute("DESCRIBE SELECT * FROM hc_raw").fetchall()
            raw_cols = [str(r[0]) for r in desc_rows]
            raw_cols_lower = {c.lower(): c for c in raw_cols}

            c_col = (
                _sql_ident(raw_cols_lower["court_code"])
                if "court_code" in raw_cols_lower
                else "'7_26'"
            )
            yr_expr = (
                f"coalesce(try_cast({_sql_ident(raw_cols_lower['year'])} AS INTEGER), 2024)"
                if "year" in raw_cols_lower
                else "2024"
            )
            select_exprs = [
                _sql_ident(c)
                for c in raw_cols
                if c.lower() != "commercial_safe"
            ]
            select_exprs.extend(
                [
                    "TRUE AS commercial_safe",
                    f"replace(coalesce(CAST({c_col} AS VARCHAR), '7_26'), '~', '_') AS _hc_court_norm",
                    f"CASE WHEN {yr_expr} <= 0 THEN 'unknown' ELSE CAST(({yr_expr} // 10) * 10 AS VARCHAR) || 's' END AS _hc_decade",
                    f"{yr_expr} AS _hc_year_val",
                ]
            )
            con.execute(
                f"CREATE OR REPLACE TEMP VIEW hc_clean AS SELECT {', '.join(select_exprs)} FROM hc_raw"
            )
            groups = con.execute(
                "SELECT _hc_court_norm, _hc_decade, min(_hc_year_val), max(_hc_year_val) "
                "FROM hc_clean GROUP BY 1, 2 ORDER BY 1, 2"
            ).fetchall()

            order_cols = [c for c in ("year", "decision_date") if c in raw_cols_lower]
            order_sql = (
                " ORDER BY " + ", ".join(f"{c} DESC NULLS LAST" for c in order_cols)
                if order_cols
                else ""
            )
            cname_expr = (
                f"max({_sql_ident(raw_cols_lower['court_name'])})"
                if "court_name" in raw_cols_lower
                else "''"
            )

            for c_norm, dec_label, y_min, y_max in groups:
                safe_c = re.sub(r"[^A-Za-z0-9_-]", "_", str(c_norm))
                rel_key = f"parquet/high_court/court={safe_c}/decade={dec_label}.parquet"
                fpath = root_dir / rel_key
                fpath.parent.mkdir(parents=True, exist_ok=True)
                escaped_out = str(fpath).replace("'", "''")
                c_override = (
                    f" REPLACE ({_sql_lit(str(c_norm))} AS court_code)"
                    if "court_code" in raw_cols_lower
                    else ""
                )
                con.execute(
                    f"COPY (SELECT * EXCLUDE (_hc_court_norm, _hc_decade, _hc_year_val){c_override} "
                    f"FROM hc_clean WHERE _hc_court_norm = {_sql_lit(str(c_norm))} "
                    f"AND _hc_decade = {_sql_lit(str(dec_label))}{order_sql}) "
                    f"TO '{escaped_out}' (FORMAT PARQUET, COMPRESSION ZSTD)"
                )
                cnt_row = con.execute(
                    f"SELECT count(*) FROM read_parquet('{escaped_out}')"
                ).fetchone()
                cname_row = con.execute(
                    f"SELECT {cname_expr} FROM hc_clean WHERE _hc_court_norm = {_sql_lit(str(c_norm))} "
                    f"AND _hc_decade = {_sql_lit(str(dec_label))}"
                ).fetchone()
                row_cnt = int(cnt_row[0]) if cnt_row else 0
                if row_cnt <= 0:
                    fpath.unlink(missing_ok=True)
                    continue
                partitions.append(
                    {
                        "court_code": str(c_norm),
                        "court_name": str(cname_row[0] or "") if cname_row else "",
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


def build_compacted_parquets(
    out_dir: Path | str,
    *,
    input_data: IngestInputBundle | None = None,
    commercial_safe_only: bool = False,
    public_base_url: str | None = None,
    ddl_staged_dir: Path | str | None = None,
    hc_staged_dir: Path | str | None = None,
) -> Path:
    """Compact raw records into the 5 canonical ZSTD Parquet layouts and emit `manifest.json`."""
    bundle = input_data or create_mini_ingest_input()
    root_dir = Path(out_dir)
    pq_root = root_dir / "parquet"
    pq_root.mkdir(parents=True, exist_ok=True)

    datasets: dict[str, dict[str, Any]] = {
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
        fpath = root_dir / rel_key
        row_cnt = _write_zstd_parquet(rows, fpath, schema=schema)
        years = [int(r["year"]) for r in rows if r.get("year") is not None and int(r["year"]) > 0]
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
        datasets[dataset_name]["partitions"].append(part)
        datasets[dataset_name]["row_count"] += row_cnt

    # 1. High Court: streaming DuckDB compaction when hc_staged_dir is given, else in-memory bundle
    if hc_staged_dir is not None:
        hc_parts = compact_hc_streaming(
            hc_staged_dir,
            root_dir,
            public_base_url=public_base_url,
        )
        datasets["high_court"]["partitions"].extend(hc_parts)
        datasets["high_court"]["row_count"] += sum(int(p["rows"]) for p in hc_parts)
    else:
        merged_hc = dedupe_and_merge_hc_rows(bundle.hc_web_rows, bundle.hc_mobile_rows)
        hc_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for r in merged_hc:
            c_code = str(r.get("court_code") or "7_26")
            yr = int(r.get("year") or 2024)
            decade = _decade_label(yr)
            hc_groups[(c_code, decade)].append(
                {
                    "case_id": str(r["case_id"]),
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
                    "bench_strength": int(r.get("bench_strength") or 1),
                    "decision_date": str(r.get("decision_date") or ""),
                    "year": yr,
                    "disposal_nature": str(r.get("disposal_nature") or ""),
                    "case_type": str(r.get("case_type") or ""),
                    "act": str(r.get("act") or ""),
                    "commercial_safe": True,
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
    if not commercial_safe_only:
        if ddl_staged_dir is not None:
            ddl_parts = compact_ddl_streaming(
                ddl_staged_dir,
                root_dir,
                public_base_url=public_base_url,
            )
            datasets["district_court"]["partitions"].extend(ddl_parts)
            datasets["district_court"]["row_count"] += sum(int(p["rows"]) for p in ddl_parts)
        elif bundle.ddl_district_rows:
            sanitized_ddl = sanitize_ddl_district_rows(bundle.ddl_district_rows)
            ddl_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for r in sanitized_ddl:
                st = str(r.get("state_code") or "MH")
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
    trib_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in bundle.tribunal_rows:
        forum = str(r.get("forum_code") or r.get("court_code") or "NCLAT")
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
                "year": int(r.get("year") or 0),
                "disposal_nature": str(r.get("disposal_nature") or ""),
                "case_type": str(r.get("case_type") or ""),
                "act": str(r.get("act") or ""),
                "commercial_safe": bool(r.get("commercial_safe", True)),
            }
        )
    for forum, grp_rows in sorted(trib_groups.items()):
        rel_key = f"parquet/tribunal/forum={forum}.parquet"
        _add_partition("tribunal", rel_key, grp_rows, {"forum_code": forum}, schema=_TRIBUNAL_SCHEMA)

    # 4. Supreme Court metadata mirror
    sc_meta_rows = [
        {
            "case_id": str(r["case_id"]),
            "court_code": "SCI",
            "court_name": "Supreme Court of India",
            "neutral_citation": str(r.get("neutral_citation") or ""),
            "air_citation": str(r.get("air_citation") or ""),
            "scc_citation": str(r.get("scc_citation") or ""),
            "title": str(r.get("title") or ""),
            "judge": str(r.get("author_judge") or r.get("judge_coram") or ""),
            "bench_strength": int(r.get("bench_strength") or 1),
            "decision_date": str(r.get("decision_date") or ""),
            "year": int(r.get("year") or 2020),
            "disposal_nature": str(r.get("disposal_nature") or ""),
            "case_type": str(r.get("case_type") or ""),
            "act": str((r.get("acts_cited") or ["Constitution"])[0]),
            "commercial_safe": True,
        }
        for r in bundle.sc_judgments
    ]
    _add_partition(
        "supreme_court",
        "parquet/supreme_court/sc_metadata.parquet",
        sc_meta_rows,
        {"court_code": "SCI", "year_min": 1950, "year_max": 2026},
        schema=_SC_SCHEMA,
    )

    # 5. Regulator
    reg_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in bundle.regulator_order_rows:
        reg_code = str(r.get("regulator_code") or r.get("court_code") or "SEBI")
        reg_groups[reg_code].append(
            {
                "case_id": str(r.get("case_id") or ""),
                "regulator_code": reg_code,
                "court_code": str(r.get("court_code") or reg_code),
                "court_name": str(r.get("court_name") or reg_code),
                "title": str(r.get("title") or ""),
                "decision_date": str(r.get("decision_date") or ""),
                "year": int(r.get("year") or 0),
                "disposal_nature": str(r.get("disposal_nature") or ""),
                "case_type": str(r.get("case_type") or ""),
                "act": str(r.get("act") or ""),
                "commercial_safe": bool(r.get("commercial_safe", True)),
            }
        )
    for reg_code, grp_rows in sorted(reg_groups.items()):
        rel_key = f"parquet/regulator/body={reg_code}.parquet"
        _add_partition("regulator", rel_key, grp_rows, {"regulator_code": reg_code}, schema=_REGULATOR_SCHEMA)

    manifest_dict = {
        "schema_version": "2.0",
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "datasets": datasets,
    }
    manifest_json = json.dumps(manifest_dict, indent=2)
    root_manifest = root_dir / "manifest.json"
    root_manifest.write_text(manifest_json, encoding="utf-8")
    (pq_root / "manifest.json").write_text(manifest_json, encoding="utf-8")
    return root_manifest
