"""DuckDB + httpfs compacted ZSTD Parquet reader and AnalyticsEngine."""

from __future__ import annotations

import logging
import math
import re
import threading
from collections import OrderedDict
from collections.abc import Sequence
from datetime import date as Date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import duckdb

from ..citations import (
    court_code_variants,
    court_display_name,
    normalize_jurisdiction,
    parse_single_citation,
)
from ..config import Settings
from ..exceptions import (
    InvalidFilter,
    QueryTimeout,
    QueryTooBroad,
    StorageUnavailable,
)
from ..limits import (
    MAX_FILTER_LENGTH,
    MAX_IDENTIFIER_LENGTH,
    MAX_LIMIT,
    MAX_OFFSET,
    MAX_SCORING_TOKENS,
    validate_string_list,
)
from ..models import (
    AnalyticsBucket,
    AnalyticsResult,
    AnalyticsTier,
    JudgmentCard,
    SourceProvenance,
)
from .manifest import (
    MAX_RESOLVED_PARTITIONS,
    CorpusManifest,
    PartitionEntry,
    _court_filter_keys,
    _match_court,
    resolve_partitions,
)
from .sqlite_store import _distinct_lower, _extract_fts_tokens

log = logging.getLogger(__name__)

_ANALYTICS_DATASET_MAP: dict[str, str] = {
    "sc": "supreme_court",
    "supreme_court": "supreme_court",
    "hc": "high_court",
    "high_court": "high_court",
    "district": "district_court",
    "district_court": "district_court",
    "tribunal": "tribunal",
    "regulator": "regulator",
}

# Note: CorpusCounts.regulators counts regulator bodies from SQLite acts, not order rows.
_MANIFEST_COUNT_MAP: dict[str, str] = {
    "supreme_court": "sc_judgments",
    "high_court": "hc_judgments",
    "tribunal": "tribunal_orders",
    "district_court": "district_court_records",
}

_ALLOWED_GROUP_BY: dict[str, str] = {
    "court": "court_name",
    "court_tier": "court_code",
    "bench": "bench",
    "year": "CAST(year AS VARCHAR)",
    "disposal_nature": "disposal_nature",
    "act": "act",
    "case_type": "case_type",
    "judge": "judge",
    "state": "state_code",
    "district": "district",
    "regulator": "regulator_code",
}


# Query tokens that switch the High Court title search to the anticipatory-bail signal regex.
_ANTICIPATORY_BAIL_TOKENS: tuple[str, ...] = ("anticipatory", "bail")
# RE2 pattern over the lower-cased title/case-type/act haystack. Deliberately distinct from
# lexical_engine._ANTICIPATORY_BAIL_SIGNAL_RE (Python `re`, `\b` anchors, different haystack):
# the two dialects are not interchangeable, so they are not shared.
_ANTICIPATORY_BAIL_REGEX = (
    r"(?:(?:^|[^a-z0-9])anticipatory(?:$|[^a-z0-9])|(?:^|[^a-z0-9])pre[- ]?arrest(?:$|[^a-z0-9])|apprehending\s+arrest|(?:^|[^a-z0-9])(?:aba|abail)(?:$|[^a-z0-9])|(?:^|[^a-z0-9])crm\s*\(\s*a\s*\)|(?:^|[^a-z0-9])a\.?\s*b\.?\s*a\.?(?:\s*[/.-]\s*\d|\s+no\.?\s*\d|\s+\d)|(?:^|[^a-z0-9])ab(?:\s*[/.-]\s*\d|\s+no\.?\s*\d|\s+\d)|(?:cr\.?\s*p\.?\s*c\.?|bnss|s\.?|sec\.?|section)\s*(?:438|482)(?:$|[^a-z0-9]))"
)

_GROUP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[/\\])court=([^/\\]+)"),
    re.compile(r"(?:^|[/\\])state=([^/\\]+)"),
    re.compile(r"(?:^|[/\\])forum=([^/\\]+)"),
    re.compile(r"(?:^|[/\\])(?:regulator|body)=([^/\\]+)"),
)
_YEAR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[/\\])year=(\d{4})"),
    re.compile(r"(?:^|[/\\])decade=(\d{4})s?"),
)


def _count_matching_manifest_partitions(
    ds_meta: Any,
    *,
    court: str | list[str] | None = None,
    state: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
) -> int:
    """Count manifest partitions matching prune filters without the MAX_RESOLVED_PARTITIONS cap."""
    if ds_meta is None:
        return 0
    court_keys = _court_filter_keys(court)
    norm_state = normalize_jurisdiction(state)
    count = 0
    for part in ds_meta.partitions:
        if court_keys is not None and not _match_court(part.court_code or part.court_name, court_keys):
            continue
        if norm_state is not None and (part.state_code or "").lower() != norm_state.lower():
            continue
        if year_from is not None and part.year_max is not None and part.year_max < year_from:
            continue
        if year_to is not None and part.year_min is not None and part.year_min > year_to:
            continue
        count += 1
    return count


def _select_diverse_partitions(
    partitions: Sequence[str],
    max_partitions: int = 24,
    *,
    manifest_partitions: Sequence[PartitionEntry] | None = None,
) -> list[str]:
    """Select up to ``max_partitions`` URIs round-robin across courts/groups, newest year first."""
    if len(partitions) <= max_partitions:
        return list(partitions)

    by_suffix: list[tuple[str, PartitionEntry]] = []
    if manifest_partitions:
        for p in manifest_partitions:
            by_suffix.append((p.s3_key.replace("\\", "/"), p))

    grouped: dict[str, list[tuple[int, str]]] = {}
    for uri in partitions:
        norm_uri = uri.replace("\\", "/")
        group_key: str | None = None
        year_val = 0

        for s3_key, p in by_suffix:
            if norm_uri == p.public_url or norm_uri.endswith(s3_key):
                group_key = p.court_code or p.state_code or p.forum_code or p.regulator_code
                year_val = int(p.year_max or p.year_min or 0)
                break

        if not group_key:
            for pat in _GROUP_PATTERNS:
                m = pat.search(norm_uri)
                if m:
                    group_key = m.group(1)
                    break
        if not group_key:
            group_key = norm_uri

        if year_val == 0:
            for pat in _YEAR_PATTERNS:
                m = pat.search(norm_uri)
                if m:
                    year_val = int(m.group(1))
                    break

        grouped.setdefault(group_key, []).append((year_val, uri))

    for items in grouped.values():
        items.sort(key=lambda pair: pair[0], reverse=True)

    selected: list[str] = []
    group_queues = list(grouped.values())
    idx = 0
    while len(selected) < max_partitions:
        progressed = False
        for items in group_queues:
            if idx < len(items):
                selected.append(items[idx][1])
                progressed = True
                if len(selected) >= max_partitions:
                    break
        if not progressed:
            break
        idx += 1
    return selected


def normalize_duckdb_endpoint(endpoint: str) -> tuple[str, bool]:
    """Strip scheme from S3 endpoint for DuckDB CREATE SECRET and infer USE_SSL."""
    raw = endpoint.strip()
    parsed = urlsplit(raw)
    if parsed.scheme:
        host = (parsed.netloc or parsed.path).rstrip("/")
        use_ssl = parsed.scheme.lower() == "https"
        return host, use_ssl
    return raw.rstrip("/"), True


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


_LIKE_ESCAPE_CHAR = "!"


def _like_escape(value: str) -> str:
    """Escape SQL LIKE metacharacters so user text is matched literally.

    Pair with ``ESCAPE '!'`` in the predicate (chosen over backslash so the
    same helper works for DuckDB and SQLite).
    """
    return (
        value.replace(_LIKE_ESCAPE_CHAR, _LIKE_ESCAPE_CHAR * 2)
        .replace("%", f"{_LIKE_ESCAPE_CHAR}%")
        .replace("_", f"{_LIKE_ESCAPE_CHAR}_")
    )


def _bounded_filter(value: str | None, field: str) -> str | None:
    """Reject a free-text filter longer than the model-layer cap."""
    if value is None:
        return None
    text = str(value)
    if len(text) > MAX_FILTER_LENGTH:
        raise InvalidFilter(
            f"{field} too long ({len(text)} chars); maximum is {MAX_FILTER_LENGTH}.",
            kind=field,
            hint=f"Shorten {field} to at most {MAX_FILTER_LENGTH} characters.",
        )
    return text


def _cnr_year_is_plausible(identifier: str) -> bool:
    """True only when a CNR's trailing year is in the plausible corpus range."""
    try:
        year = int(identifier[-4:])
    except (TypeError, ValueError):
        return False
    return 1950 <= year <= 2030


def build_s3_secret_sql(settings: Settings) -> str | None:
    """Build scoped DuckDB S3 secret DDL for Tigris/Railway or MinIO buckets."""
    if not settings.has_bucket_config:
        return None
    assert settings.bucket_endpoint is not None
    assert settings.bucket_name is not None
    endpoint, use_ssl = normalize_duckdb_endpoint(settings.bucket_endpoint)
    key_id = settings.bucket_access_key_id or ""
    secret = settings.bucket_secret_access_key or ""
    region = settings.bucket_region or "auto"
    url_style = settings.bucket_url_style or "vhost"
    scope = f"s3://{settings.bucket_name}"
    return (
        "CREATE OR REPLACE SECRET nyaya_bucket ("
        "TYPE s3, PROVIDER config, "
        f"KEY_ID {_sql_literal(key_id)}, "
        f"SECRET {_sql_literal(secret)}, "
        f"REGION {_sql_literal(region)}, "
        f"ENDPOINT {_sql_literal(endpoint)}, "
        f"URL_STYLE {_sql_literal(url_style)}, "
        f"USE_SSL {'true' if use_ssl else 'false'}, "
        f"SCOPE {_sql_literal(scope)}"
        ")"
    )


_HC_CASE_ID_RE = re.compile(r"^hc:(\d{4}):([A-Za-z0-9_~-]+):(.+)$")
_CNR_16_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{2}\d{12}$")
_DIGITS_COURT_CODE_RE = re.compile(r"^\d+[_~]\d+$")
_NON_TRIBUNAL_CIT_KINDS = frozenset(
    {
        "sc_neutral",
        "air",
        "scc",
        "scr",
        "other_reporter",
        "statute_section",
        "constitution_article",
        "constitution_schedule",
        "cpc_order_rule",
        "regulation_clause",
        "constitution_amendment",
    }
)


def _enrich_court_name(row_dict: dict[str, Any]) -> dict[str, Any]:
    c_code = row_dict.get("court_code")
    c_name = str(row_dict.get("court_name") or "").strip()
    if (
        not c_name
        or (c_code is not None and c_name.lower() == str(c_code).strip().lower())
        or _DIGITS_COURT_CODE_RE.match(c_name)
    ):
        resolved_name = court_display_name(str(c_code) if c_code is not None else c_name)
        if resolved_name:
            row_dict["court_name"] = resolved_name
    return row_dict


def _interleave_by_court(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Round-robin interleave judgment rows by ``court_code`` preserving per-court order."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = str(row.get("court_code") or "")
        grouped.setdefault(key, []).append(row)
    queues = list(grouped.values())
    interleaved: list[dict[str, Any]] = []
    idx = 0
    while True:
        progressed = False
        for q in queues:
            if idx < len(q):
                interleaved.append(q[idx])
                progressed = True
        if not progressed:
            break
        idx += 1
    return interleaved


_SCHEMA_CACHE_MAX = 64


class DuckDBStore:
    """Bounded-memory, timeout-guarded DuckDB Parquet query & analytics engine."""

    def __init__(
        self,
        *,
        manifest: CorpusManifest | None = None,
        settings: Settings | None = None,
        base_dir: Path | None = None,
        temp_dir: Path | None = None,
        offline_only: bool = False,
        default_commercial_safe_only: bool = False,
        query_timeout_s: float = 10.0,
    ) -> None:
        self.manifest = manifest
        self.settings = settings
        self.base_dir = base_dir or (settings.data_dir if settings else None)
        self.temp_dir = temp_dir or (
            (settings.cache_dir / "duckdb_tmp") if settings else Path.home() / ".cache" / "nyaya" / "duckdb_tmp"
        )
        self.offline_only = settings.offline_only if settings else offline_only
        self.default_commercial_safe_only = (
            settings.commercial_safe_only if settings else default_commercial_safe_only
        )
        self.query_timeout_s = query_timeout_s
        self._lock = threading.Lock()
        self._local = threading.local()
        self._con: duckdb.DuckDBPyConnection | None = None
        self._secret_configured = False
        self._schema_cache: OrderedDict[tuple[str, tuple[str, ...]], set[str]] = OrderedDict()

    def _effective_cs(self, commercial_safe_only: bool | None) -> bool:
        return (
            self.default_commercial_safe_only
            if commercial_safe_only is None
            else bool(commercial_safe_only)
        )

    def _connect(self, *, require_httpfs: bool = False) -> duckdb.DuckDBPyConnection:
        if self._con is not None:
            if require_httpfs:
                self._ensure_httpfs(self._con)
            return self._con

        self.temp_dir.mkdir(parents=True, exist_ok=True)
        con = duckdb.connect(":memory:")
        try:
            ext_dir = self.settings.duckdb_ext_dir if self.settings else None
            if ext_dir is not None:
                con.execute(f"SET extension_directory={_sql_literal(str(ext_dir))}")
            con.execute("SET autoinstall_known_extensions=false")
            con.execute("SET autoload_known_extensions=false")
            con.execute("SET memory_limit='256MB'")
            con.execute("SET threads=2")
            con.execute(f"SET temp_directory={_sql_literal(str(self.temp_dir))}")
            con.execute("SET max_temp_directory_size='192MB'")
            con.execute("SET preserve_insertion_order=false")
            if ext_dir is not None or require_httpfs:
                self._ensure_httpfs(con)
        except duckdb.Error as exc:
            con.close()
            log.error("DuckDB runtime initialization failed: %s", exc, exc_info=True)
            raise StorageUnavailable(
                "Parquet cold-tier runtime is unavailable.",
                degraded_capabilities=["parquet_cold"],
                hint="Check the DuckDB extension directory and bucket configuration.",
            ) from exc
        self._con = con
        return con

    def _ensure_httpfs(self, con: duckdb.DuckDBPyConnection) -> None:
        con.execute("LOAD httpfs")
        con.execute("SET http_timeout=8000")
        con.execute("SET http_retries=2")
        if self.settings and not self._secret_configured and not self.offline_only:
            secret_sql = build_s3_secret_sql(self.settings)
            if secret_sql:
                con.execute(secret_sql)
                self._secret_configured = True

    def _execute_with_timeout(
        self,
        sql: str,
        params: list[Any] | None = None,
        *,
        require_httpfs: bool = False,
    ) -> tuple[list[str], list[tuple[Any, ...]]]:
        with self._lock:
            con = self._connect(require_httpfs=require_httpfs)
            timer = threading.Timer(self.query_timeout_s, con.interrupt)
            timer.daemon = True
            timer.start()
            try:
                cur = con.execute(sql, params or [])
                cols = [d[0] for d in cur.description] if cur.description else []
                rows = cur.fetchall()
                return cols, rows
            except duckdb.InterruptException as exc:
                raise QueryTimeout(
                    f"Parquet query exceeded {self.query_timeout_s:.1f}s timeout.",
                    hint="Narrow court, state, year_from/year_to, or judge filters.",
                ) from exc
            except duckdb.Error as exc:
                # DuckDB errors quote parquet/s3 URIs and local paths; keep the
                # detail in the server log and return a stable client message.
                log.error(
                    "DuckDB query failed (request may reference remote parquet): %s",
                    exc,
                    exc_info=True,
                )
                raise StorageUnavailable(
                    "Parquet storage query failed.",
                    degraded_capabilities=["parquet_cold"],
                    hint="Retry later or narrow the court/state/year filters.",
                ) from exc
            finally:
                timer.cancel()

    def _describe_partitions(
        self,
        dataset: str,
        partitions: Sequence[str],
        *,
        require_httpfs: bool,
    ) -> set[str]:
        """Return unioned column names for ``partitions``, LRU-cached up to 64 entries."""
        if not partitions:
            return set()
        key = (dataset, tuple(partitions))
        with self._lock:
            cached = self._schema_cache.get(key)
            if cached is not None:
                self._schema_cache.move_to_end(key)
                return set(cached)

        pq_list = ", ".join(_sql_literal(p) for p in partitions)
        _, desc_rows = self._execute_with_timeout(
            f"DESCRIBE SELECT * FROM read_parquet([{pq_list}], union_by_name=true)",
            require_httpfs=require_httpfs,
        )
        cols_set = {str(r[0]) for r in desc_rows}
        with self._lock:
            self._schema_cache[key] = set(cols_set)
            self._schema_cache.move_to_end(key)
            while len(self._schema_cache) > _SCHEMA_CACHE_MAX:
                self._schema_cache.popitem(last=False)
        return cols_set

    def _validate_breadth(
        self,
        dataset: str,
        *,
        cnr: str | None = None,
        court: str | list[str] | None = None,
        state: str | None = None,
        judge: str | None = None,
        act: str | None = None,
        party: str | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
    ) -> None:
        narrow_year = (
            year_from is not None
            and year_to is not None
            and 0 <= (year_to - year_from) <= 5
        )
        # Only filters that actually prune Parquet partitions count. Free-text
        # act/judge/party predicates become leading-wildcard LIKE scans and do
        # not reduce the partition set, so they must not satisfy the guard.
        if dataset == "high_court":
            selective = bool(cnr) or bool(court) or bool(state) or narrow_year
            if not selective:
                raise QueryTooBroad(
                    "High Court ~20.9M-record scan requires at least one partition-narrowing "
                    "filter (court, state, cnr, or year window <= 5 years).",
                    hint="Pass court='7_26', state='MH', a specific CNR, or year_from/year_to within 5 years.",
                )
        elif dataset == "district_court":
            # court does not prune district partitions (they are keyed by state);
            # only state, cnr, or a <=5-year window reduce the scan.
            selective = bool(cnr) or bool(state) or narrow_year
            if not selective:
                raise QueryTooBroad(
                    "District Court ~80.9M-record scan requires state, a specific CNR, or a <=5-year year window.",
                    hint="Pass state='MH' or year_from/year_to within 5 years.",
                )
        elif dataset == "all":
            selective = bool(cnr) or bool(court) or bool(state) or narrow_year
            if not selective:
                raise QueryTooBroad(
                    "Analytics across all datasets is too broad; supply a partition-narrowing filter "
                    "or select a specific court_tier/dataset.",
                    hint="Pass court_tier='high_court' with court/year filters.",
                )

    def search_judgments(
        self,
        *,
        tier: str = "high_court",
        query: str | None = None,
        cnr: str | None = None,
        court: str | list[str] | None = None,
        state: str | None = None,
        bench: str | None = None,
        judge: str | None = None,
        party: str | None = None,
        act: str | None = None,
        disposal_nature: str | None = None,
        case_type: str | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        limit: int = 25,
        offset: int = 0,
        commercial_safe_only: bool | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        if self.manifest is None:
            return [], 0
        dataset = _ANALYTICS_DATASET_MAP.get(tier, tier)
        cs_only = self._effective_cs(commercial_safe_only)
        court_values = validate_string_list(court, field="court") if court is not None else None
        judge = _bounded_filter(judge, "judge")
        act = _bounded_filter(act, "act")
        party = _bounded_filter(party, "party")
        bench = _bounded_filter(bench, "bench")
        disposal_nature = _bounded_filter(disposal_nature, "disposal_nature")
        case_type = _bounded_filter(case_type, "case_type")
        state = _bounded_filter(state, "state")
        try:
            year_from = int(year_from) if year_from is not None else None
            year_to = int(year_to) if year_to is not None else None
        except (TypeError, ValueError):
            raise InvalidFilter(
                "year_from/year_to must be integers.",
                kind="year",
                hint="Pass four-digit years.",
            ) from None
        limit = max(1, min(int(limit), MAX_LIMIT))
        offset = max(0, min(int(offset), MAX_OFFSET))

        # Check license BEFORE breadth check so NC block is unambiguous
        if dataset == "district_court":
            resolve_partitions(
                self.manifest,
                dataset,
                state=state,
                year_from=year_from,
                year_to=year_to,
                commercial_safe_only=cs_only,
                base_dir=self.base_dir,
                s3_bucket=self.settings.bucket_name if self.settings else None,
                offline_only=self.offline_only,
            )

        self._validate_breadth(
            dataset,
            cnr=cnr,
            court=court,
            state=state,
            judge=judge,
            act=act,
            party=party,
            year_from=year_from,
            year_to=year_to,
        )

        ds_meta = self.manifest.datasets.get(dataset)
        raw_partitions = resolve_partitions(
            self.manifest,
            dataset,
            court=None if dataset == "district_court" else court_values,
            state=state,
            year_from=year_from,
            year_to=year_to,
            commercial_safe_only=cs_only,
            base_dir=self.base_dir,
            s3_bucket=self.settings.bucket_name if self.settings else None,
            offline_only=self.offline_only,
        )
        max_search_partitions = 24
        partitions = _select_diverse_partitions(
            raw_partitions,
            max_partitions=max_search_partitions,
            manifest_partitions=ds_meta.partitions if ds_meta else None,
        )
        total_matching_partitions = (
            max(
                len(raw_partitions),
                _count_matching_manifest_partitions(
                    ds_meta,
                    court=None if dataset == "district_court" else court_values,
                    state=state,
                    year_from=year_from,
                    year_to=year_to,
                ),
            )
            if len(raw_partitions) >= MAX_RESOLVED_PARTITIONS
            else len(raw_partitions)
        )
        self._local.last_search_partition_info = (
            len(partitions),
            total_matching_partitions,
            max_search_partitions,
        )
        if not partitions:
            return [], 0

        require_httpfs = any(p.startswith(("s3://", "http://", "https://")) for p in partitions)
        pq_list = ", ".join(_sql_literal(p) for p in partitions)
        cols_set = self._describe_partitions(dataset, partitions, require_httpfs=require_httpfs)
        where = ["1=1"]
        params: list[Any] = []
        if cs_only and "commercial_safe" in cols_set:
            where.append("commercial_safe = true")
        if cnr:
            if "cnr" in cols_set:
                where.append("upper(coalesce(cast(cnr AS VARCHAR), '')) = upper(?)")
                params.append(cnr.strip())
            else:
                where.append("1=0")
        if state:
            norm_st = normalize_jurisdiction(state) or state.strip()
            st_cols = [c for c in ("state_code", "state") if c in cols_set]
            if st_cols:
                st_sub: list[str] = []
                for sc in st_cols:
                    st_sub.append(
                        f"(lower(coalesce(cast({sc} AS VARCHAR), '')) = lower(?) "
                        f"OR lower(coalesce(cast({sc} AS VARCHAR), '')) = lower(?))"
                    )
                    params.extend([norm_st, state.strip()])
                where.append("(" + " OR ".join(st_sub) + ")")
        if court_values:
            c_sub: list[str] = []
            has_c_code = "court_code" in cols_set
            has_c_name = "court_name" in cols_set
            has_dist = "district" in cols_set
            for c in court_values:
                for variant in court_code_variants(c):
                    v_sub: list[str] = []
                    if has_c_code:
                        v_sub.append("lower(coalesce(cast(court_code AS VARCHAR), '')) = lower(?)")
                        params.append(variant)
                    if has_c_name:
                        v_sub.append("lower(coalesce(cast(court_name AS VARCHAR), '')) LIKE ? ESCAPE '!'")
                        params.append(f"%{_like_escape(variant.lower())}%")
                    if has_dist:
                        v_sub.append("lower(coalesce(cast(district AS VARCHAR), '')) LIKE ? ESCAPE '!'")
                        params.append(f"%{_like_escape(variant.lower())}%")
                    if v_sub:
                        c_sub.append("(" + " OR ".join(v_sub) + ")")
            if c_sub:
                where.append("(" + " OR ".join(c_sub) + ")")
            else:
                where.append("1=0")
        if bench and "bench" in cols_set:
            where.append("lower(coalesce(cast(bench AS VARCHAR), '')) LIKE ? ESCAPE '!'")
            params.append(f"%{_like_escape(bench.strip().lower())}%")
        if judge and "judge" in cols_set:
            where.append("lower(coalesce(cast(judge AS VARCHAR), '')) LIKE ? ESCAPE '!'")
            params.append(f"%{_like_escape(judge.strip().lower())}%")
        if party:
            plike = f"%{_like_escape(party.strip().lower())}%"
            p_cols = [c for c in ("title", "petitioner", "respondent") if c in cols_set]
            if p_cols:
                where.append(
                    "(" + " OR ".join(
                        f"lower(coalesce(cast({c} AS VARCHAR), '')) LIKE ? ESCAPE '!'" for c in p_cols
                    ) + ")"
                )
                params.extend([plike] * len(p_cols))
        if act and "act" in cols_set:
            where.append("lower(coalesce(cast(act AS VARCHAR), '')) LIKE ? ESCAPE '!'")
            params.append(f"%{_like_escape(act.strip().lower())}%")
        if disposal_nature and "disposal_nature" in cols_set:
            where.append("lower(coalesce(cast(disposal_nature AS VARCHAR), '')) LIKE ? ESCAPE '!'")
            params.append(f"%{_like_escape(disposal_nature.strip().lower())}%")
        if case_type and "case_type" in cols_set:
            where.append("lower(coalesce(cast(case_type AS VARCHAR), '')) LIKE ? ESCAPE '!'")
            params.append(f"%{_like_escape(case_type.strip().lower())}%")
        if year_from is not None and "year" in cols_set:
            where.append("try_cast(year AS INTEGER) >= ?")
            params.append(int(year_from))
        if year_to is not None and "year" in cols_set:
            where.append("try_cast(year AS INTEGER) <= ?")
            params.append(int(year_to))

        if query and query.strip():
            all_q_tokens, content_q_tokens = _extract_fts_tokens(query)
            # Bound the number of caller-driven regexp_matches() conjuncts: each
            # distinct token otherwise becomes a separate predicate evaluated
            # over every scanned partition while holding the shared DuckDB lock.
            q_tokens = _distinct_lower(content_q_tokens or all_q_tokens)[
                :MAX_SCORING_TOKENS
            ]
            if q_tokens:
                has_anticipatory_bail = all(t in q_tokens for t in _ANTICIPATORY_BAIL_TOKENS)
                text_cols = [
                    c
                    for c in ("title", "petitioner", "respondent", "case_type", "act", "disposal_nature")
                    if c in cols_set
                ]
                if text_cols:
                    concat_args = ", ".join(f"coalesce(cast({c} AS VARCHAR), '')" for c in text_cols)
                    haystack_expr = f"lower(concat_ws(' ', {concat_args}))"
                else:
                    haystack_expr = "lower(coalesce(cast(title AS VARCHAR), ''))"

                if has_anticipatory_bail:
                    where.append(f"regexp_matches({haystack_expr}, ?)")
                    params.append(_ANTICIPATORY_BAIL_REGEX)
                    remaining_tokens = [t for t in q_tokens if t not in _ANTICIPATORY_BAIL_TOKENS]
                else:
                    remaining_tokens = q_tokens

                for tok in remaining_tokens:
                    where.append(f"regexp_matches({haystack_expr}, ?)")
                    params.append(rf"(?:^|[^a-z0-9]){re.escape(tok)}(?:$|[^a-z0-9])")

        where_sql = " AND ".join(where)
        max_lim = 50 if dataset == "district_court" else 100
        limit = max(1, min(int(limit), max_lim))
        offset = max(0, int(offset))

        _, cnt_rows = self._execute_with_timeout(
            f"SELECT count(*) FROM read_parquet([{pq_list}], union_by_name=true) WHERE {where_sql}",
            params,
            require_httpfs=require_httpfs,
        )
        total = int(cnt_rows[0][0]) if cnt_rows else 0
        if total <= 0:
            return [], 0

        order_parts: list[str] = []
        if "year" in cols_set:
            order_parts.append("year DESC")
        if "decision_date" in cols_set:
            order_parts.append("decision_date DESC")
        order_clause = ", ".join(order_parts)
        order_sql = f" ORDER BY {order_clause}" if order_clause else ""

        use_hc_diversity = (
            dataset == "high_court"
            and court is None
            and "court_code" in cols_set
        )
        should_interleave = False
        cols: list[str] = []
        rows: list[tuple[Any, ...]] = []
        if use_hc_diversity and len(partitions) > 1:
            per_part = min(
                limit + offset,
                max(4, math.ceil((limit + offset) * 2 / max(1, len(partitions))) + 3),
            )
            chunk_size = 8
            for i in range(0, len(partitions), chunk_size):
                chunk = partitions[i : i + chunk_size]
                branches = [
                    f"(SELECT * FROM read_parquet([{_sql_literal(p)}], union_by_name=true) "
                    f"WHERE {where_sql}{order_sql} LIMIT {per_part})"
                    for p in chunk
                ]
                chunk_sql = " UNION ALL BY NAME ".join(branches)
                chunk_httpfs = any(
                    p.startswith(("s3://", "http://", "https://")) for p in chunk
                )
                c_cols, c_rows = self._execute_with_timeout(
                    chunk_sql,
                    params * len(chunk),
                    require_httpfs=chunk_httpfs,
                )
                if c_cols:
                    cols = c_cols
                rows.extend(c_rows)
            if len(rows) < min(limit + offset, total):
                cols, rows = self._execute_with_timeout(
                    f"SELECT * FROM read_parquet([{pq_list}], union_by_name=true) "
                    f"WHERE {where_sql}{order_sql} LIMIT ? OFFSET ?",
                    [*params, limit + offset, 0],
                    require_httpfs=require_httpfs,
                )
            should_interleave = True
        else:
            select_sql = (
                f"SELECT * FROM read_parquet([{pq_list}], union_by_name=true) "
                f"WHERE {where_sql}{order_sql} LIMIT ? OFFSET ?"
            )
            if use_hc_diversity:
                fetch_cap = min(total, max(limit + offset, 100))
                exec_params = [*params, fetch_cap, 0]
                should_interleave = True
            else:
                exec_params = [*params, limit, offset]
            cols, rows = self._execute_with_timeout(
                select_sql,
                exec_params,
                require_httpfs=require_httpfs,
            )
        results = [_enrich_court_name(dict(zip(cols, r))) for r in rows]
        if should_interleave:
            results = _interleave_by_court(results)[offset : offset + limit]
        return results, total

    def _manifest_as_of(self) -> Date:
        """Parse manifest.generated_at[:10] as Date, falling back to Date.today()."""
        if self.manifest is not None and self.manifest.generated_at:
            try:
                return Date.fromisoformat(self.manifest.generated_at[:10])
            except ValueError:
                pass
        return Date.today()

    def lookup_judgment_by_id(
        self,
        identifier: str,
        *,
        commercial_safe_only: bool | None = None,
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Look up a single HC or Tribunal judgment record from pruned Parquet partitions."""
        if self.manifest is None:
            return None, None
        ident = (identifier or "").strip()
        if not ident or len(ident) > MAX_IDENTIFIER_LENGTH:
            return None, None

        cs_only = self._effective_cs(commercial_safe_only)
        s3_bucket = self.settings.bucket_name if self.settings else None

        def _query_partitions(
            partitions: list[str],
            where_sql: str,
            params: list[Any],
        ) -> dict[str, Any] | None:
            if not partitions:
                return None
            # Defence in depth: never read more than the documented partition cap.
            partitions = partitions[:MAX_RESOLVED_PARTITIONS]
            require_httpfs = any(
                p.startswith(("s3://", "http://", "https://")) for p in partitions
            )
            cs_clause = " AND commercial_safe = true" if cs_only else ""
            for start in range(0, len(partitions), 24):
                chunk = partitions[start : start + 24]
                pq_list = ", ".join(_sql_literal(p) for p in chunk)
                sql = (
                    f"SELECT * FROM read_parquet([{pq_list}], union_by_name=true) "
                    f"WHERE {where_sql}{cs_clause} LIMIT 1"
                )
                cols, rows = self._execute_with_timeout(
                    sql, params, require_httpfs=require_httpfs
                )
                if rows:
                    return _enrich_court_name(dict(zip(cols, rows[0])))
            return None

        # 1. HC case_id: hc:<year>:<court>:<suffix>
        hc_m = _HC_CASE_ID_RE.match(ident)
        if hc_m:
            yr = int(hc_m.group(1))
            court_raw = hc_m.group(2)
            court_norm = court_raw.replace("~", "_")
            parts = resolve_partitions(
                self.manifest,
                "high_court",
                court=court_norm,
                year_from=yr,
                year_to=yr,
                commercial_safe_only=cs_only,
                base_dir=self.base_dir,
                s3_bucket=s3_bucket,
                offline_only=self.offline_only,
            )
            if "~" in court_raw:
                norm_ident = f"hc:{hc_m.group(1)}:{court_norm}:{hc_m.group(3)}"
                row = _query_partitions(
                    parts, "(case_id = ? OR case_id = ?)", [ident, norm_ident]
                )
            else:
                row = _query_partitions(parts, "case_id = ?", [ident])
            return ("high_court", row) if row is not None else (None, None)

        # 2. 16-char CNR -> prune to trailing 4-digit year when 1950 <= yr <= 2030.
        # An implausible synthetic CNR must fail fast: it would otherwise match
        # no year partition and force a scan of every High Court partition.
        cnr_upper = ident.upper()
        if _CNR_16_RE.match(cnr_upper):
            if not _cnr_year_is_plausible(cnr_upper):
                return None, None
            yr = int(cnr_upper[-4:])
            y_filter = yr
            self._validate_breadth("high_court", cnr=cnr_upper, year_from=yr, year_to=yr)
            parts = resolve_partitions(
                self.manifest,
                "high_court",
                year_from=y_filter,
                year_to=y_filter,
                commercial_safe_only=cs_only,
                base_dir=self.base_dir,
                s3_bucket=s3_bucket,
                offline_only=self.offline_only,
            )
            row = _query_partitions(parts, "upper(cnr) = ?", [cnr_upper])
            if row is not None:
                return ("high_court", row)
            if not cs_only and "district_court" in self.manifest.datasets:
                dc_parts = resolve_partitions(
                    self.manifest,
                    "district_court",
                    state=cnr_upper[:2],
                    year_from=y_filter,
                    year_to=y_filter,
                    commercial_safe_only=False,
                    base_dir=self.base_dir,
                    s3_bucket=s3_bucket,
                    offline_only=self.offline_only,
                )
                dc_row = _query_partitions(dc_parts, "upper(cnr) = ?", [cnr_upper])
                if dc_row is not None:
                    return ("district_court", dc_row)
            return None, None

        # 3. HC neutral citation (e.g. 2023:DHC:888)
        parsed = parse_single_citation(ident)
        if parsed is not None and parsed.kind == "hc_neutral":
            yr_val = parsed.components.get("year")
            hc_yr = int(yr_val) if yr_val is not None else None
            parts = resolve_partitions(
                self.manifest,
                "high_court",
                court=parsed.act_or_court,
                year_from=hc_yr,
                year_to=hc_yr,
                commercial_safe_only=cs_only,
                base_dir=self.base_dir,
                s3_bucket=s3_bucket,
                offline_only=self.offline_only,
            )
            row = _query_partitions(
                parts, "lower(neutral_citation) = lower(?)", [parsed.base_ref]
            )
            return ("high_court", row) if row is not None else (None, None)

        # 4. Tribunal case_id (skip whitespace / non-tribunal legal citations)
        if " " in ident or (parsed is not None and parsed.kind in _NON_TRIBUNAL_CIT_KINDS):
            return None, None

        trib_ds = self.manifest.datasets.get("tribunal")
        if trib_ds is None:
            return None, None
        known_forums = {
            p.forum_code.upper(): p.forum_code
            for p in trib_ds.partitions
            if p.forum_code
        }
        inferred_forum: str | None = None
        if ident.lower().startswith("trib:"):
            segs = ident.split(":")
            if len(segs) >= 2 and segs[1].upper() in known_forums:
                inferred_forum = known_forums[segs[1].upper()]
        elif "_" in ident:
            prefix = ident.split("_", 1)[0].upper()
            if prefix in known_forums:
                inferred_forum = known_forums[prefix]

        parts = resolve_partitions(
            self.manifest,
            "tribunal",
            forum=inferred_forum,
            commercial_safe_only=cs_only,
            base_dir=self.base_dir,
            s3_bucket=s3_bucket,
            offline_only=self.offline_only,
        )
        row = _query_partitions(parts, "case_id = ?", [ident])
        return ("tribunal", row) if row is not None else (None, None)

    def aggregate(
        self,
        dataset: AnalyticsTier,
        group_by: str,
        *,
        filters: dict[str, Any],
        top_n: int = 25,
        sample_cases: int = 0,
        commercial_safe_only: bool | None = None,
    ) -> AnalyticsResult:
        if str(dataset) == "all":
            raise QueryTooBroad(
                "Analytics across all datasets is too broad; select a specific court_tier/dataset.",
                hint="Use dataset='high_court' with court/year filters, or another specific dataset.",
            )
        ds_name = _ANALYTICS_DATASET_MAP.get(str(dataset))
        if ds_name is None:
            raise InvalidFilter(
                f"Unknown analytics dataset {dataset!r}",
                kind="court_tier",
                allowed_values=sorted(set(_ANALYTICS_DATASET_MAP.values())),
            )
        col_expr = _ALLOWED_GROUP_BY.get(group_by)
        if col_expr is None:
            raise InvalidFilter(
                f"Invalid group_by {group_by!r}",
                kind="group_by",
                allowed_values=sorted(_ALLOWED_GROUP_BY.keys()),
            )
        if self.manifest is None:
            return AnalyticsResult(dataset=ds_name, group_by=group_by, total_matched=0)

        cs_only = self._effective_cs(commercial_safe_only)
        court = filters.get("court")
        court_values = validate_string_list(court, field="court") if court is not None else None
        state = _bounded_filter(filters.get("state"), "state")
        judge = _bounded_filter(filters.get("judge"), "judge")
        act = _bounded_filter(filters.get("act"), "act")
        disposal_nature = _bounded_filter(filters.get("disposal_nature"), "disposal_nature")
        district_filter = _bounded_filter(filters.get("district"), "district")
        try:
            year_from = (
                int(filters["year_from"]) if filters.get("year_from") is not None else None
            )
            year_to = (
                int(filters["year_to"]) if filters.get("year_to") is not None else None
            )
        except (TypeError, ValueError):
            raise InvalidFilter(
                "year_from/year_to must be integers.",
                kind="year",
                hint="Pass four-digit years.",
            ) from None

        # First check commercial_safe_only via resolve_partitions
        ds_meta = self.manifest.datasets.get(ds_name)
        raw_partitions = resolve_partitions(
            self.manifest,
            ds_name,
            court=None if ds_name == "district_court" else court_values,
            state=state,
            year_from=year_from,
            year_to=year_to,
            commercial_safe_only=cs_only,
            base_dir=self.base_dir,
            s3_bucket=self.settings.bucket_name if self.settings else None,
            offline_only=self.offline_only,
        )
        max_agg_partitions = 25
        partitions = _select_diverse_partitions(
            raw_partitions,
            max_partitions=max_agg_partitions,
            manifest_partitions=ds_meta.partitions if ds_meta else None,
        )
        total_matching_partitions = (
            max(
                len(raw_partitions),
                _count_matching_manifest_partitions(
                    ds_meta,
                    court=None if ds_name == "district_court" else court_values,
                    state=state,
                    year_from=year_from,
                    year_to=year_to,
                ),
            )
            if len(raw_partitions) >= MAX_RESOLVED_PARTITIONS
            else len(raw_partitions)
        )

        self._validate_breadth(
            ds_name,
            court=court,
            state=state,
            judge=judge,
            act=act,
            year_from=year_from,
            year_to=year_to,
        )
        if not partitions:
            return AnalyticsResult(dataset=ds_name, group_by=group_by, total_matched=0)

        require_httpfs = any(p.startswith(("s3://", "http://", "https://")) for p in partitions)
        pq_list = ", ".join(_sql_literal(p) for p in partitions)
        cols_set = self._describe_partitions(ds_name, partitions, require_httpfs=require_httpfs)

        raw_col_map = {
            "court": "court_name",
            "court_tier": "court_code",
            "bench": "bench",
            "year": "year",
            "disposal_nature": "disposal_nature",
            "act": "act",
            "case_type": "case_type",
            "judge": "judge",
            "state": "state_code" if "state_code" in cols_set else ("state" if "state" in cols_set else "state_code"),
            "district": "district",
            "regulator": "regulator_code",
        }
        target_col = raw_col_map[group_by]
        if target_col in cols_set:
            effective_col_expr = "CAST(year AS VARCHAR)" if group_by == "year" else target_col
        else:
            effective_col_expr = "CAST(NULL AS VARCHAR)"

        where = ["1=1"]
        params: list[Any] = []
        if cs_only and "commercial_safe" in cols_set:
            where.append("commercial_safe = true")
        if state:
            norm_st = normalize_jurisdiction(str(state)) or str(state).strip()
            st_cols = [c for c in ("state_code", "state") if c in cols_set]
            if st_cols:
                st_sub: list[str] = []
                for sc in st_cols:
                    st_sub.append(
                        f"(lower(coalesce(cast({sc} AS VARCHAR), '')) = lower(?) "
                        f"OR lower(coalesce(cast({sc} AS VARCHAR), '')) = lower(?))"
                    )
                    params.extend([norm_st, str(state).strip()])
                where.append("(" + " OR ".join(st_sub) + ")")
        if court_values:
            c_sub: list[str] = []
            has_c_code = "court_code" in cols_set
            has_c_name = "court_name" in cols_set
            has_dist = "district" in cols_set
            for c in court_values:
                for variant in court_code_variants(str(c)):
                    v_sub: list[str] = []
                    if has_c_code:
                        v_sub.append("lower(coalesce(cast(court_code AS VARCHAR), '')) = lower(?)")
                        params.append(variant)
                    if has_c_name:
                        v_sub.append("lower(coalesce(cast(court_name AS VARCHAR), '')) LIKE ? ESCAPE '!'")
                        params.append(f"%{_like_escape(variant.lower())}%")
                    if has_dist:
                        v_sub.append("lower(coalesce(cast(district AS VARCHAR), '')) LIKE ? ESCAPE '!'")
                        params.append(f"%{_like_escape(variant.lower())}%")
                    if v_sub:
                        c_sub.append("(" + " OR ".join(v_sub) + ")")
            if c_sub:
                where.append("(" + " OR ".join(c_sub) + ")")
        if year_from is not None and "year" in cols_set:
            where.append("try_cast(year AS INTEGER) >= ?")
            params.append(int(year_from))
        if year_to is not None and "year" in cols_set:
            where.append("try_cast(year AS INTEGER) <= ?")
            params.append(int(year_to))
        if judge and "judge" in cols_set:
            where.append("lower(coalesce(cast(judge AS VARCHAR), '')) LIKE ? ESCAPE '!'")
            params.append(f"%{_like_escape(str(judge).strip().lower())}%")
        if act and "act" in cols_set:
            where.append("lower(coalesce(cast(act AS VARCHAR), '')) LIKE ? ESCAPE '!'")
            params.append(f"%{_like_escape(str(act).strip().lower())}%")
        if disposal_nature and "disposal_nature" in cols_set:
            where.append("lower(coalesce(cast(disposal_nature AS VARCHAR), '')) LIKE ? ESCAPE '!'")
            params.append(f"%{_like_escape(str(disposal_nature).strip().lower())}%")
        if district_filter and "district" in cols_set:
            where.append("lower(coalesce(cast(district AS VARCHAR), '')) LIKE ? ESCAPE '!'")
            params.append(f"%{_like_escape(str(district_filter).strip().lower())}%")

        where_sql = " AND ".join(where)
        top_n = max(1, min(int(top_n), 100))

        _, agg_rows = self._execute_with_timeout(
            f"SELECT grp_key, cnt, SUM(cnt) OVER () AS total_cnt "
            f"FROM ("
            f"SELECT coalesce(cast({effective_col_expr} AS VARCHAR), 'Unknown') AS grp_key, count(*) AS cnt "
            f"FROM read_parquet([{pq_list}], union_by_name=true) "
            f"WHERE {where_sql} "
            f"GROUP BY 1"
            f") "
            f"ORDER BY cnt DESC LIMIT ?",
            [*params, top_n],
            require_httpfs=require_httpfs,
        )
        total_matched = int(agg_rows[0][2]) if agg_rows else 0
        buckets = [
            AnalyticsBucket(
                key=str(k),
                count=int(c),
                share_pct=round((int(c) / total_matched * 100.0), 2) if total_matched else 0.0,
                samples=[],
            )
            for k, c, _ in agg_rows
        ]
        if sample_cases > 0 and buckets:
            sample_limit = min(5, int(sample_cases))
            needed_cols = [
                c
                for c in ("case_id", "cnr", "neutral_citation", "title", "court_name", "court_code")
                if c in cols_set
            ]
            sample_rows_dicts: list[dict[str, Any]] = []
            if needed_cols:
                sample_proj = ", ".join(needed_cols)

                def _query_samples(
                    sample_parts: Sequence[str],
                    extra_clause: str,
                    extra_params: list[Any],
                ) -> list[dict[str, Any]]:
                    s_pqs = ", ".join(_sql_literal(p) for p in sample_parts)
                    s_httpfs = any(
                        p.startswith(("s3://", "http://", "https://")) for p in sample_parts
                    )
                    s_cols, s_rows = self._execute_with_timeout(
                        f"SELECT {sample_proj} FROM read_parquet([{s_pqs}], union_by_name=true) "
                        f"WHERE {where_sql}{extra_clause} LIMIT ?",
                        [*params, *extra_params, sample_limit],
                        require_httpfs=s_httpfs,
                    )
                    return [_enrich_court_name(dict(zip(s_cols, r))) for r in s_rows]

                if buckets[0].key != "Unknown" and target_col in cols_set:
                    for i in range(0, len(partitions), 8):
                        batch_rows = _query_samples(
                            partitions[i : i + 8],
                            f" AND coalesce(cast({effective_col_expr} AS VARCHAR), 'Unknown') = ?",
                            [buckets[0].key],
                        )
                        sample_rows_dicts.extend(batch_rows)
                        if len(sample_rows_dicts) >= sample_limit:
                            break
                else:
                    sample_rows_dicts = _query_samples(partitions[:2], "", [])

            ds_meta = self.manifest.datasets[ds_name]
            prov = SourceProvenance(
                source_id=f"parquet-{ds_name}",
                source_name=f"Compacted Parquet ({ds_name})",
                source_url="s3://nyaya-bucket/parquet",
                license_spdx=ds_meta.license_spdx,
                commercial_safe=ds_meta.commercial_safe,
                terms_status=ds_meta.terms_status,
                as_of=self._manifest_as_of(),
            )
            cards = [
                JudgmentCard(
                    case_id=str(sr.get("case_id") or ""),
                    cnr=sr.get("cnr"),
                    neutral_citation=sr.get("neutral_citation"),
                    title=str(sr.get("title") or "Untitled"),
                    court=str(sr.get("court_name") or ""),
                    court_code=sr.get("court_code"),
                    court_tier=ds_name if ds_name in ("supreme_court", "high_court", "tribunal", "district_court") else "tribunal",  # type: ignore[arg-type]
                    provenance=prov,
                )
                for sr in sample_rows_dicts[:sample_limit]
            ]
            buckets[0].samples = cards

        ds_meta = self.manifest.datasets[ds_name]
        caveat = (
            "eCourts disposal labels vary across High Courts; pre-2015 act tags may be incomplete; "
            "DDL District dataset covers 2010-2018 only (CC-BY-NC-SA-4.0)."
        )
        if total_matching_partitions > len(partitions):
            caveat += (
                f" Partition-sampled estimate: scanned {len(partitions)} of {total_matching_partitions} "
                f"matching Parquet partitions (cap {max_agg_partitions}); total_matched reflects "
                "sampled partitions only."
            )
        return AnalyticsResult(
            dataset=ds_name,
            group_by=group_by,
            total_matched=total_matched,
            buckets=buckets,
            completeness_caveat=caveat,
            provenances=[
                SourceProvenance(
                    source_id=f"parquet-{ds_name}",
                    source_name=f"Compacted Parquet ({ds_name})",
                    source_url="s3://nyaya-bucket/parquet",
                    license_spdx=ds_meta.license_spdx,
                    commercial_safe=ds_meta.commercial_safe,
                    terms_status=ds_meta.terms_status,
                    as_of=self._manifest_as_of(),
                )
            ],
        )

    def manifest_counts(self, *, commercial_safe_only: bool | None = None) -> dict[str, int]:
        """Return manifest row counts keyed by ``CorpusCounts`` judgment/order fields."""
        if self.manifest is None:
            return {}
        cs_only = self._effective_cs(commercial_safe_only)
        counts: dict[str, int] = {}
        for ds_key, count_field in _MANIFEST_COUNT_MAP.items():
            ds = self.manifest.datasets.get(ds_key)
            if ds is None:
                continue
            if cs_only and not ds.commercial_safe:
                continue
            part_rows = sum(int(p.rows or 0) for p in ds.partitions)
            counts[count_field] = max(int(ds.row_count or 0), part_rows)
        return counts

    def health(self) -> dict[str, Any]:
        """Return non-throwing health status for the DuckDB Parquet cold tier."""
        if self.manifest is None:
            has_remote = bool(
                self.settings and (self.settings.has_bucket_config or self.settings.manifest_url)
            )
            return {"status": "unavailable" if has_remote else "unconfigured"}
        datasets = sorted(self.manifest.datasets.keys())
        if not datasets:
            return {"status": "degraded", "datasets": []}
        return {"status": "ok", "datasets": datasets}

    def close(self) -> None:
        with self._lock:
            self._schema_cache.clear()
            if self._con is not None:
                try:
                    self._con.close()
                except Exception:
                    pass
                self._con = None
                self._secret_configured = False
