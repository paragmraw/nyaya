"""Local SQLite/JSONL cause-list store, optional bucket live sync, & HTML feed parser."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import date as Date
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import duckdb
import httpx

from ..citations import canonicalize_court
from ..config import Settings
from ..exceptions import InvalidFilter, StorageUnavailable
from ..ingest.lockfile import _BANNED_URI_SUBSTRINGS
from ..limits import MAX_FILTER_LENGTH
from ..models import CauseListEntry
from ..sanitize import normalize_metadata_text

log = logging.getLogger("nyaya.storage.cause_list_store")

DEFAULT_BUCKET_CACHE_TTL_S = 900.0  # 15 minutes
_BUCKET_CACHE_KEY_PREFIX = "current/cause_lists.jsonl"
# Hard ceiling for the bucket cause-list body and for the entries derived from
# it. A hostile/compromised upstream portal can otherwise inflate the JSONL
# object without bound and every post-TTL refresh re-downloads and re-parses it.
MAX_BUCKET_CAUSE_LIST_BYTES = 8 * 1024 * 1024  # 8 MiB
MAX_CAUSE_LIST_ENTRIES = 50_000
MAX_CAUSE_LIST_DATE_CHARS = 32
_bucket_cache_lock = threading.Lock()
_bucket_cache: dict[tuple[str, str, str], tuple[float, list[CauseListEntry]]] = {}


def clear_cause_list_bucket_cache() -> None:
    """Clear the process-wide 15-minute TTL cache for bucket cause lists (primarily for tests)."""
    with _bucket_cache_lock:
        _bucket_cache.clear()


def _validate_feed_url(url: str) -> None:
    if not url:
        return
    lower = url.strip().lower()
    for banned in _BANNED_URI_SUBSTRINGS:
        if banned in lower:
            raise ValueError(f"Cause list source URL {url!r} contains banned upstream {banned!r}.")
    parsed = urlsplit(url.strip())
    if parsed.scheme and parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Cause list source URL {url!r} must use http or https.")


def _normalize_advocates(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list):
                return [str(x).strip() for x in loaded if str(x).strip()]
        except json.JSONDecodeError:
            pass
    sep = ";" if ";" in text else ","
    return [part.strip() for part in text.split(sep) if part.strip()]


def _normalize_entry(
    raw: CauseListEntry | Mapping[str, Any],
    *,
    default_court: str = "",
    default_date: str = "",
    default_bench: str | None = None,
    default_judge: str | None = None,
    default_source_url: str = "",
) -> CauseListEntry:
    if isinstance(raw, CauseListEntry):
        # Re-run model values through the same sanitization as feed mappings, so
        # a pre-built entry cannot smuggle control/BiDi/Tag characters into the
        # served listing.
        raw = raw.model_dump()
    date_val = raw.get("cause_list_date") or raw.get("date") or default_date
    parties = raw.get("parties")
    if not parties:
        pet = str(raw.get("petitioner") or "").strip()
        resp = str(raw.get("respondent") or "").strip()
        if pet and resp:
            parties = f"{pet} v. {resp}"
        elif pet or resp:
            parties = pet or resp
    advocates = _normalize_advocates(raw.get("advocates") or raw.get("counsel"))
    item_no = raw.get("item_number") or raw.get("item_no") or raw.get("sr_no")

    def _meta(value: Any, *, max_chars: int) -> str:
        return normalize_metadata_text(value, max_chars=max_chars)

    bench_raw = raw.get("bench") or default_bench
    judge_raw = raw.get("judge") or default_judge
    item_text = (
        _meta(item_no, max_chars=64)
        if item_no is not None and str(item_no).strip()
        else ""
    )
    return CauseListEntry(
        court=_meta(raw.get("court") or default_court, max_chars=128),
        # The date is a short, machine-consumed field: strip control/BiDi/Tag
        # characters before truncating to the ISO date portion.
        cause_list_date=(
            _meta(date_val, max_chars=MAX_CAUSE_LIST_DATE_CHARS)[:10] if date_val else ""
        ),
        bench=(_meta(bench_raw, max_chars=256) or None) if bench_raw else None,
        judge=(_meta(judge_raw, max_chars=256) or None) if judge_raw else None,
        item_number=item_text or None,
        case_number=(
            _meta(raw["case_number"], max_chars=128) or None
            if raw.get("case_number")
            else None
        ),
        cnr=(_meta(raw["cnr"], max_chars=64) or None) if raw.get("cnr") else None,
        parties=(_meta(parties, max_chars=2_000) or None) if parties else None,
        advocates=[clean for adv in advocates if (clean := _meta(adv, max_chars=256))],
        purpose=(
            _meta(raw["purpose"], max_chars=512) or None if raw.get("purpose") else None
        ),
        source_url=_meta(str(raw.get("source_url") or default_source_url), max_chars=2_048),
    )


class _CauseListTableParser(HTMLParser):
    """Minimal stdlib HTML table parser for official sci.gov.in / HC cause-list pages."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_table = False
        self._in_row = False
        self._in_cell = False
        self._cell_is_header = False
        self._cur_cell: list[str] = []
        self._cur_row: list[tuple[bool, str]] = []
        self.tables: list[list[list[tuple[bool, str]]]] = []
        self._cur_table: list[list[tuple[bool, str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _ = attrs
        t = tag.lower()
        if t == "table":
            self._in_table = True
            self._cur_table = []
        elif t == "tr" and self._in_table:
            self._in_row = True
            self._cur_row = []
        elif t in ("td", "th") and self._in_row:
            self._in_cell = True
            self._cell_is_header = t == "th"
            self._cur_cell = []
        elif t == "br" and self._in_cell:
            self._cur_cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            text = " ".join("".join(self._cur_cell).split())
            self._cur_row.append((self._cell_is_header, text))
            self._in_cell = False
        elif t == "tr" and self._in_row:
            if self._cur_row:
                self._cur_table.append(self._cur_row)
            self._in_row = False
        elif t == "table" and self._in_table:
            if self._cur_table:
                self.tables.append(self._cur_table)
            self._in_table = False

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cur_cell.append(data)


def _map_header_col(header: str) -> str | None:
    h = header.strip().lower()
    if any(k in h for k in ("item", "sr", "sl")):
        return "item_number"
    if "cnr" in h:
        return "cnr"
    if "case" in h:
        return "case_number"
    if any(k in h for k in ("part", "title", "petitioner", "cause title")):
        return "parties"
    if any(k in h for k in ("advocate", "counsel", "lawyer")):
        return "advocates"
    if any(k in h for k in ("purpose", "stage", "remark", "listing")):
        return "purpose"
    if "bench" in h or "court hall" in h:
        return "bench"
    if "judge" in h or "coram" in h:
        return "judge"
    if "date" in h:
        return "cause_list_date"
    return None


def parse_cause_list_feed(
    payload: str | bytes | Mapping[str, Any] | Sequence[Any],
    *,
    court: str,
    cause_list_date: Date | str | None = None,
    bench: str | None = None,
    judge: str | None = None,
    source_url: str = "",
    max_entries: int = 5000,
) -> list[CauseListEntry]:
    """Parse an official JSON, JSONL, or HTML daily cause-list feed into CauseListEntry records."""
    _validate_feed_url(source_url)
    entry_cap = max(1, int(max_entries))
    date_str = cause_list_date.isoformat() if isinstance(cause_list_date, Date) else str(cause_list_date or "")[:10]

    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", errors="replace")

    if isinstance(payload, Mapping):
        items = (
            payload.get("entries")
            or payload.get("results")
            or payload.get("data")
            or payload.get("cause_list")
            or payload.get("items")
            or []
        )
        return [
            _normalize_entry(
                it,
                default_court=court,
                default_date=date_str,
                default_bench=bench,
                default_judge=judge,
                default_source_url=source_url,
            )
            for it in list(items)[:entry_cap]
            if isinstance(it, Mapping)
        ]

    if isinstance(payload, Sequence) and not isinstance(payload, str):
        return [
            _normalize_entry(
                it,
                default_court=court,
                default_date=date_str,
                default_bench=bench,
                default_judge=judge,
                default_source_url=source_url,
            )
            for it in list(payload)[:entry_cap]
            if isinstance(it, (CauseListEntry, Mapping))
        ]

    raw_text = str(payload).strip()
    if not raw_text:
        return []

    if raw_text.startswith(("{", "[")):
        try:
            loaded = json.loads(raw_text)
            return parse_cause_list_feed(
                loaded,
                court=court,
                cause_list_date=date_str,
                bench=bench,
                judge=judge,
                source_url=source_url,
                max_entries=entry_cap,
            )
        except json.JSONDecodeError:
            # May be JSONL (multiple lines of JSON objects)
            entries: list[CauseListEntry] = []
            for line in raw_text.splitlines():
                if len(entries) >= entry_cap:
                    break
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if isinstance(obj, Mapping):
                    entries.append(
                        _normalize_entry(
                            obj,
                            default_court=court,
                            default_date=date_str,
                            default_bench=bench,
                            default_judge=judge,
                            default_source_url=source_url,
                        )
                    )
            return entries

    # HTML daily cause list table parsing (sci.gov.in / High Courts)
    parser = _CauseListTableParser()
    parser.feed(raw_text)
    entries = []
    for table in parser.tables:
        if len(entries) >= entry_cap:
            break
        if len(table) < 2:
            continue
        header_row = table[0]
        col_map: dict[int, str] = {}
        for idx, (_, cell_text) in enumerate(header_row):
            mapped = _map_header_col(cell_text)
            if mapped:
                col_map[idx] = mapped
        if not col_map:
            continue
        for row in table[1:]:
            if len(entries) >= entry_cap:
                break
            if all(is_hdr for is_hdr, _ in row):
                continue
            row_dict: dict[str, Any] = {}
            for idx, (_, cell_text) in enumerate(row):
                field_name = col_map.get(idx)
                if field_name and cell_text:
                    row_dict[field_name] = cell_text
            if row_dict.get("case_number") or row_dict.get("parties") or row_dict.get("cnr"):
                entries.append(
                    _normalize_entry(
                        row_dict,
                        default_court=court,
                        default_date=date_str,
                        default_bench=bench,
                        default_judge=judge,
                        default_source_url=source_url,
                    )
                )
    return entries


def _court_matches(entry_court: str, requested: str) -> bool:
    req = requested.strip().lower()
    ec = entry_court.strip().lower()
    if not req:
        return True
    if req == ec or req in ec or ec in req:
        return True
    canon_req = (canonicalize_court(requested) or "").lower()
    canon_entry = (canonicalize_court(entry_court) or "").lower()
    if canon_req and canon_entry and canon_req == canon_entry:
        return True
    if canon_req and (canon_req == ec or canon_req in ec):
        return True
    if canon_entry and (canon_entry == req or canon_entry in req):
        return True
    return False


def _build_bucket_https_url(settings: Settings, key: str) -> str | None:
    if not settings.bucket_endpoint or not settings.bucket_name:
        return None
    ep = settings.bucket_endpoint.strip().rstrip("/")
    if "://" not in ep:
        ep = f"https://{ep}"
    parsed = urlsplit(ep)
    netloc = parsed.netloc
    clean_key = key.lstrip("/")
    if settings.bucket_url_style == "vhost":
        if not netloc.lower().startswith(f"{settings.bucket_name.lower()}."):
            netloc = f"{settings.bucket_name}.{netloc}"
        return f"{parsed.scheme}://{netloc}/{clean_key}"
    return f"{parsed.scheme}://{netloc}/{settings.bucket_name}/{clean_key}"


def _read_httpx_text_bounded(
    client: httpx.Client,
    url: str,
    *,
    max_bytes: int | None = None,
) -> str | None:
    """Stream an HTTP response with a hard byte cap before decoding it."""
    limit = MAX_BUCKET_CAUSE_LIST_BYTES if max_bytes is None else int(max_bytes)
    with client.stream("GET", url) as resp:
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        cl_raw = (resp.headers.get("content-length") or "").strip()
        if cl_raw.isdigit() and int(cl_raw) > limit:
            log.warning(
                "Bucket cause list %s Content-Length %s exceeds the %d-byte cap.",
                url,
                cl_raw,
                limit,
            )
            return None
        buf = bytearray()
        for chunk in resp.iter_bytes(chunk_size=65_536):
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > limit:
                log.warning(
                    "Bucket cause list %s exceeded the %d-byte safety cap.",
                    url,
                    limit,
                )
                return None
        return bytes(buf).decode("utf-8", errors="replace")


def fetch_bucket_cause_lists_text(
    settings: Settings,
    *,
    transport: httpx.BaseTransport | None = None,
    timeout_s: float = 5.0,
) -> str | None:
    """Safely fetch ``current/cause_lists.jsonl`` from S3/Tigris bucket without crashing if missing."""
    if not settings.has_bucket_config or settings.offline_only or not settings.bucket_name:
        return None

    # 1. Explicit httpx transport (tests)
    if transport is not None:
        url = _build_bucket_https_url(settings, _BUCKET_CACHE_KEY_PREFIX)
        if not url:
            return None
        try:
            with httpx.Client(transport=transport, timeout=timeout_s, follow_redirects=False) as client:
                return _read_httpx_text_bounded(client, url)
        except Exception:
            log.warning("Failed to fetch bucket cause lists via httpx from %s", url, exc_info=True)
            return None

    # 2. boto3 when available and credentials are present
    if settings.bucket_access_key_id and settings.bucket_secret_access_key and settings.bucket_endpoint:
        try:
            import boto3  # type: ignore[import-untyped]
            from botocore.config import Config  # type: ignore[import-untyped]

            ep = settings.bucket_endpoint.strip()
            if "://" not in ep:
                ep = f"https://{ep}"
            addressing_style = "virtual" if settings.bucket_url_style == "vhost" else "path"
            boto_cfg = Config(
                connect_timeout=10,
                read_timeout=30,
                retries={"max_attempts": 3, "mode": "adaptive"},
                s3={"addressing_style": addressing_style},
            )
            s3 = boto3.client(
                "s3",
                endpoint_url=ep,
                aws_access_key_id=settings.bucket_access_key_id,
                aws_secret_access_key=settings.bucket_secret_access_key,
                region_name=settings.bucket_region or "auto",
                config=boto_cfg,
            )
            obj = s3.get_object(Bucket=settings.bucket_name, Key=_BUCKET_CACHE_KEY_PREFIX)
            content_length = obj.get("ContentLength") if isinstance(obj, Mapping) else None
            if content_length is not None and int(content_length) > MAX_BUCKET_CAUSE_LIST_BYTES:
                log.warning(
                    "Bucket cause list ContentLength %s exceeds the %d-byte cap.",
                    content_length,
                    MAX_BUCKET_CAUSE_LIST_BYTES,
                )
                return None
            body = obj["Body"]
            try:
                data = body.read(MAX_BUCKET_CAUSE_LIST_BYTES + 1)
            except TypeError:  # test doubles exposing read() without a size
                data = body.read()
            if isinstance(data, (bytes, bytearray)) and len(data) > MAX_BUCKET_CAUSE_LIST_BYTES:
                log.warning(
                    "Bucket cause list exceeded the %d-byte safety cap.",
                    MAX_BUCKET_CAUSE_LIST_BYTES,
                )
                return None
            return data.decode("utf-8", errors="replace") if isinstance(data, (bytes, bytearray)) else str(data)
        except ImportError:
            pass
        except Exception:
            log.warning(
                "Failed to fetch s3://%s/%s via boto3",
                settings.bucket_name,
                _BUCKET_CACHE_KEY_PREFIX,
                exc_info=True,
            )
            return None

    # 3. DuckDB httpfs fallback (slim runtime containers without boto3)
    if settings.bucket_access_key_id:
        try:
            from .duckdb_store import _sql_literal, build_s3_secret_sql

            secret_sql = build_s3_secret_sql(settings)
            if secret_sql:
                s3_uri = f"s3://{settings.bucket_name}/{_BUCKET_CACHE_KEY_PREFIX}"
                con = duckdb.connect(":memory:")
                try:
                    if settings.duckdb_ext_dir is not None:
                        con.execute(
                            f"SET extension_directory={_sql_literal(str(settings.duckdb_ext_dir))}"
                        )
                    con.execute("SET autoinstall_known_extensions=false")
                    con.execute("SET autoload_known_extensions=false")
                    con.execute("LOAD httpfs")
                    con.execute("SET http_timeout=4000")
                    con.execute("SET http_retries=2")
                    con.execute(secret_sql)
                    try:
                        row = con.execute(
                            "SELECT content FROM read_text(?, maximum_object_size=?)",
                            [s3_uri, MAX_BUCKET_CAUSE_LIST_BYTES],
                        ).fetchone()
                    except duckdb.Error:
                        # Older DuckDB bindings lack maximum_object_size; fall
                        # back to a read-then-check (still bounded before parse).
                        row = con.execute(
                            "SELECT content FROM read_text(?)", [s3_uri]
                        ).fetchone()
                    if row and row[0]:
                        content = str(row[0])
                        if len(content.encode("utf-8", errors="replace")) > MAX_BUCKET_CAUSE_LIST_BYTES:
                            log.warning(
                                "Bucket cause list exceeded the %d-byte safety cap.",
                                MAX_BUCKET_CAUSE_LIST_BYTES,
                            )
                            return None
                        return content
                finally:
                    con.close()
        except Exception:
            log.warning(
                "Failed to fetch s3://%s/%s via DuckDB httpfs",
                settings.bucket_name,
                _BUCKET_CACHE_KEY_PREFIX,
                exc_info=True,
            )
        return None

    # 4. Unauthenticated public HTTPS endpoint fallback
    url = _build_bucket_https_url(settings, _BUCKET_CACHE_KEY_PREFIX)
    if url:
        try:
            with httpx.Client(timeout=timeout_s, follow_redirects=False) as client:
                return _read_httpx_text_bounded(client, url)
        except Exception:
            log.warning("Failed to fetch public bucket cause lists from %s", url, exc_info=True)
    return None


def _is_valid_iso_date(val: str) -> bool:
    if len(val) < 10:
        return False
    try:
        Date.fromisoformat(val[:10])
        return True
    except ValueError:
        return False


class CauseListStore:
    """Reader and filter engine over local SQLite/JSONL cause lists, bucket live sync, and official feeds."""

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        jsonl_paths: Sequence[Path | str] | None = None,
        data_dir: Path | str | None = None,
        entries: Sequence[CauseListEntry | Mapping[str, Any]] | None = None,
        settings: Settings | None = None,
        bucket_ttl_s: float = DEFAULT_BUCKET_CACHE_TTL_S,
        bucket_fetcher: Callable[[], str | bytes | None] | None = None,
        bucket_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._db_paths: list[Path] = []
        self._jsonl_paths: list[Path] = []
        self._in_memory: list[CauseListEntry] = [
            _normalize_entry(e) for e in (entries or ())
        ]
        self._settings = settings
        self._bucket_ttl_s = max(0.0, float(bucket_ttl_s))
        self._bucket_fetcher = bucket_fetcher
        self._bucket_transport = bucket_transport
        self._instance_bucket_cache: tuple[float, list[CauseListEntry]] | None = None
        # Short-lived snapshot cache: a single request calls search/latest_date/
        # covered_forums on the same store, which previously re-read every source
        # three or four times.
        self._entries_cache: tuple[float, list[CauseListEntry]] | None = None
        self._entries_cache_ttl_s = 5.0

        if db_path is not None:
            self._db_paths.append(Path(db_path))
        if jsonl_paths is not None:
            self._jsonl_paths.extend(Path(p) for p in jsonl_paths)
        if data_dir is not None:
            ddir = Path(data_dir)
            for cand in (ddir / "cause_lists.sqlite", ddir / "nyaya-core.sqlite"):
                if cand.is_file() and cand not in self._db_paths:
                    self._db_paths.append(cand)
            cl_jsonl = ddir / "cause_lists.jsonl"
            if cl_jsonl.is_file() and cl_jsonl not in self._jsonl_paths:
                self._jsonl_paths.append(cl_jsonl)
            cl_dir = ddir / "cause_lists"
            if cl_dir.is_dir():
                for p in sorted(cl_dir.glob("*.jsonl")):
                    if p not in self._jsonl_paths:
                        self._jsonl_paths.append(p)

    def _load_sqlite_entries(self, db_path: Path) -> list[CauseListEntry]:
        if not db_path.is_file():
            return []
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(uri, uri=True)
            con.row_factory = sqlite3.Row
            tbl = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cause_lists'"
            ).fetchone()
            if tbl is None:
                return []
            rows = con.execute("SELECT * FROM cause_lists").fetchall()
            return self._rows_to_entries(rows)
        finally:
            if con is not None:
                con.close()

    @staticmethod
    def _rows_to_entries(rows: Sequence[sqlite3.Row]) -> list[CauseListEntry]:
        out: list[CauseListEntry] = []
        for r in rows:
            keys = set(r.keys())
            adv_raw = (
                r["advocates"]
                if "advocates" in keys
                else (r["advocates_json"] if "advocates_json" in keys else None)
            )
            out.append(
                _normalize_entry(
                    {
                        "court": r["court"] if "court" in keys else "",
                        "cause_list_date": r["cause_list_date"] if "cause_list_date" in keys else "",
                        "bench": r["bench"] if "bench" in keys else None,
                        "judge": r["judge"] if "judge" in keys else None,
                        "item_number": r["item_number"] if "item_number" in keys else None,
                        "case_number": r["case_number"] if "case_number" in keys else None,
                        "cnr": r["cnr"] if "cnr" in keys else None,
                        "parties": r["parties"] if "parties" in keys else None,
                        "advocates": adv_raw,
                        "purpose": r["purpose"] if "purpose" in keys else None,
                        "source_url": r["source_url"] if "source_url" in keys else "",
                    }
                )
            )
        return out

    def _search_sqlite_entries(
        self,
        db_path: Path,
        *,
        court: str | None,
        target_date: str | None,
        bench: str | None,
        judge: str | None,
        party: str | None,
        advocate: str | None,
        case_number: str | None,
        cnr: str | None,
        fetch_limit: int,
    ) -> list[CauseListEntry]:
        """Filter a SQLite cause-list table in SQL with a bounded LIMIT."""
        if not db_path.is_file() or fetch_limit <= 0:
            return []
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(uri, uri=True)
            con.row_factory = sqlite3.Row
            cols = {
                str(r[1])
                for r in con.execute("PRAGMA table_info(cause_lists)").fetchall()
            }
            if not cols:
                return []
            clauses: list[str] = []
            params: list[Any] = []

            def _like(column: str, value: str) -> None:
                if column in cols:
                    clauses.append(f"lower({column}) LIKE ?")
                    params.append(f"%{value.lower()}%")

            if target_date and "cause_list_date" in cols:
                clauses.append("substr(cause_list_date, 1, 10) = ?")
                params.append(target_date)
            if court and "court" in cols:
                terms = [court.strip().lower()]
                canon = (canonicalize_court(court) or "").lower()
                if canon and canon not in terms:
                    terms.append(canon)
                ors: list[str] = []
                for term in terms:
                    ors.append("lower(court) LIKE ?")
                    params.append(f"%{term}%")
                for term in terms:
                    ors.append("? LIKE '%' || lower(court) || '%'")
                    params.append(term)
                clauses.append("(" + " OR ".join(ors) + ")")
            if bench:
                _like("bench", bench)
            if judge:
                _like("judge", judge)
            if party:
                _like("parties", party)
            if advocate:
                adv_col = "advocates" if "advocates" in cols else "advocates_json"
                if adv_col in cols:
                    _like(adv_col, advocate)
            if case_number:
                _like("case_number", case_number)
            if cnr and "cnr" in cols:
                clauses.append("upper(trim(cnr)) = ?")
                params.append(cnr.strip().upper())

            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = f"SELECT * FROM cause_lists{where} LIMIT ?"
            params.append(max(1, int(fetch_limit)))
            return self._rows_to_entries(con.execute(sql, params).fetchall())
        except sqlite3.Error:
            return self._load_sqlite_entries(db_path)
        finally:
            if con is not None:
                con.close()

    def _load_jsonl_entries(self, jsonl_path: Path) -> list[CauseListEntry]:
        if not jsonl_path.is_file():
            return []
        try:
            if jsonl_path.stat().st_size > MAX_BUCKET_CAUSE_LIST_BYTES:
                log.warning(
                    "Cause-list JSONL %s exceeds the %d-byte safety cap; ignoring.",
                    jsonl_path,
                    MAX_BUCKET_CAUSE_LIST_BYTES,
                )
                return []
        except OSError:
            return []
        return self._parse_jsonl_payload(jsonl_path.read_text(encoding="utf-8"))

    @staticmethod
    def _parse_jsonl_payload(raw_text: str | bytes | None) -> list[CauseListEntry]:
        if raw_text is None:
            return []
        if isinstance(raw_text, bytes):
            raw_bytes = raw_text
        else:
            raw_bytes = str(raw_text).encode("utf-8", errors="replace")
        if len(raw_bytes) > MAX_BUCKET_CAUSE_LIST_BYTES:
            log.warning(
                "Cause-list payload exceeds the %d-byte safety cap; refusing to parse.",
                MAX_BUCKET_CAUSE_LIST_BYTES,
            )
            return []
        text = raw_bytes.decode("utf-8", errors="replace")
        if not text.strip():
            return []
        out: list[CauseListEntry] = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if len(out) >= MAX_CAUSE_LIST_ENTRIES:
                log.warning(
                    "Cause-list payload exceeds the %d-entry cap; truncating.",
                    MAX_CAUSE_LIST_ENTRIES,
                )
                break
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, Mapping):
                out.append(_normalize_entry(obj))
        return out

    def _load_bucket_entries(self) -> list[CauseListEntry]:
        custom_fetcher = self._bucket_fetcher is not None or self._bucket_transport is not None
        if not custom_fetcher and (
            self._settings is None
            or not self._settings.has_bucket_config
            or self._settings.offline_only
        ):
            return []
        if self._settings is not None and self._settings.offline_only:
            return []

        now_mono = time.monotonic()

        if custom_fetcher:
            if (
                self._instance_bucket_cache is not None
                and (now_mono - self._instance_bucket_cache[0]) < self._bucket_ttl_s
            ):
                return list(self._instance_bucket_cache[1])
            raw_payload: str | bytes | None = None
            try:
                if self._bucket_fetcher is not None:
                    raw_payload = self._bucket_fetcher()
                elif self._settings is not None:
                    raw_payload = fetch_bucket_cause_lists_text(
                        self._settings, transport=self._bucket_transport
                    )
            except Exception:
                log.warning("Bucket cause-list fetch failed; falling back to local data.", exc_info=True)
                if self._instance_bucket_cache is not None:
                    return list(self._instance_bucket_cache[1])
                return []

            parsed = self._parse_jsonl_payload(raw_payload)
            self._instance_bucket_cache = (now_mono, parsed)
            return list(parsed)

        assert self._settings is not None
        cache_key = (
            str(self._settings.bucket_endpoint or ""),
            str(self._settings.bucket_name or ""),
            str(self._settings.cache_dir),
        )
        with _bucket_cache_lock:
            cached = _bucket_cache.get(cache_key)
            if cached is not None and (now_mono - cached[0]) < self._bucket_ttl_s:
                return list(cached[1])

        disk_cache_path = self._settings.cache_dir / "cause_lists_bucket.jsonl"
        if disk_cache_path.is_file():
            try:
                age_s = time.time() - disk_cache_path.stat().st_mtime
                if 0 <= age_s < self._bucket_ttl_s:
                    disk_entries = self._load_jsonl_entries(disk_cache_path)
                    with _bucket_cache_lock:
                        _bucket_cache[cache_key] = (now_mono, disk_entries)
                    return list(disk_entries)
            except OSError:
                pass

        raw_text: str | None = None
        try:
            raw_text = fetch_bucket_cause_lists_text(self._settings)
        except Exception:
            log.warning("Bucket cause-list fetch failed; falling back to local data.", exc_info=True)

        if raw_text is None:
            if disk_cache_path.is_file():
                try:
                    return self._load_jsonl_entries(disk_cache_path)
                except Exception:
                    pass
            return []

        parsed = self._parse_jsonl_payload(raw_text)
        try:
            self._settings.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = disk_cache_path.with_suffix(".jsonl.tmp")
            tmp_path.write_text(raw_text, encoding="utf-8")
            tmp_path.replace(disk_cache_path)
        except OSError:
            log.warning("Failed to write bucket cause-list cache to %s", disk_cache_path, exc_info=True)

        with _bucket_cache_lock:
            _bucket_cache[cache_key] = (now_mono, parsed)
        return list(parsed)

    def _all_entries(self) -> list[CauseListEntry]:
        now = time.monotonic()
        if (
            self._entries_cache is not None
            and (now - self._entries_cache[0]) < self._entries_cache_ttl_s
        ):
            return list(self._entries_cache[1])
        all_items: list[CauseListEntry] = list(self._load_bucket_entries())
        all_items.extend(self._in_memory)
        for dbp in self._db_paths:
            all_items.extend(self._load_sqlite_entries(dbp))
        for jp in self._jsonl_paths:
            all_items.extend(self._load_jsonl_entries(jp))
        self._entries_cache = (now, all_items)
        return list(all_items)

    def covered_forums(self) -> list[str]:
        """Return sorted unique canonical court/forum codes present in this store."""
        forums: set[str] = set()
        for entry in self._all_entries():
            raw = entry.court.strip()
            if not raw:
                continue
            forums.add(canonicalize_court(raw) or raw)
        return sorted(forums)

    def latest_date(self) -> str | None:
        """Return the latest valid ISO cause-list date (YYYY-MM-DD) in this store, or None."""
        dates = [
            entry.cause_list_date[:10]
            for entry in self._all_entries()
            if _is_valid_iso_date(entry.cause_list_date)
        ]
        return max(dates) if dates else None

    def fetch_official_feed(
        self,
        url: str,
        *,
        court: str,
        cause_list_date: Date | str | None = None,
        bench: str | None = None,
        judge: str | None = None,
        transport: httpx.BaseTransport | None = None,
        offline_only: bool = False,
        timeout_s: float = 10.0,
    ) -> list[CauseListEntry]:
        """Fetch and parse an official sci.gov.in / High Court daily cause-list feed."""
        _validate_feed_url(url)
        if offline_only:
            raise StorageUnavailable(
                "Official cause-list feed fetch blocked in offline_only mode.",
                degraded_capabilities=["cause_lists"],
            )
        try:
            with httpx.Client(transport=transport, follow_redirects=True, timeout=timeout_s) as client:
                resp = client.get(url)
                resp.raise_for_status()
                body = resp.text
        except httpx.HTTPError as exc:
            raise StorageUnavailable(
                f"Failed to fetch official cause-list feed {url!r}: {exc}",
                degraded_capabilities=["cause_lists"],
            ) from exc

        parsed = parse_cause_list_feed(
            body,
            court=court,
            cause_list_date=cause_list_date,
            bench=bench,
            judge=judge,
            source_url=url,
        )
        self._in_memory.extend(parsed)
        self._entries_cache = None
        return parsed

    def search_cause_lists(
        self,
        court: str | None = None,
        date: Date | str | None = None,
        bench: str | None = None,
        judge: str | None = None,
        party: str | None = None,
        advocate: str | None = None,
        case_number: str | None = None,
        cnr: str | None = None,
        limit: int = 25,
    ) -> list[CauseListEntry]:
        """Filter cause-list entries across local SQLite, JSONL, bucket sync, and in-memory feeds.

        Filters are normalized once and pushed into the SQLite query with a
        bounded ``LIMIT``; the short-lived entry snapshot cache keeps the
        per-request ``search``/``latest_date``/``covered_forums`` calls from
        re-reading every source three or four times.
        """
        clamped_limit = max(1, min(int(limit), 100))
        for field_name, value in (
            ("court", court),
            ("bench", bench),
            ("judge", judge),
            ("party", party),
            ("advocate", advocate),
            ("case_number", case_number),
            ("cnr", cnr),
        ):
            if value is not None and len(str(value)) > MAX_FILTER_LENGTH:
                raise InvalidFilter(
                    f"{field_name} too long ({len(str(value))} chars); "
                    f"maximum is {MAX_FILTER_LENGTH}.",
                    kind=field_name,
                )
        target_date = date.isoformat() if isinstance(date, Date) else (str(date).strip()[:10] if date else None)
        court_q = court.strip() if court else None
        bench_q = bench.strip().lower() if bench and bench.strip() else None
        judge_q = judge.strip().lower() if judge and judge.strip() else None
        party_q = party.strip().lower() if party and party.strip() else None
        adv_q = advocate.strip().lower() if advocate and advocate.strip() else None
        case_q = case_number.strip().lower() if case_number and case_number.strip() else None
        cnr_q = cnr.strip().upper() if cnr and cnr.strip() else None

        def _matches(entry: CauseListEntry) -> bool:
            if court_q and not _court_matches(entry.court, court_q):
                return False
            if target_date and entry.cause_list_date != target_date:
                return False
            if bench_q and bench_q not in (entry.bench or "").lower():
                return False
            if judge_q and judge_q not in (entry.judge or "").lower():
                return False
            if party_q and party_q not in (entry.parties or "").lower():
                return False
            if adv_q and not any(adv_q in a.lower() for a in entry.advocates):
                return False
            if case_q and case_q not in (entry.case_number or "").lower():
                return False
            if cnr_q and cnr_q != (entry.cnr or "").strip().upper():
                return False
            return True

        results: list[CauseListEntry] = []

        def _collect(entries: Sequence[CauseListEntry]) -> None:
            for entry in entries:
                if len(results) >= clamped_limit:
                    return
                if _matches(entry):
                    results.append(entry)

        if not self._db_paths:
            # No SQL source: serve bucket/in-memory/JSONL through the shared
            # snapshot cache so coverage/date helpers do not reload them.
            _collect(self._all_entries())
            return results[:clamped_limit]

        # Bucket snapshot and in-memory feeds first (both already cached), then
        # SQLite with WHERE/LIMIT, then JSONL fallbacks.
        _collect(self._load_bucket_entries())
        if len(results) < clamped_limit:
            _collect(self._in_memory)

        for dbp in self._db_paths:
            remaining = clamped_limit - len(results)
            if remaining <= 0:
                break
            _collect(
                self._search_sqlite_entries(
                    dbp,
                    court=court_q,
                    target_date=target_date,
                    bench=bench,
                    judge=judge,
                    party=party,
                    advocate=advocate,
                    case_number=case_number,
                    cnr=cnr,
                    fetch_limit=min(remaining * 5, 500),
                )
            )

        for jp in self._jsonl_paths:
            if len(results) >= clamped_limit:
                break
            _collect(self._load_jsonl_entries(jp))

        return results[:clamped_limit]
