"""LanceDB native Rust BM25 FTS reader (lexical full-text search without dense vectors)."""

from __future__ import annotations

import logging
import re
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

import lancedb

from ..citations import normalize_jurisdiction
from ..exceptions import StorageUnavailable
from ..limits import MAX_IDENTIFIER_LENGTH

log = logging.getLogger(__name__)

# Per-query hard ceilings. The lexical engine normally requests far fewer rows;
# these caps are defence in depth against forged cursors/offsets that would
# otherwise materialize whole LanceDB tables.
MAX_LANCE_FTS_LIMIT = 200
MAX_LANCE_CANDIDATE_LIMIT = 600

_CNR_16_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{2}\d{12}$")

# Recognised judgment identifier shapes. Values that match none of these cannot
# exist as a case_id/CNR/citation in the cold tables, so they must never trigger
# an unindexed full-table Lance scan.
_JUDGMENT_ID_SHAPE_RES = (
    # CNR
    _CNR_16_RE,
    # Supreme Court neutral citation: "2023 INSC 123" / "2023:INSC:123"
    re.compile(r"^(?:19|20)\d{2}(?:\s+INSC\s+|:INSC:)\d{1,7}$", re.IGNORECASE),
    # High Court neutral citation: "2023:DHC:1234"
    re.compile(
        r"^(?:19|20)\d{2}:[A-Z]{2,6}(?:-[A-Z]{1,4})?:\d{1,7}$", re.IGNORECASE
    ),
    # AIR reporter: "AIR 2023 SC 123"
    re.compile(
        r"^AIR\s+(?:19|20)\d{2}\s+(?:SC|PC|[A-Z][A-Za-z&]{1,12})\s+\d{1,7}$",
        re.IGNORECASE,
    ),
    # SCC reporter: "(2023) 5 SCC 123"
    re.compile(
        r"^\((?:19|20)\d{2}\)\s*\d{1,2}\s+SCC(?:\s*\([A-Za-z&]+\))?\s+\d{1,7}$",
        re.IGNORECASE,
    ),
    # SCR reporter: "(2023) 5 SCR 123" / "[2023] 5 SCR 123"
    re.compile(
        r"^[\[(](?:19|20)\d{2}[\])]\s*(?:\d{1,2}|Supp\.?\s*\d?)?\s*"
        r"S\.?C\.?R\.?\s+\d{1,7}$",
        re.IGNORECASE,
    ),
    # Conventional case number: "W.P.(C) 1234/2023", "SLP(C) 99/2020",
    # "C.M.A. No. 12 of 2020"
    re.compile(
        r"^[A-Za-z][A-Za-z.\s()]{0,40}\d{1,7}\s*(?:[/-]\s*\d{4}|of\s+\d{4})$"
    ),
    # Tribunal case number / neutral form: "2024 CESTAT 501", "CESTAT_2024_501"
    re.compile(r"^(?:19|20)\d{2}\s+[A-Z]{2,12}\s+\d{1,7}$"),
    re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+){1,4}$"),
    # Internally composed ids: "hc:2023:7_26:abc123", "sc:2017:puttaswamy",
    # "hc:2024:7~26:DLHC010555552024", "trib:/ddl:/cad:/reg:" equivalents.
    re.compile(r"^(?:sc|hc|trib|ddl|cad|reg):[A-Za-z0-9_.:~/-]{1,90}$"),
)
_LOOKUP_MISS_CACHE_MAX = 1024


def _looks_like_judgment_identifier(identifier: str) -> bool:
    """Return True when ``identifier`` has a shape the cold tables can store."""
    ident = (identifier or "").strip()
    if not ident or len(ident) > MAX_IDENTIFIER_LENGTH:
        return False
    # Every stored case id, CNR or reporter citation contains a year/number.
    # Requiring one digit rejects arbitrary word-like strings cheaply.
    if not any(ch.isdigit() for ch in ident):
        return False
    if _CNR_16_RE.match(ident.upper()):
        return True
    return any(pattern.match(ident) for pattern in _JUDGMENT_ID_SHAPE_RES[1:])


def _clamp_limit(value: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 1
    return max(1, min(parsed, maximum))


def _cnr_year_is_plausible(identifier: str) -> bool:
    try:
        year = int(identifier[-4:])
    except (TypeError, ValueError):
        return False
    return 1950 <= year <= 2030

if TYPE_CHECKING:
    from ..retrieval.hybrid import EmbeddingProvider

SC_CHUNKS_TABLE = "sc_chunks"
HC_HOT_CHUNKS_TABLE = "hc_hot_chunks"
STATE_ACTS_REGULATORS_TABLE = "state_acts_regulators"
CORE_PROVISIONS_TABLE = "core_provisions"
TRIBUNAL_CHUNKS_TABLE = "tribunal_chunks"
CAD_DEBATES_TABLE = "cad_debates"


def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


class LanceStore:
    """Lazy-connecting LanceDB native BM25 FTS reader for Bucket or local packs."""

    def __init__(
        self,
        *,
        local_dir: Path | str | None = None,
        bucket_uri: str | None = None,
        table_bucket_uris: dict[str, str] | None = None,
        storage_options: dict[str, str] | None = None,
        offline_only: bool = False,
        default_commercial_safe_only: bool = False,
        embedding_provider: EmbeddingProvider | None = None,
    ) -> None:
        self.local_dir = Path(local_dir) if local_dir else None
        self.bucket_uri = bucket_uri
        self.table_bucket_uris = dict(table_bucket_uris or {})
        self.storage_options = dict(storage_options or {})
        self.offline_only = offline_only
        self.default_commercial_safe_only = default_commercial_safe_only
        self.embedding_provider = embedding_provider
        self._db: Any = None
        self._extra_dbs: dict[str, Any] = {}
        self._tables: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        # Bounded negative-result cache so a repeated bogus identifier cannot
        # re-scan the cold tables on every request.
        self._lookup_misses: OrderedDict[tuple[str, bool], None] = OrderedDict()

    def _get_executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=6, thread_name_prefix="nyaya-lance"
                )
            return self._executor

    def _effective_cs(self, commercial_safe_only: bool | None) -> bool:
        return (
            self.default_commercial_safe_only
            if commercial_safe_only is None
            else bool(commercial_safe_only)
        )

    def _connect(self) -> Any:
        if self._db is not None:
            return self._db
        with self._lock:
            if self._db is not None:
                return self._db
            if self.local_dir is not None and self.local_dir.is_dir():
                self._db = lancedb.connect(str(self.local_dir))
                return self._db
            if self.bucket_uri and not self.offline_only:
                try:
                    self._db = lancedb.connect(
                        self.bucket_uri, storage_options=self.storage_options
                    )
                    return self._db
                except Exception as exc:
                    log.error(
                        "LanceDB bucket connection failed (%s): %s",
                        self.bucket_uri,
                        exc,
                        exc_info=True,
                    )
                    raise StorageUnavailable(
                        "LanceDB cold-tier storage is unavailable.",
                        degraded_capabilities=["lance_fts"],
                    ) from exc
            raise StorageUnavailable(
                "LanceDB store is unavailable locally and no remote bucket is configured.",
                degraded_capabilities=["lance_fts"],
            )

    def _connect_extra_db_unlocked(self, uri: str) -> Any:
        db = self._extra_dbs.get(uri)
        if db is not None:
            return db
        try:
            db = lancedb.connect(uri, storage_options=self.storage_options)
        except Exception as exc:
            log.error("LanceDB bucket connection failed (%s): %s", uri, exc, exc_info=True)
            raise StorageUnavailable(
                "LanceDB cold-tier storage is unavailable.",
                degraded_capabilities=["lance_fts"],
            ) from exc
        self._extra_dbs[uri] = db
        return db

    def _open_table(self, name: str) -> Any:
        tbl = self._tables.get(name)
        if tbl is not None:
            return tbl
        has_local_table = (
            self.local_dir is not None and (self.local_dir / f"{name}.lance").is_dir()
        )
        if has_local_table:
            db = self._connect()
        else:
            table_uri = self.table_bucket_uris.get(name)
            if table_uri and not self.offline_only:
                with self._lock:
                    tbl = self._tables.get(name)
                    if tbl is not None:
                        return tbl
                    db = self._connect_extra_db_unlocked(table_uri)
            else:
                db = self._connect()
        with self._lock:
            tbl = self._tables.get(name)
            if tbl is not None:
                return tbl
            try:
                tbl = db.open_table(name)
            except Exception as exc:
                msg_lower = str(exc).lower()
                if "was not found" in msg_lower or "not found" in msg_lower:
                    log.debug("LanceDB table %r not present: %s", name, exc)
                else:
                    log.error(
                        "LanceDB table %r could not be opened: %s",
                        name,
                        exc,
                        exc_info=True,
                    )
                raise StorageUnavailable(
                    f"LanceDB table {name!r} could not be opened.",
                    degraded_capabilities=["lance_fts"],
                ) from exc
            self._tables[name] = tbl
            return tbl

    def is_available(self) -> bool:
        if self.local_dir is not None and self.local_dir.is_dir():
            return True
        return bool((self.bucket_uri or self.table_bucket_uris) and not self.offline_only)

    def health(self) -> dict[str, Any]:
        has_local = self.local_dir is not None and self.local_dir.is_dir()
        if not has_local and not self.bucket_uri and not self.table_bucket_uris:
            return {"status": "unconfigured"}
        if not self.is_available():
            return {"status": "unavailable"}
        try:
            names_set: set[str] = set()
            if has_local or self.bucket_uri:
                db = self._connect()
                if hasattr(db, "list_tables"):
                    res = db.list_tables()
                    names_set.update(getattr(res, "tables", res))
                else:
                    names_set.update(db.table_names())
            if not has_local and self.table_bucket_uris:
                with self._lock:
                    extra_uris = [
                        uri
                        for uri in dict.fromkeys(self.table_bucket_uris.values())
                        if uri and uri != self.bucket_uri
                    ]
                    for uri in extra_uris:
                        db = self._connect_extra_db_unlocked(uri)
                        if hasattr(db, "list_tables"):
                            res = db.list_tables()
                            names_set.update(getattr(res, "tables", res))
                        else:
                            names_set.update(db.table_names())
            return {"status": "ok", "tables": sorted(names_set)}
        except Exception as exc:
            return {"status": "degraded", "error": str(exc)}

    def _fts_query(
        self,
        table_name: str,
        query: str,
        *,
        filters: list[str],
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        if not query or not query.strip():
            return []
        tbl = self._open_table(table_name)
        try:
            search = tbl.search(query.strip(), query_type="fts")
            if filters:
                search = search.where(" AND ".join(filters))
            rows: list[dict[str, Any]] = search.limit(
                _clamp_limit(limit, MAX_LANCE_FTS_LIMIT)
            ).to_list()
            return rows
        except StorageUnavailable:
            raise
        except Exception as exc:
            log.error(
                "LanceDB FTS query failed on %s: %s", table_name, exc, exc_info=True
            )
            raise StorageUnavailable(
                "LanceDB full-text search failed.",
                degraded_capabilities=["lance_fts"],
            ) from exc

    def search_sc(
        self,
        query: str,
        *,
        year_from: int | None = None,
        year_to: int | None = None,
        author_judge: str | None = None,
        min_bench_strength: int | None = None,
        commercial_safe_only: bool | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        if self._effective_cs(commercial_safe_only):
            clauses.append("commercial_safe = true")
        if year_from is not None:
            clauses.append(f"year >= {int(year_from)}")
        if year_to is not None:
            clauses.append(f"year <= {int(year_to)}")
        if author_judge:
            clauses.append(f"author_judge = {_sql_str(author_judge.strip())}")
        if min_bench_strength is not None:
            clauses.append(f"bench_strength >= {int(min_bench_strength)}")
        return self._fts_query(SC_CHUNKS_TABLE, query, filters=clauses, limit=limit)

    def search_hc(
        self,
        query: str,
        *,
        court_code: str | None = None,
        bench: str | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        min_bench_strength: int | None = None,
        disposal_nature: str | None = None,
        commercial_safe_only: bool | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        if self._effective_cs(commercial_safe_only):
            clauses.append("commercial_safe = true")
        if court_code:
            clauses.append(f"court_code = {_sql_str(court_code.strip())}")
        if bench:
            clauses.append(f"bench = {_sql_str(bench.strip())}")
        if year_from is not None:
            clauses.append(f"year >= {int(year_from)}")
        if year_to is not None:
            clauses.append(f"year <= {int(year_to)}")
        if min_bench_strength is not None:
            clauses.append(f"bench_strength >= {int(min_bench_strength)}")
        if disposal_nature:
            clauses.append(f"disposal_nature = {_sql_str(disposal_nature.strip())}")
        return self._fts_query(HC_HOT_CHUNKS_TABLE, query, filters=clauses, limit=limit)

    def search_state_regulators(
        self,
        query: str,
        *,
        act: str | None = None,
        jurisdiction: str | None = None,
        category: str | None = None,
        status: str | None = None,
        commercial_safe_only: bool | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        if self._effective_cs(commercial_safe_only):
            clauses.append("commercial_safe = true")
        if act:
            clauses.append(f"short_name = {_sql_str(act.strip())}")
        norm_juris = normalize_jurisdiction(jurisdiction)
        if norm_juris:
            clauses.append(f"jurisdiction = {_sql_str(norm_juris)}")
        if category:
            clauses.append(f"category = {_sql_str(category.strip())}")
        if status and status != "all":
            clauses.append(f"status = {_sql_str(status.strip())}")
        return self._fts_query(STATE_ACTS_REGULATORS_TABLE, query, filters=clauses, limit=limit)

    def search_core_provisions(
        self,
        query: str,
        *,
        act: str | None = None,
        jurisdiction: str | None = None,
        category: str | None = None,
        status: str | None = None,
        commercial_safe_only: bool | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        if self._effective_cs(commercial_safe_only):
            clauses.append("commercial_safe = true")
        if act:
            clauses.append(f"short_name = {_sql_str(act.strip())}")
        norm_juris = normalize_jurisdiction(jurisdiction)
        if norm_juris:
            clauses.append(f"jurisdiction = {_sql_str(norm_juris)}")
        if category:
            clauses.append(f"category = {_sql_str(category.strip())}")
        if status and status != "all":
            clauses.append(f"status = {_sql_str(status.strip())}")
        return self._fts_query(CORE_PROVISIONS_TABLE, query, filters=clauses, limit=limit)

    def search_tribunals(
        self,
        query: str,
        *,
        forum_code: str | None = None,
        court_code: str | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        disposal_nature: str | None = None,
        commercial_safe_only: bool | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        if self._effective_cs(commercial_safe_only):
            clauses.append("commercial_safe = true")
        if forum_code:
            clauses.append(f"forum_code = {_sql_str(forum_code.strip())}")
        if court_code:
            clauses.append(f"court_code = {_sql_str(court_code.strip())}")
        if year_from is not None:
            clauses.append(f"year >= {int(year_from)}")
        if year_to is not None:
            clauses.append(f"year <= {int(year_to)}")
        if disposal_nature:
            clauses.append(f"disposal_nature = {_sql_str(disposal_nature.strip())}")
        return self._fts_query(TRIBUNAL_CHUNKS_TABLE, query, filters=clauses, limit=limit)

    def search_cad_debates(
        self,
        query: str,
        *,
        article_ref: str | None = None,
        speaker: str | None = None,
        volume: str | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        commercial_safe_only: bool | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        if self._effective_cs(commercial_safe_only):
            clauses.append("commercial_safe = true")
        if article_ref:
            clauses.append(f"article_ref = {_sql_str(article_ref.strip())}")
        if speaker:
            clauses.append(f"speaker = {_sql_str(speaker.strip())}")
        if volume:
            clauses.append(f"volume = {_sql_str(volume.strip())}")
        if year_from is not None:
            clauses.append(f"year >= {int(year_from)}")
        if year_to is not None:
            clauses.append(f"year <= {int(year_to)}")
        return self._fts_query(CAD_DEBATES_TABLE, query, filters=clauses, limit=limit)

    def _vector_query(
        self,
        table_name: str,
        query_vector: list[float],
        *,
        filters: list[str],
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        tbl = self._open_table(table_name)
        search = tbl.search(query_vector, vector_column_name="vector", query_type="vector")
        if filters:
            search = search.where(" AND ".join(filters))
        rows: list[dict[str, Any]] = search.limit(
            _clamp_limit(limit, MAX_LANCE_FTS_LIMIT)
        ).to_list()
        return rows

    def hybrid_search(
        self,
        table_name: str,
        query: str,
        *,
        filters: list[str] | None = None,
        embedding_provider: EmbeddingProvider | None = None,
        query_vector: list[float] | None = None,
        commercial_safe_only: bool | None = None,
        k: int = 60,
        alpha: float = 0.5,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Run lexical FTS + vector RRF hybrid search, degrading cleanly to pure FTS."""
        if not query or not query.strip():
            return []
        eff_limit = _clamp_limit(limit, MAX_LANCE_FTS_LIMIT)
        eff_filters = list(filters or [])
        if self._effective_cs(commercial_safe_only) and "commercial_safe = true" not in eff_filters:
            eff_filters.append("commercial_safe = true")

        candidate_limit = min(max(eff_limit * 3, 20), MAX_LANCE_CANDIDATE_LIMIT)
        provider = embedding_provider if embedding_provider is not None else self.embedding_provider
        if query_vector is None and provider is None:
            return self._fts_query(
                table_name, query, filters=eff_filters, limit=candidate_limit
            )[:eff_limit]

        tbl = self._open_table(table_name)
        if "vector" not in tbl.schema.names:
            return self._fts_query(
                table_name, query, filters=eff_filters, limit=candidate_limit
            )[:eff_limit]

        executor = self._get_executor()
        fts_future = executor.submit(
            self._fts_query, table_name, query, filters=eff_filters, limit=candidate_limit
        )

        def _run_vector() -> list[dict[str, Any]]:
            q_vec = (
                query_vector
                if query_vector is not None
                else provider.embed_query(query.strip())  # type: ignore[union-attr]
            )
            return self._vector_query(
                table_name, q_vec, filters=eff_filters, limit=candidate_limit
            )

        vec_future = executor.submit(_run_vector)
        try:
            lex_hits = fts_future.result()
        except Exception:
            vec_future.cancel()
            raise
        try:
            vec_hits = vec_future.result()
        except Exception as exc:
            log.warning(
                "LanceDB vector search failed for table %s; falling back to BM25 lexical hits: %s",
                table_name,
                exc,
            )
            log.debug("LanceDB vector search fallback traceback for %s", table_name, exc_info=True)
            return lex_hits[:eff_limit]

        from ..retrieval.hybrid import fuse_lexical_and_vector_rrf

        id_key = (
            "doc_id"
            if table_name in (STATE_ACTS_REGULATORS_TABLE, CORE_PROVISIONS_TABLE)
            else "chunk_id"
        )
        return fuse_lexical_and_vector_rrf(
            lex_hits,
            vec_hits,
            id_key=id_key,
            k=k,
            alpha=alpha,
            limit=eff_limit,
        )

    def get_judgment_chunks(
        self,
        case_id: str,
        *,
        commercial_safe_only: bool | None = None,
    ) -> list[dict[str, Any]]:
        cs = self._effective_cs(commercial_safe_only)
        clauses = [f"case_id = {_sql_str(case_id)}"]
        if cs:
            clauses.append("commercial_safe = true")
        where_sql = " AND ".join(clauses)
        for table_name in (SC_CHUNKS_TABLE, HC_HOT_CHUNKS_TABLE, TRIBUNAL_CHUNKS_TABLE):
            try:
                tbl = self._open_table(table_name)
                rows: list[dict[str, Any]] = tbl.search().where(where_sql).limit(500).to_list()
                if rows:
                    rows.sort(key=lambda r: int(r.get("para_start") or 0))
                    return rows
            except StorageUnavailable:
                continue
        return []

    def lookup_judgment_by_id(
        self,
        identifier: str,
        *,
        commercial_safe_only: bool | None = None,
    ) -> tuple[str | None, list[dict[str, Any]]]:
        """Look up HC or Tribunal judgment chunks by case_id, CNR, or neutral citation."""
        ident = (identifier or "").strip()
        if not ident or len(ident) > MAX_IDENTIFIER_LENGTH:
            return None, []
        if not _looks_like_judgment_identifier(ident):
            # An arbitrary string cannot be a stored case_id/CNR/citation and
            # would otherwise force an unindexed full-table Lance scan.
            return None, []
        cnr_ident = ident.upper()
        if _CNR_16_RE.match(cnr_ident) and not _cnr_year_is_plausible(cnr_ident):
            # Synthetic CNR (e.g. trailing year 9999): fail fast instead of
            # scanning every HC / tribunal fragment for a value that cannot exist.
            return None, []
        cs = self._effective_cs(commercial_safe_only)
        miss_key = (ident, cs)
        with self._lock:
            if miss_key in self._lookup_misses:
                self._lookup_misses.move_to_end(miss_key)
                return None, []
        lit = _sql_str(ident)
        if "~" in ident:
            norm_lit = _sql_str(ident.replace("~", "_"))
            case_match = f"(case_id = {lit} OR case_id = {norm_lit})"
        else:
            case_match = f"case_id = {lit}"
        saw_failure = False
        for table_name in (HC_HOT_CHUNKS_TABLE, TRIBUNAL_CHUNKS_TABLE):
            try:
                tbl = self._open_table(table_name)
                cols = set(getattr(tbl.schema, "names", []) or [])
                clauses = [case_match]
                if "cnr_upper" in cols:
                    clauses.append(f"cnr_upper = {_sql_str(cnr_ident)}")
                elif "cnr" in cols:
                    # No normalized column in this artifact: equality is still
                    # bounded by identifier shape/length validation above.
                    clauses.append(f"upper(cnr) = upper({lit})")
                if "neutral_citation_lower" in cols:
                    clauses.append(f"neutral_citation_lower = {_sql_str(ident.lower())}")
                elif "neutral_citation" in cols:
                    clauses.append(f"lower(neutral_citation) = lower({lit})")
                id_clause = "(" + " OR ".join(clauses) + ")"
                where_sql = f"{id_clause} AND commercial_safe = true" if cs else id_clause
                rows: list[dict[str, Any]] = tbl.search().where(where_sql).limit(500).to_list()
                if rows:
                    rows.sort(key=lambda r: int(r.get("para_start") or 0))
                    return table_name, rows
            except StorageUnavailable:
                saw_failure = True
                continue
            except Exception:
                saw_failure = True
                continue
        if not saw_failure:
            # Cache only authoritative misses: a transient table/storage error
            # must not turn into a persistent 404 until restart/eviction.
            with self._lock:
                self._lookup_misses[miss_key] = None
                self._lookup_misses.move_to_end(miss_key)
                while len(self._lookup_misses) > _LOOKUP_MISS_CACHE_MAX:
                    self._lookup_misses.popitem(last=False)
        return None, []

    def close(self) -> None:
        with self._lock:
            self._tables.clear()
            for db in self._extra_dbs.values():
                close_fn = getattr(db, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
            self._extra_dbs.clear()
            if self._db is not None:
                close_fn = getattr(self._db, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
            self._db = None
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=False)
