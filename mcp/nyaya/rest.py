"""Thin v2.0 REST endpoints for the Nyaya web frontend (/api/*)."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
import typing
import uuid
import weakref
from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model, field_validator
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from . import __version__
from .config import _is_truthy, get_settings
from .exceptions import (
    CommercialLicenseBlocked,
    InvalidFilter,
    NotFound,
    QueryTimeout,
    QueryTooBroad,
    StorageUnavailable,
)
from .limits import (
    MAX_API_RESULT_CHARS,
    MAX_CITATION_LENGTH,
    MAX_FILTER_LENGTH,
    MAX_LIMIT,
    MAX_QUERY_LENGTH,
    MAX_VERIFY_QUOTE_LENGTH,
    validate_limit,
    validate_offset,
    validate_text_length,
)
from .models import AnalyticsTier, CourtTier, JudgmentSearchQuery
from .preview.mcp_bridge import (
    build_jsonrpc_envelope,
    get_cached_bridge,
)
from .sanitize import check_publication_ban, strip_corpus_frames_deep
from .storage import enrich_corpus_status, get_analytics, get_backend, get_retrieval
from .storage.sqlite_store import SqliteStore, reconcile_corpus_sources
from .tools._util import MAX_DRAFT_TEXT_LENGTH, effective_commercial_safe
from .tools.verify_citations import QuoteCheckInput, verify_citations

log = logging.getLogger("nyaya.rest")

T = TypeVar("T")

# Hard wall-clock budgets for the two anonymous tool-runner endpoints.
PREVIEW_CALL_TIMEOUT_S = 45.0
AUDIT_BRIEF_TIMEOUT_S = 90.0
# Process-wide in-flight audit cap. The slot is held until the worker actually
# exits, not until the HTTP deadline fires, so a timed-out client cannot stack
# abandoned audit threads against the shared executor.
AUDIT_BRIEF_MAX_IN_FLIGHT = 4
_audit_semaphores: weakref.WeakKeyDictionary[Any, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _get_audit_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _audit_semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(AUDIT_BRIEF_MAX_IN_FLIGHT)
        _audit_semaphores[loop] = semaphore
    return semaphore


def _truncated_value(value: Any, *, preview_chars: int = 4096) -> dict[str, Any]:
    try:
        encoded = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        encoded = repr(value)
    return {
        "truncated": True,
        "original_chars": len(encoded),
        "preview": encoded[:preview_chars],
    }


def _cap_api_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    """Bound a REST response envelope to ``MAX_API_RESULT_CHARS`` bytes.

    Oversized responses are truncated (never streamed whole) and carry a
    ``truncated: true`` marker so clients can tell a partial result apart.
    """
    try:
        encoded = json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return payload
    if len(encoded) <= MAX_API_RESULT_CHARS:
        return payload

    capped = dict(payload)
    capped["truncated"] = True
    if "result" in capped:
        capped["result"] = _truncated_value(capped["result"])
    if isinstance(capped.get("findings"), list):
        capped["findings"] = capped["findings"][:20]
    if isinstance(capped.get("results"), list):
        capped["results"] = capped["results"][:20]
    capped["jsonrpc_response"] = {
        "jsonrpc": "2.0",
        "result": {"truncated": True},
    }
    capped["jsonrpc_request"] = {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"truncated": True},
    }
    try:
        if len(json.dumps(capped, ensure_ascii=False, default=str)) <= MAX_API_RESULT_CHARS:
            return capped
    except (TypeError, ValueError):
        pass

    # Last resort: keep scalar summary fields only.
    minimal: dict[str, Any] = {
        key: value
        for key, value in capped.items()
        if isinstance(value, (str, int, float, bool)) or value is None
    }
    minimal["truncated"] = True
    minimal["jsonrpc_response"] = {"jsonrpc": "2.0", "result": {"truncated": True}}
    return minimal


def _safe(fn: Callable[..., T], *args: Any, **kwargs: Any) -> Any:
    """Run a synchronous storage/retrieval function in a worker thread."""
    return asyncio.to_thread(fn, *args, **kwargs)


def _redact_tool_error_payload(raw_json: Any, request_id: str | None) -> Any:
    """Strip internal storage detail from a tool result before it leaves the server.

    Tool results wrap :class:`StorageUnavailable` as ``{"error": {...}}`` with
    the raw backend message, which can name absolute paths, parquet URIs and
    bucket prefixes. Keep that detail in the server log and return a stable
    code plus the request id.
    """
    if not isinstance(raw_json, dict):
        return raw_json
    err = raw_json.get("error")
    if not isinstance(err, dict):
        return raw_json
    code = str(err.get("code") or "")
    if code != "storage_unavailable":
        return raw_json
    log.warning(
        "tool storage error redacted (request_id=%s): %s",
        request_id,
        err.get("message"),
    )
    redacted: dict[str, Any] = {
        "code": "storage_unavailable",
        "message": "A required storage backend is temporarily unavailable.",
    }
    if request_id:
        redacted["request_id"] = request_id
    return {"error": redacted}


def _query_commercial_safe(request: Request) -> bool:
    raw = request.query_params.get("commercial_safe_only")
    return bool(_is_truthy(raw) or get_settings().commercial_safe_only)


_BAN_SCAN_CARD_FIELDS = (
    "title",
    "snippet",
    "cnr",
    "case_id",
    "court",
    "court_name",
    "court_code",
    "bench",
    "author_judge",
    "disposal_nature",
    "case_type",
)


def _card_is_publication_banned(card: Any) -> bool:
    """Apply the same record-level publication-ban check the MCP tool applies.

    ``/api/judgments`` previously serialized cards straight from the retrieval
    engine, so sealed/in-camera and victim-identity-suppressed records the MCP
    tool withheld were returned by REST. Scan every metadata/excerpt field the
    response would expose and drop blocked cards.
    """

    def _field(name: str) -> Any:
        if isinstance(card, dict):
            return card.get(name)
        return getattr(card, name, None)

    parts = [str(value) for value in (_field(name) for name in _BAN_SCAN_CARD_FIELDS) if value]
    coram = _field("coram")
    if isinstance(coram, (list, tuple)):
        parts.extend(str(value) for value in coram if value)
    if not parts:
        return False
    return check_publication_ban("\n".join(parts)).blocked


def _error_response(exc: Exception, request: Request | None = None) -> JSONResponse:
    """Build a safe JSON error response without leaking internal details."""
    request_id = (
        getattr(getattr(request, "state", None), "request_id", None)
        if request is not None
        else None
    )

    def _with_rid(payload: dict[str, Any]) -> dict[str, Any]:
        if request_id:
            payload["request_id"] = request_id
        return payload

    if isinstance(exc, StorageUnavailable):
        log.warning("Storage unavailable (request_id=%s)", request_id, exc_info=True)
        return JSONResponse(
            _with_rid({"error": "storage_unavailable"}),
            status_code=503,
        )
    if isinstance(exc, CommercialLicenseBlocked):
        return JSONResponse(
            _with_rid(
                {
                    "error": "commercial_license_blocked",
                    "detail": exc.message,
                    "license_spdx": exc.license_spdx,
                }
            ),
            status_code=403,
        )
    if isinstance(exc, (QueryTooBroad, InvalidFilter)):
        return JSONResponse(
            _with_rid({"error": exc.code, "detail": exc.message}),
            status_code=400,
        )
    if isinstance(exc, NotFound):
        return JSONResponse(
            _with_rid({"error": "not_found", "detail": exc.message}),
            status_code=404,
        )
    if isinstance(exc, QueryTimeout):
        return JSONResponse(
            _with_rid({"error": "query_timeout", "detail": exc.message}),
            status_code=504,
        )

    log.error("Internal error (request_id=%s)", request_id, exc_info=True)
    return JSONResponse(_with_rid({"error": "internal_error"}), status_code=500)


class _CorpusStatusCache:
    """Short-TTL single-flight cache for public corpus-status snapshots.

    ``backend.corpus_status`` runs a battery of SQLite COUNT(*)/health queries
    and ``enrich_corpus_status`` probes the remote LanceDB/DuckDB cold tier.
    Public status routes must not run that once per request, so reuse the same
    TTL/single-flight pattern as ``/health``.
    """

    def __init__(self, ttl_s: float = 15.0) -> None:
        self.ttl_s = max(1.0, float(ttl_s))
        self._values: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
        self._locks: dict[tuple[Any, ...], asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    def clear(self) -> None:
        self._values.clear()
        self._locks.clear()

    async def get(
        self,
        key: tuple[Any, ...],
        collect: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        # asyncio locks bind to the loop that first awaits them. A process-wide
        # cache reused from a new loop (tests, reload, embedded app) must drop
        # the old locks rather than raise "bound to a different event loop".
        loop = asyncio.get_running_loop()
        if getattr(self, "_loop", None) is not loop:
            self._values.clear()
            self._locks.clear()
            self._guard = asyncio.Lock()
            self._loop = loop
        entry = self._values.get(key)
        if entry is not None and time.monotonic() - entry[0] < self.ttl_s:
            return entry[1]
        async with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[key] = lock
        async with lock:
            entry = self._values.get(key)
            if entry is not None and time.monotonic() - entry[0] < self.ttl_s:
                return entry[1]
            value = await asyncio.to_thread(collect)
            self._values[key] = (time.monotonic(), value)
            if len(self._values) > 64:
                oldest = min(self._values, key=lambda k: self._values[k][0])
                if oldest != key:
                    self._values.pop(oldest, None)
                    self._locks.pop(oldest, None)
            return value


_CORPUS_STATUS_CACHE = _CorpusStatusCache()


async def _build_corpus_status_dict(
    request: Request,
    *,
    include_health_status: bool = False,
) -> dict[str, Any]:
    cs_only = _query_commercial_safe(request)
    court = request.query_params.get("court") or None
    backend = get_backend()

    def _collect() -> dict[str, Any]:
        resp = backend.corpus_status(
            court=court,
            include_sources=True,
            commercial_safe_only=cs_only,
        )
        if hasattr(resp, "counts"):
            resp = reconcile_corpus_sources(
                enrich_corpus_status(resp, commercial_safe_only=cs_only)
            )
        data = resp.model_dump(mode="json") if hasattr(resp, "model_dump") else dict(resp)
        data.setdefault("version", __version__)
        data.setdefault("service_version", __version__)
        if include_health_status:
            data["status"] = "healthy"
            data["backends"] = data.get("tiers", {"sqlite_core": "ok"})
        return data

    # Include the bound method identity so a rebound/replaced backend (tests,
    # corpus reload) does not serve a snapshot describing the previous one.
    # A weakref (rather than id()) prevents a recycled id from reusing a
    # snapshot that belongs to a collected backend instance.
    status_fn = getattr(backend, "corpus_status", None)
    fn_marker = id(getattr(status_fn, "__func__", status_fn))
    try:
        owner: Any = weakref.ref(backend)
    except TypeError:
        owner = id(backend)
    key = (owner, fn_marker, court, cs_only, include_health_status)
    try:
        return await _CORPUS_STATUS_CACHE.get(key, _collect)
    except Exception:
        if not include_health_status:
            raise
        return {
            "status": "degraded",
            "version": __version__,
            "service_version": __version__,
            "as_of": None,
            "backends": {"sqlite_core": "unavailable"},
            "counts": {},
        }


async def corpus_status_endpoint(request: Request) -> JSONResponse:
    """GET /api/corpus-status (and /api/corpus-stats) -> CorpusStatusResponse JSON."""
    try:
        payload = await _build_corpus_status_dict(request, include_health_status=False)
        return JSONResponse(payload)
    except Exception as exc:
        log.warning("corpus_status endpoint failed", exc_info=True)
        return _error_response(exc, request)


async def acts_endpoint(request: Request) -> JSONResponse:
    """GET /api/acts?jurisdiction=&category=&q=&limit=50&offset=0&commercial_safe_only= -> {items, total, limit, offset}."""
    try:
        raw_limit = int(request.query_params.get("limit", "50"))
        limit = max(1, min(raw_limit, MAX_LIMIT))
        offset = validate_offset(request.query_params.get("offset", "0"))
    except (ValueError, InvalidFilter):
        return JSONResponse(
            {"error": "bad_request", "detail": "limit/offset must be integers"},
            status_code=400,
        )

    jurisdiction = request.query_params.get("jurisdiction") or None
    category = request.query_params.get("category") or None
    q = request.query_params.get("q") or None
    try:
        validate_text_length(q, MAX_QUERY_LENGTH, field="q")
        validate_text_length(jurisdiction, MAX_FILTER_LENGTH, field="jurisdiction")
        validate_text_length(category, MAX_FILTER_LENGTH, field="category")
    except InvalidFilter as exc:
        return JSONResponse({"error": "bad_request", "detail": exc.message}, status_code=400)
    cs_only = _query_commercial_safe(request)

    try:
        res = await _safe(
            get_backend().browse_statute,
            act=None,
            query=q,
            jurisdiction=jurisdiction,
            category=category,
            limit=limit,
            offset=offset,
            commercial_safe_only=cs_only,
        )
        items: list[dict[str, Any]] = []
        for a in res.acts:
            d = a.model_dump(mode="json")
            d.setdefault("kind", a.category)
            d.setdefault("source", a.provenance.source_name)
            d.setdefault("license_spdx", a.provenance.license_spdx)
            d.setdefault("commercial_safe", a.provenance.commercial_safe)
            d.setdefault("as_of", a.provenance.as_of.isoformat())
            items.append(d)
        return JSONResponse(
            {
                "items": strip_corpus_frames_deep(items),
                "total": res.total,
                "limit": limit,
                "offset": offset,
            }
        )
    except Exception as exc:
        log.warning("acts endpoint failed", exc_info=True)
        return _error_response(exc, request)


async def judgments_endpoint(request: Request) -> JSONResponse:
    """GET /api/judgments?tier=&court=&year_from=&year_to=&q=&limit=50&offset=0&commercial_safe_only=."""
    try:
        limit = min(validate_limit(request.query_params.get("limit", "50"), default=50), 100)
        offset = validate_offset(request.query_params.get("offset", "0"))
        year_from_raw = request.query_params.get("year_from")
        year_to_raw = request.query_params.get("year_to")
        year_from = int(year_from_raw) if year_from_raw else None
        year_to = int(year_to_raw) if year_to_raw else None
    except (ValueError, InvalidFilter):
        return JSONResponse(
            {"error": "bad_request", "detail": "limit/offset/year_from/year_to must be integers"},
            status_code=400,
        )
    for year_field, year_value in (("year_from", year_from), ("year_to", year_to)):
        if year_value is not None and not 1900 <= year_value <= 2100:
            return JSONResponse(
                {"error": "bad_request", "detail": f"{year_field} must be between 1900 and 2100"},
                status_code=400,
            )

    tier_raw = (request.query_params.get("tier") or "").strip().lower()
    tier_map: dict[str, CourtTier] = {
        "sc": "supreme_court",
        "supreme_court": "supreme_court",
        "hc": "high_court",
        "high_court": "high_court",
        "tribunal": "tribunal",
        "district": "district_court",
        "district_court": "district_court",
        "all": "all",
    }
    tier: CourtTier = tier_map.get(tier_raw, "supreme_court")
    court = request.query_params.get("court") or None
    q = request.query_params.get("q") or None
    try:
        validate_text_length(q, MAX_QUERY_LENGTH, field="q")
        validate_text_length(court, MAX_FILTER_LENGTH, field="court")
    except InvalidFilter as exc:
        return JSONResponse({"error": "bad_request", "detail": exc.message}, status_code=400)
    cs_only = _query_commercial_safe(request)

    try:
        backend = get_backend()
        # Fast path for in-memory test backends when no query is supplied
        if hasattr(backend, "judgments") and not q and isinstance(getattr(backend, "judgments", None), dict):
            all_metas = [
                m
                for m in backend.judgments.values()  # type: ignore[attr-defined]
                if (not cs_only or m.provenance.commercial_safe)
                and (not court or m.court_code.lower() == court.lower())
                and (year_from is None or (m.year or 0) >= year_from)
                and (year_to is None or (m.year or 9999) <= year_to)
            ]
            sliced = all_metas[offset : offset + limit]
            items = []
            blocked = 0
            for m in sliced:
                card = SqliteStore._meta_to_card(m).model_dump(mode="json")
                card["license_spdx"] = m.provenance.license_spdx
                card["commercial_safe"] = m.provenance.commercial_safe
                if _card_is_publication_banned(card):
                    blocked += 1
                    continue
                items.append(card)
            return JSONResponse(
                {
                    "items": strip_corpus_frames_deep(items),
                    "total": max(0, len(all_metas) - blocked),
                    "total_is_estimate": blocked > 0,
                    "limit": limit,
                    "offset": offset,
                }
            )

        effective_limit = min(limit, 25)
        search_q = JudgmentSearchQuery(
            query=q,
            court_tier=tier,
            court=court,
            year_from=year_from,
            year_to=year_to,
            commercial_safe_only=cs_only,
            limit=effective_limit,
            offset=offset,
        )
        resp = await _safe(get_retrieval().search_judgments, search_q)
        items = []
        blocked = 0
        for c in resp.results:
            if _card_is_publication_banned(c):
                blocked += 1
                continue
            d = c.model_dump(mode="json")
            d["license_spdx"] = c.provenance.license_spdx
            d["commercial_safe"] = c.provenance.commercial_safe
            items.append(d)
        total = resp.total if resp.total is not None else len(items)
        return JSONResponse(
            {
                "items": strip_corpus_frames_deep(items),
                "total": max(0, total - blocked),
                "total_is_estimate": resp.total_is_estimate or blocked > 0,
                "limit": effective_limit,
                "offset": offset,
            }
        )
    except Exception as exc:
        log.warning("judgments endpoint failed", exc_info=True)
        return _error_response(exc, request)


async def analytics_endpoint(request: Request) -> JSONResponse:
    """GET /api/analytics?dataset=hc&group_by=year&court=&state=&year_from=&year_to=&top_n=25&limit=&commercial_safe_only=."""
    try:
        top_n_raw = (
            request.query_params.get("top_n")
            or request.query_params.get("limit")
            or "25"
        )
        top_n = max(1, min(int(top_n_raw), 100))
        year_from_raw = request.query_params.get("year_from")
        year_to_raw = request.query_params.get("year_to")
        year_from = int(year_from_raw) if year_from_raw else None
        year_to = int(year_to_raw) if year_to_raw else None
    except ValueError:
        return JSONResponse(
            {"error": "bad_request", "detail": "top_n/limit/year_from/year_to must be integers"},
            status_code=400,
        )

    ds_raw = (request.query_params.get("dataset") or "high_court").strip().lower()
    ds_map: dict[str, AnalyticsTier] = {
        "sc": "supreme_court",
        "supreme_court": "supreme_court",
        "hc": "high_court",
        "high_court": "high_court",
        "district": "district_court",
        "district_court": "district_court",
        "tribunal": "tribunal",
        "regulator": "regulator",
    }
    valid_ds = "sc, supreme_court, hc, high_court, district, district_court, tribunal, regulator"
    if ds_raw == "all":
        return JSONResponse(
            {
                "error": "query_too_broad",
                "detail": (
                    "Analytics across dataset='all' is too broad; select a specific dataset "
                    f"({valid_ds})."
                ),
            },
            status_code=400,
        )
    if ds_raw not in ds_map:
        return JSONResponse(
            {
                "error": "invalid_filter",
                "detail": f"Invalid dataset {ds_raw!r}. Valid datasets: {valid_ds}.",
            },
            status_code=400,
        )
    dataset = ds_map[ds_raw]
    group_by = (request.query_params.get("group_by") or "year").strip()
    cs_only = _query_commercial_safe(request)

    if cs_only and dataset == "district_court":
        return _error_response(
            CommercialLicenseBlocked(
                "District Court dataset (ddl_81m, CC-BY-NC-SA-4.0) is blocked when commercial_safe_only=True.",
                license_spdx="CC-BY-NC-SA-4.0",
            ),
            request,
        )

    filters: dict[str, Any] = {
        "court": request.query_params.get("court") or None,
        "state": request.query_params.get("state") or None,
        "judge": request.query_params.get("judge") or None,
        "act": request.query_params.get("act") or None,
        "year_from": year_from,
        "year_to": year_to,
    }

    try:
        res = await _safe(
            get_analytics().aggregate,
            dataset,
            group_by,
            filters=filters,
            top_n=top_n,
            commercial_safe_only=cs_only,
        )
        first_prov = res.provenances[0] if res.provenances else None
        rows = [
            {"key": b.key, "count": b.count, "share_pct": b.share_pct}
            for b in res.buckets
        ]
        return JSONResponse(
            {
                "dataset": res.dataset,
                "group_by": res.group_by,
                "rows": rows,
                "buckets": [b.model_dump(mode="json") for b in res.buckets],
                "total_cases": res.total_matched,
                "total_matched": res.total_matched,
                "completeness_caveat": res.completeness_caveat,
                "as_of": first_prov.as_of.isoformat() if first_prov else None,
                "commercial_safe": first_prov.commercial_safe if first_prov else (dataset != "district_court"),
                "license_spdx": first_prov.license_spdx if first_prov else ("CC-BY-NC-SA-4.0" if dataset == "district_court" else "CC-BY-4.0"),
            }
        )
    except Exception as exc:
        log.warning("analytics endpoint failed", exc_info=True)
        return _error_response(exc, request)


_TOOL_CATEGORIES: dict[str, str] = {
    "search_statutes": "statutes",
    "get_provision": "statutes",
    "get_provisions_batch": "statutes",
    "compare_provisions": "statutes",
    "browse_statute": "statutes",
    "get_provision_history": "statutes",
    "cross_reference": "statutes",
    "search_judgments": "judgments",
    "get_judgment": "judgments",
    "get_judgments_batch": "judgments",
    "trace_precedent": "judgments",
    "verify_citations": "audit",
    "get_cause_list": "audit",
    "judgment_analytics": "meta",
    "corpus_status": "meta",
}


class _VerifyQuoteItem(BaseModel):
    citation: str = Field(min_length=1, max_length=MAX_CITATION_LENGTH)
    quote: str = Field(min_length=1, max_length=MAX_VERIFY_QUOTE_LENGTH)

    @field_validator("citation", "quote")
    @classmethod
    def _require_non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value


class _AuditBriefRequest(BaseModel):
    text: str | None = None
    citations: list[str] | None = None
    verify_quotes: list[_VerifyQuoteItem] | None = None
    check_date: str | None = None
    commercial_safe_only: bool = False
    compact: bool = False


async def tools_endpoint(request: Request) -> JSONResponse:
    """GET /api/tools -> introspected 15 tools, 9 resources_count, 4 prompts_count."""
    mcp = getattr(request.app.state, "mcp", None)
    if mcp is None:
        return JSONResponse(
            {"error": "mcp_unavailable", "detail": "MCP app not registered on app.state"},
            status_code=500,
        )
    try:
        tools = await mcp.list_tools()
        resources = await mcp.list_resources()
        templates = await mcp.list_resource_templates()
        prompts = await mcp.list_prompts()
        items = []
        for t in tools:
            ann = getattr(t, "annotations", None)
            open_world = getattr(ann, "openWorldHint", None) if ann is not None else None
            mt = t.to_mcp_tool() if hasattr(t, "to_mcp_tool") else None
            name = (mt.name if mt is not None else getattr(t, "name", None)) or ""
            desc = (mt.description if mt is not None else getattr(t, "description", None)) or ""
            schema = (
                dict(mt.inputSchema)
                if mt is not None and mt.inputSchema is not None
                else dict(getattr(t, "parameters", None) or {"type": "object", "properties": {}})
            )
            items.append(
                {
                    "name": name,
                    "description": desc,
                    "open_world": bool(open_world) if open_world is not None else False,
                    "category": _TOOL_CATEGORIES.get(name, "meta"),
                    "input_schema": schema,
                }
            )
        return JSONResponse(
            {
                "items": items,
                "total": len(items),
                "resources_count": len(resources) + len(templates),
                "prompts_count": len(prompts),
            }
        )
    except Exception as exc:
        log.warning("tools endpoint failed", exc_info=True)
        return _error_response(exc, request)


def _format_tool_validation_error(exc: ValidationError) -> str:
    """Format Pydantic argument validation errors concisely without leaking raw inputs."""
    parts: list[str] = []
    errors = exc.errors()
    for err in errors[:5]:
        loc = ".".join(str(x) for x in err.get("loc") or ())
        msg = str(err.get("msg") or "invalid value")
        parts.append(f"{loc}: {msg}" if loc else msg)
    extra = len(errors) - len(parts)
    summary = "; ".join(parts) or "Invalid tool arguments."
    if extra > 0:
        summary = f"{summary} (+{extra} more)"
    return summary


_TOOL_ARGS_MODELS: weakref.WeakKeyDictionary[Any, type[BaseModel]] = (
    weakref.WeakKeyDictionary()
)


def _get_tool_args_model(
    fn: Callable[..., Any],
    tool_name: str,
    *,
    cache_key: Any | None = None,
) -> type[BaseModel]:
    key = fn if cache_key is None else cache_key
    cached = _TOOL_ARGS_MODELS.get(key)
    if cached is not None:
        return cached
    sig = inspect.signature(fn)
    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        hints = {}
    fields: dict[str, Any] = {}
    for pname, param in sig.parameters.items():
        if param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        ann = hints.get(
            pname, Any if param.annotation is inspect.Parameter.empty else param.annotation
        )
        default = ... if param.default is inspect.Parameter.empty else param.default
        fields[pname] = (ann, default)
    model = create_model(
        f"_{tool_name}_Args",
        __config__=ConfigDict(extra="forbid", arbitrary_types_allowed=True),
        **fields,
    )
    try:
        _TOOL_ARGS_MODELS[key] = model
    except TypeError:
        pass
    return model


async def _validate_preview_tool_arguments(
    mcp: Any,
    tool_name: str,
    arguments: dict[str, Any],
) -> str | None:
    """Validate MCP preview tool arguments before execution so client errors are not masked."""
    get_tool = getattr(mcp, "get_tool", None)
    if not callable(get_tool):
        return None
    try:
        tool = await get_tool(tool_name)
    except Exception:
        return None
    fn = getattr(tool, "fn", None)
    if not callable(fn):
        return None
    params = getattr(tool, "parameters", None)
    props = params.get("properties") if isinstance(params, dict) else None
    clean_args = dict(arguments)
    if isinstance(props, dict) and "commercial_safe_only" not in props:
        clean_args.pop("commercial_safe_only", None)
    try:
        from fastmcp.server.dependencies import without_injected_parameters

        wrapper_fn = without_injected_parameters(
            fn, run_in_thread=bool(getattr(tool, "run_in_thread", False))
        )
        args_model = _get_tool_args_model(wrapper_fn, tool_name, cache_key=fn)
        args_model.model_validate(clean_args)
    except ValidationError as exc:
        return _format_tool_validation_error(exc)
    except TypeError as exc:
        return str(exc) or "Invalid tool arguments."
    except Exception:
        return None
    return None


async def mcp_preview_call_endpoint(request: Request) -> JSONResponse:
    """POST /api/mcp-preview/call -> execute any of the 15 FastMCP tools deterministically."""
    mcp = getattr(request.app.state, "mcp", None)
    if mcp is None:
        return JSONResponse(
            {"error": "mcp_unavailable", "detail": "MCP app not registered on app.state"},
            status_code=500,
        )

    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return JSONResponse(
            {"error": "bad_request", "detail": "Request body must be valid JSON"},
            status_code=400,
        )
    if not isinstance(body, dict):
        return JSONResponse(
            {"error": "bad_request", "detail": "Request body must be a JSON object"},
            status_code=400,
        )

    tool_name = body.get("tool")
    arguments = body.get("arguments")
    if not isinstance(tool_name, str) or not tool_name.strip():
        return JSONResponse(
            {"error": "bad_request", "detail": "'tool' must be a non-empty string"},
            status_code=400,
        )
    if arguments is None:
        arguments = {}
    elif not isinstance(arguments, dict):
        return JSONResponse(
            {"error": "bad_request", "detail": "'arguments' must be a JSON object"},
            status_code=400,
        )

    tool_name = tool_name.strip()
    bridge = get_cached_bridge(request.app, mcp)
    if not await bridge.has_tool(tool_name):
        return JSONResponse(
            {"error": "unknown_tool", "detail": f"Unknown MCP tool: {tool_name!r}"},
            status_code=404,
        )

    call_id = f"studio_{uuid.uuid4().hex[:8]}"
    validation_msg = await _validate_preview_tool_arguments(mcp, tool_name, arguments)
    if validation_msg is not None:
        err_payload = {
            "error": {
                "code": "validation_error",
                "message": validation_msg,
            }
        }
        req_env, resp_env = build_jsonrpc_envelope(
            call_id, tool_name, arguments, err_payload, is_error=True
        )
        return JSONResponse(
            _cap_api_envelope(
                {
                    "tool": tool_name,
                    "is_error": True,
                    "duration_ms": 0.0,
                    "summary": f"validation_error: {validation_msg}",
                    "result": err_payload,
                    "jsonrpc_request": req_env,
                    "jsonrpc_response": resp_env,
                }
            )
        )

    effective_cs = effective_commercial_safe(
        bool(arguments.get("commercial_safe_only")) or _query_commercial_safe(request)
    )
    try:
        async with asyncio.timeout(PREVIEW_CALL_TIMEOUT_S):
            rec = await bridge.call_tool_logged(
                call_id,
                tool_name,
                arguments,
                commercial_safe_only=effective_cs,
                timeout_s=PREVIEW_CALL_TIMEOUT_S,
            )
    except TimeoutError:
        return JSONResponse(
            {
                "error": "timeout",
                "detail": f"Tool call exceeded its {PREVIEW_CALL_TIMEOUT_S:.0f}s budget.",
            },
            status_code=504,
        )
    request_id = getattr(getattr(request, "state", None), "request_id", None)
    raw_json = _redact_tool_error_payload(rec.raw_json, request_id)
    if raw_json is not rec.raw_json:
        # Rebuild both envelopes so the unredacted copy cannot ride along in
        # jsonrpc_response.structuredContent.
        _, resp_env = build_jsonrpc_envelope(
            rec.id, rec.name, rec.args, raw_json, is_error=True
        )
        summary = "storage_unavailable: A required storage backend is temporarily unavailable."
        jsonrpc_response = resp_env
    else:
        summary = rec.summary
        jsonrpc_response = rec.jsonrpc_response
    payload = _cap_api_envelope(
        {
            "tool": rec.name,
            "is_error": rec.is_error,
            "duration_ms": rec.duration_ms,
            "summary": summary,
            "result": raw_json,
            "jsonrpc_request": rec.jsonrpc_request,
            "jsonrpc_response": jsonrpc_response,
        }
    )
    return JSONResponse(payload)


async def audit_brief_endpoint(request: Request) -> JSONResponse:
    """POST /api/audit-brief -> deterministic 50k-char citation & quote audit without an LLM."""
    try:
        raw_body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return JSONResponse(
            {"error": "bad_request", "detail": "Request body must be valid JSON"},
            status_code=400,
        )
    if not isinstance(raw_body, dict):
        return JSONResponse(
            {"error": "bad_request", "detail": "Request body must be a JSON object"},
            status_code=400,
        )

    try:
        req = _AuditBriefRequest.model_validate(raw_body)
    except ValidationError as exc:
        return JSONResponse(
            {"error": "validation_error", "detail": str(exc)},
            status_code=422,
        )

    if req.text is not None and len(req.text) > MAX_DRAFT_TEXT_LENGTH:
        return _error_response(
            InvalidFilter(
                f"text too long ({len(req.text)} chars); maximum is {MAX_DRAFT_TEXT_LENGTH}.",
                kind="text",
            ),
            request,
        )
    for raw_citation in req.citations or ():
        try:
            validate_text_length(raw_citation, MAX_CITATION_LENGTH, field="citations")
        except InvalidFilter as exc:
            return _error_response(exc, request)

    cs_only = effective_commercial_safe(req.commercial_safe_only or _query_commercial_safe(request))
    quote_items: list[QuoteCheckInput | dict[str, str]] | None = (
        [QuoteCheckInput(citation=q.citation, quote=q.quote) for q in req.verify_quotes]
        if req.verify_quotes is not None
        else None
    )
    semaphore = _get_audit_semaphore()
    try:
        async with asyncio.timeout(AUDIT_BRIEF_TIMEOUT_S):
            await semaphore.acquire()
    except TimeoutError:
        return JSONResponse(
            {
                "error": "busy",
                "detail": "Too many citation audits are in flight; retry shortly.",
            },
            status_code=503,
        )
    t0 = time.monotonic()
    try:
        audit_task = asyncio.create_task(
            verify_citations(
                text=req.text,
                citations=req.citations,
                check_date=req.check_date,
                verify_quotes=quote_items,
                commercial_safe_only=cs_only,
                compact=req.compact,
            )
        )
        # The slot is released only when the worker-level task finishes, even
        # if this request already returned 504 or was cancelled.
        audit_task.add_done_callback(lambda _task: semaphore.release())
        async with asyncio.timeout(AUDIT_BRIEF_TIMEOUT_S):
            resp = await asyncio.shield(audit_task)
        duration_ms = round((time.monotonic() - t0) * 1000.0, 1)
        # The deep tag strip is O(n) now, but the response can still be large:
        # run it off the event loop and cap the envelope below.
        payload = await asyncio.to_thread(
            strip_corpus_frames_deep, resp.model_dump(mode="json")
        )
        call_args: dict[str, Any] = {
            "commercial_safe_only": cs_only,
            "compact": req.compact,
        }
        if req.text is not None:
            call_args["text"] = req.text
        if req.citations is not None:
            call_args["citations"] = req.citations
        if req.verify_quotes is not None:
            call_args["verify_quotes"] = [
                q.model_dump(mode="json") if hasattr(q, "model_dump") else q
                for q in req.verify_quotes
            ]
        if req.check_date is not None:
            call_args["check_date"] = req.check_date
        req_env, resp_env = build_jsonrpc_envelope(
            f"audit_{uuid.uuid4().hex[:8]}",
            "verify_citations",
            call_args,
            dict(payload),
            is_error=False,
        )
        payload["duration_ms"] = duration_ms
        payload["jsonrpc_request"] = req_env
        payload["jsonrpc_response"] = resp_env
        return JSONResponse(_cap_api_envelope(payload))
    except TimeoutError:
        return JSONResponse(
            {
                "error": "timeout",
                "detail": f"Citation audit exceeded its {AUDIT_BRIEF_TIMEOUT_S:.0f}s budget.",
            },
            status_code=504,
        )
    except Exception as exc:
        return _error_response(exc, request)


async def health_summary_endpoint(request: Request) -> JSONResponse:
    """GET /api/health-summary -> always HTTP 200, degrades gracefully if storage is unreachable."""
    payload = await _build_corpus_status_dict(request, include_health_status=True)
    return JSONResponse(payload)


def _qparam(name: str, schema: dict[str, Any], description: str) -> dict[str, Any]:
    return {"name": name, "in": "query", "required": False, "schema": schema, "description": description}


def _json_resp(desc: str) -> dict[str, Any]:
    return {"description": desc, "content": {"application/json": {"schema": {"type": "object"}}}}


def _build_openapi_spec() -> dict[str, Any]:
    """Build a valid OpenAPI 3.1.0 specification covering all REST, health, and MCP routes."""
    cs_param = _qparam("commercial_safe_only", {"type": "boolean"}, "Restrict results to commercially cleared sources.")

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Nyaya Indian Legal Intelligence API",
            "version": __version__,
            "description": "REST, Health, and Streamable HTTP MCP endpoints for Indian statutes, Constitution, concordance, judgments, and judicial analytics.",
        },
        "paths": {
            "/health": {
                "get": {
                    "summary": "Service health & 3-tier corpus status",
                    "operationId": "getHealth",
                    "responses": {"200": _json_resp("Healthy or degraded status payload")},
                }
            },
            "/mcp": {
                "post": {
                    "summary": "Streamable HTTP MCP JSON-RPC 2.0 endpoint",
                    "operationId": "mcpJsonRpc",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "responses": {"200": _json_resp("MCP JSON-RPC 2.0 response or SSE stream")},
                }
            },
            "/api/corpus-status": {
                "get": {
                    "summary": "Corpus counts, tiers, and source provenances",
                    "operationId": "getCorpusStatus",
                    "parameters": [
                        _qparam("court", {"type": "string"}, "Optional court code filter."),
                        cs_param,
                    ],
                    "responses": {"200": _json_resp("CorpusStatusResponse"), "503": _json_resp("Storage unavailable")},
                }
            },
            "/api/corpus-stats": {
                "get": {
                    "summary": "Alias for /api/corpus-status",
                    "operationId": "getCorpusStats",
                    "parameters": [
                        _qparam("court", {"type": "string"}, "Optional court code filter."),
                        cs_param,
                    ],
                    "responses": {"200": _json_resp("CorpusStatusResponse"), "503": _json_resp("Storage unavailable")},
                }
            },
            "/api/acts": {
                "get": {
                    "summary": "Browse and filter legislation catalog",
                    "operationId": "listActs",
                    "parameters": [
                        _qparam("jurisdiction", {"type": "string"}, "Jurisdiction code or state name."),
                        _qparam("category", {"type": "string"}, "Act category (central_act, state_act, constitution, regulator, etc.)."),
                        _qparam("q", {"type": "string"}, "Substring/keyword search query."),
                        _qparam("limit", {"type": "integer", "default": 50, "minimum": 1, "maximum": MAX_LIMIT}, "Page size."),
                        _qparam("offset", {"type": "integer", "default": 0, "minimum": 0}, "Pagination offset."),
                        cs_param,
                    ],
                    "responses": {"200": _json_resp("Paginated acts list"), "400": _json_resp("Invalid query parameters")},
                }
            },
            "/api/judgments": {
                "get": {
                    "summary": "Search and filter indexed judgments",
                    "operationId": "listJudgments",
                    "parameters": [
                        _qparam("tier", {"type": "string", "default": "supreme_court"}, "Court tier: sc, hc, tribunal, district, all."),
                        _qparam("court", {"type": "string"}, "Court or tribunal code."),
                        _qparam("year_from", {"type": "integer"}, "Minimum decision year."),
                        _qparam("year_to", {"type": "integer"}, "Maximum decision year."),
                        _qparam("q", {"type": "string"}, "Search query."),
                        _qparam("limit", {"type": "integer", "default": 50, "minimum": 1, "maximum": 100}, "Page size (up to 100 for fast-path listing; capped at 25 for full retrieval search)."),
                        _qparam("offset", {"type": "integer", "default": 0, "minimum": 0}, "Pagination offset."),
                        cs_param,
                    ],
                    "responses": {"200": _json_resp("Paginated judgment cards"), "400": _json_resp("Invalid query parameters")},
                }
            },
            "/api/analytics": {
                "get": {
                    "summary": "Aggregate corpus analytics across court tiers",
                    "operationId": "getAnalytics",
                    "parameters": [
                        _qparam("dataset", {"type": "string", "default": "high_court"}, "Dataset tier: sc, hc, district, tribunal, regulator."),
                        _qparam("group_by", {"type": "string", "default": "year"}, "Grouping dimension (year, court, state, judge, act, etc.)."),
                        _qparam("court", {"type": "string"}, "Court filter."),
                        _qparam("state", {"type": "string"}, "State filter."),
                        _qparam("judge", {"type": "string"}, "Judge filter."),
                        _qparam("act", {"type": "string"}, "Act filter."),
                        _qparam("year_from", {"type": "integer"}, "Start year."),
                        _qparam("year_to", {"type": "integer"}, "End year."),
                        _qparam("top_n", {"type": "integer", "default": 25, "minimum": 1, "maximum": 100}, "Maximum buckets to return."),
                        _qparam("limit", {"type": "integer", "default": 25, "minimum": 1, "maximum": 100}, "Alias for top_n."),
                        cs_param,
                    ],
                    "responses": {"200": _json_resp("Aggregated analytics buckets"), "400": _json_resp("Invalid filter"), "403": _json_resp("Commercial license blocked")},
                }
            },
            "/api/tools": {
                "get": {
                    "summary": "Introspect registered MCP tools, resources, and prompts",
                    "operationId": "listTools",
                    "responses": {"200": _json_resp("MCP tool catalog with JSON schemas")},
                }
            },
            "/api/mcp-preview/call": {
                "post": {
                    "summary": "Direct zero-LLM invocation of any registered MCP tool",
                    "operationId": "callMcpPreviewTool",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "responses": {
                        "200": _json_resp("MCP tool result and JSON-RPC 2.0 envelopes"),
                        "400": _json_resp("Invalid request payload"),
                        "404": _json_resp("Unknown tool"),
                    },
                }
            },
            "/api/audit-brief": {
                "post": {
                    "summary": "Deterministic brief citation and quote auditor (up to 50,000 chars, zero LLM)",
                    "operationId": "auditBrief",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "responses": {
                        "200": _json_resp("CitationAuditResponse JSON"),
                        "400": _json_resp("Invalid filter or brief length"),
                        "403": _json_resp("Commercial license blocked"),
                        "422": _json_resp("Validation error"),
                    },
                }
            },
            "/preview/health": {
                "get": {
                    "summary": "Runtime AI preview readiness probe",
                    "operationId": "getPreviewHealth",
                    "responses": {"200": _json_resp("PreviewHealthResponse")},
                }
            },
            "/preview/turn": {
                "post": {
                    "summary": "Stream an AI-grounded MCP preview turn via SSE v2",
                    "operationId": "postPreviewTurn",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "responses": {
                        "200": {"description": "SSE v2 event stream", "content": {"text/event-stream": {"schema": {"type": "string"}}}},
                        "422": _json_resp("Unified validation error"),
                        "503": _json_resp("Preview AI unconfigured"),
                    },
                }
            },
            "/api/health-summary": {
                "get": {
                    "summary": "Non-failing health summary (always HTTP 200)",
                    "operationId": "getHealthSummary",
                    "parameters": [
                        _qparam("court", {"type": "string"}, "Optional court code filter."),
                        cs_param,
                    ],
                    "responses": {"200": _json_resp("Healthy or degraded corpus summary")},
                }
            },
            "/openapi.json": {
                "get": {
                    "summary": "OpenAPI 3.1.0 schema document",
                    "operationId": "getOpenApiSpec",
                    "responses": {"200": _json_resp("OpenAPI 3.1.0 JSON")},
                }
            },
            "/docs": {
                "get": {
                    "summary": "Self-contained interactive API documentation",
                    "operationId": "getDocs",
                    "responses": {"200": {"description": "HTML documentation page", "content": {"text/html": {"schema": {"type": "string"}}}}},
                }
            },
        },
    }


_DOCS_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Nyaya API Documentation</title>
<style>
  :root { color-scheme: light dark; font-family: system-ui, -apple-system, sans-serif; }
  body { max-width: 960px; margin: 2rem auto; padding: 0 1rem; line-height: 1.5; }
  header { border-bottom: 1px solid #8884; padding-bottom: 1rem; margin-bottom: 1.5rem; }
  .badge { display: inline-block; padding: 0.15rem 0.5rem; border-radius: 4px; font-size: 0.85rem; background: #0b5fff22; color: #0b5fff; font-weight: 600; }
  .ep { border: 1px solid #8884; border-radius: 6px; padding: 0.9rem 1rem; margin-bottom: 0.9rem; }
  .method { font-family: ui-monospace, monospace; font-weight: 700; margin-right: 0.5rem; }
  .path { font-family: ui-monospace, monospace; font-weight: 600; }
  .params { margin: 0.5rem 0 0; padding-left: 1.25rem; font-size: 0.92rem; }
  code { font-family: ui-monospace, monospace; }
</style>
</head>
<body>
<header>
  <h1>Nyaya API Documentation <span class="badge" id="ver">v__VERSION__</span></h1>
  <p>OpenAPI 3.1.0 schema: <a href="/openapi.json">/openapi.json</a></p>
</header>
<main id="endpoints"><p>Loading endpoints from <code>/openapi.json</code>...</p></main>
<script>
(async function () {
  var root = document.getElementById("endpoints");
  try {
    var res = await fetch("/openapi.json");
    var spec = await res.json();
    if (spec.info && spec.info.version) {
      document.getElementById("ver").textContent = "v" + spec.info.version;
    }
    var frag = document.createDocumentFragment();
    Object.keys(spec.paths || {}).forEach(function (path) {
      var ops = spec.paths[path];
      Object.keys(ops).forEach(function (method) {
        var op = ops[method];
        var card = document.createElement("section");
        card.className = "ep";
        var h = document.createElement("div");
        var m = document.createElement("span");
        m.className = "method";
        m.textContent = method.toUpperCase();
        var p = document.createElement("span");
        p.className = "path";
        p.textContent = path;
        h.appendChild(m);
        h.appendChild(p);
        card.appendChild(h);
        if (op.summary) {
          var s = document.createElement("p");
          s.textContent = op.summary;
          card.appendChild(s);
        }
        if (Array.isArray(op.parameters) && op.parameters.length) {
          var ul = document.createElement("ul");
          ul.className = "params";
          op.parameters.forEach(function (param) {
            var li = document.createElement("li");
            var c = document.createElement("code");
            c.textContent = param.name;
            li.appendChild(c);
            li.appendChild(document.createTextNode(" (" + ((param.schema && param.schema.type) || "string") + ") - " + (param.description || "")));
            ul.appendChild(li);
          });
          card.appendChild(ul);
        }
        frag.appendChild(card);
      });
    });
    root.textContent = "";
    root.appendChild(frag);
  } catch (err) {
    root.textContent = "Failed to load /openapi.json: " + err;
  }
})();
</script>
</body>
</html>
"""


async def openapi_endpoint(_request: Request) -> JSONResponse:
    """GET /openapi.json -> OpenAPI 3.1.0 specification JSON."""
    return JSONResponse(_build_openapi_spec())


async def docs_endpoint(_request: Request) -> HTMLResponse:
    """GET /docs -> self-contained HTML API documentation referencing /openapi.json."""
    return HTMLResponse(_DOCS_HTML.replace("__VERSION__", __version__))


def register(app: Any, mcp_instance: Any) -> None:
    """Mount the v2 REST endpoints on the Starlette app."""
    app.state.mcp = mcp_instance
    get_cached_bridge(app, mcp_instance)

    routes = [
        ("api/corpus-status", "GET", corpus_status_endpoint),
        ("api/corpus-stats", "GET", corpus_status_endpoint),
        ("api/acts", "GET", acts_endpoint),
        ("api/judgments", "GET", judgments_endpoint),
        ("api/analytics", "GET", analytics_endpoint),
        ("api/tools", "GET", tools_endpoint),
        ("api/mcp-preview/call", "POST", mcp_preview_call_endpoint),
        ("api/audit-brief", "POST", audit_brief_endpoint),
        ("api/health-summary", "GET", health_summary_endpoint),
        ("openapi.json", "GET", openapi_endpoint),
        ("docs", "GET", docs_endpoint),
    ]
    for path, method, handler in routes:
        app.router.add_route(f"/{path}", handler, methods=[method])
