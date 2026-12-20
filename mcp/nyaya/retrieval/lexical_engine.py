"""Pure lexical, metadata, and citation-graph RetrievalEngine."""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date as Date
from typing import Any

from ..citations import court_code_variants, court_display_name, normalize_jurisdiction
from ..config import Settings
from ..exceptions import CommercialLicenseBlocked, QueryTooBroad, StorageUnavailable
from ..ingest.fetchers.cad_official import expand_cad_article_query
from ..limits import MAX_CURSOR_CHARS, MAX_LIMIT, MAX_OFFSET, MAX_SCORING_TOKENS
from ..models import (
    CourtTier,
    JudgmentCard,
    JudgmentSearchQuery,
    JudgmentSearchResponse,
    SourceProvenance,
    StatuteHit,
    StatuteSearchQuery,
    StatuteSearchResponse,
    TextAvailability,
)
from ..storage.duckdb_store import DuckDBStore
from ..storage.lance_store import (
    CAD_DEBATES_TABLE,
    CORE_PROVISIONS_TABLE,
    HC_HOT_CHUNKS_TABLE,
    SC_CHUNKS_TABLE,
    STATE_ACTS_REGULATORS_TABLE,
    TRIBUNAL_CHUNKS_TABLE,
    LanceStore,
    _sql_str,
)
from ..storage.memory_backend import InMemoryCorpusBackend
from ..storage.protocols import CorpusBackend
from ..storage.sqlite_store import (
    SqliteStore,
    _distinct_lower,
    _extract_fts_tokens,
    _multitoken_min_required,
    _token_matches_boundary,
)
from .hybrid import get_default_embedding_provider
from .query_analyzer import analyze_query
from .ranking import (
    apply_definition_promotion,
    apply_exact_citation_floor,
    rank_judgment_cards,
    reciprocal_rank_fusion,
)

_STATUTE_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+")
# Fixed upper bounds on the number of candidates pulled from SQLite/LanceDB for
# a single page. Fetch sizes are deliberately independent of the client offset
# so a deep-pagination request cannot force whole-table materialization.
_CANDIDATE_WINDOW = MAX_LIMIT * 5
_LANCE_CANDIDATE_WINDOW = MAX_LIMIT * 2


def _bounded_fetch_window(page_size: int) -> int:
    return max(50, min(_CANDIDATE_WINDOW, max(int(page_size) * 4, 100)))


def _cap_query_tokens(query: str | None, max_tokens: int = MAX_SCORING_TOKENS) -> str:
    """Cap token cardinality before a query reaches SQLite/LanceDB scoring."""
    if not query:
        return ""
    tokens = query.split()
    if len(tokens) <= max_tokens:
        return query
    return " ".join(tokens[:max_tokens])
_DIGITS_COURT_CODE_RE = re.compile(r"^\d+[_~]\d+$")
# Python-`re` signal over a JudgmentCard's title/case-type/acts/snippet. The DuckDB title filter
# uses its own RE2 pattern (duckdb_store._ANTICIPATORY_BAIL_REGEX); the dialects differ.
_ANTICIPATORY_BAIL_SIGNAL_RE = re.compile(
    r"(?i)(?:\banticipatory\b|\bpre[- ]?arrest\b|\bapprehending\s+arrest\b|"
    r"\baba\b|\babail\b|\bcrm\s*\(\s*a\s*\)|\ba\.?\s*b\.?\s*a\.?(?:\s*[/.-]\s*\d|\s+no\.?\s*\d|\s+\d)|"
    r"\bcr\.?\s*p\.?\s*c\.?\s*(?:s\.?\s*)?438\b|"
    r"\bbnss\s*(?:s\.?\s*)?482\b|\bs(?:ec(?:tion)?)?\.?\s*(?:438|482)\b|"
    r"(?:^|[^a-z0-9])ab(?:\s*[/.-]\s*\d|\s+no\.?\s*\d|\s+\d))"
)
logger = logging.getLogger(__name__)


def _resolve_court_display_name(
    raw_court_name: Any,
    court_code: str | None,
    *,
    fallback: str,
) -> str:
    name = str(raw_court_name or "").strip()
    code = str(court_code or "").strip()
    if not name or (code and name.lower() == code.lower()) or _DIGITS_COURT_CODE_RE.match(name):
        resolved = court_display_name(code or name)
        if resolved:
            return resolved
    return name or code or fallback


def _card_search_haystack(card: JudgmentCard) -> str:
    return (
        f"{card.title} {card.court} {card.court_code or ''} "
        f"{card.bench or ''} {card.author_judge or ''} "
        f"{card.neutral_citation or ''} {' '.join(card.reporter_citations)} "
        f"{card.case_type or ''} {' '.join(card.acts_cited)} {card.decision_date or ''} "
        f"{card.disposal_nature or ''} {card.snippet or ''}"
    ).lower()


def _has_anticipatory_bail_signal(card: JudgmentCard) -> bool:
    haystack = f"{card.title} {card.case_type or ''} {' '.join(card.acts_cited)} {card.snippet or ''}"
    return bool(_ANTICIPATORY_BAIL_SIGNAL_RE.search(haystack))


def _interleave_by_court(cards: list[JudgmentCard]) -> list[JudgmentCard]:
    """Round-robin interleave cards across distinct courts, preserving within-court rank."""
    if len(cards) <= 1:
        return list(cards)
    buckets: dict[str, list[JudgmentCard]] = {}
    for card in cards:
        key = (card.court_code or card.court or "").strip().lower()
        buckets.setdefault(key, []).append(card)
    if len(buckets) <= 1:
        return list(cards)
    queues = list(buckets.values())
    out: list[JudgmentCard] = []
    idx = 0
    while len(out) < len(cards):
        progressed = False
        for q in queues:
            if idx < len(q):
                out.append(q[idx])
                progressed = True
        if not progressed:
            break
        idx += 1
    return out


def encode_cursor(offset: int) -> str:
    raw = json.dumps({"offset": int(offset)}).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str | None, default_offset: int = 0) -> int:
    fallback = max(0, min(int(default_offset), MAX_OFFSET))
    if not cursor:
        return fallback
    if len(cursor) > MAX_CURSOR_CHARS:
        return fallback
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        offset = int(data.get("offset", 0))
    except Exception:
        return fallback
    return max(0, min(offset, MAX_OFFSET))


def _lance_row_to_statute_hit(row: dict[str, Any]) -> StatuteHit:
    score = float(row.get("_score") or row.get("_rrf_score") or 1.0)
    eff_date = str(row.get("effective_date") or "2026-11-22")[:10]
    try:
        as_of = Date.fromisoformat(eff_date)
    except ValueError:
        as_of = Date(2026, 11, 22)
    return StatuteHit(
        doc_id=str(row["doc_id"]),
        act=str(row["short_name"]),
        jurisdiction=str(row.get("jurisdiction") or "Central"),
        kind=row.get("kind") or "section",
        ref=str(row["ref"]),
        title=row.get("title"),
        status=row.get("status") or "in_force",
        replaced_by=[],
        snippet=str(row.get("text") or "")[:400],
        bm25_score=round(score, 4),
        provenance=SourceProvenance(
            source_id=str(row.get("source_id") or "vaquill-state-reg"),
            source_name="Open India Law State/Regulator Pack",
            source_url=str(row.get("source_url") or "https://oss-data-in.vaquill.ai"),
            license_spdx=str(row.get("license_spdx") or "CC-BY-4.0"),
            commercial_safe=bool(row.get("commercial_safe", True)),
            terms_status=row.get("terms_status") or "cleared",
            as_of=as_of,
            content_sha256=row.get("text_sha256"),
        ),
    )


_DATTAM_SOURCES = frozenset(
    {"dattam_sc_judgments", "dattam-sc", "dattam_hc_judgments", "dattam-hc"}
)


def _canonical_judgment_key(card: JudgmentCard) -> str:
    if card.cnr and card.cnr.strip():
        return f"cnr:{card.cnr.strip().upper()}"
    if card.neutral_citation and card.neutral_citation.strip():
        return f"nc:{card.neutral_citation.strip().upper()}"
    return f"id:{card.case_id}"


def _dedup_cards(cards: list[JudgmentCard]) -> list[JudgmentCard]:
    seen: set[str] = set()
    out: list[JudgmentCard] = []
    for c in cards:
        key = _canonical_judgment_key(c)
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


def _enrich_cards_from_meta(
    cards: list[JudgmentCard],
    meta_cards: list[JudgmentCard],
) -> list[JudgmentCard]:
    if not cards or not meta_cards:
        return cards
    by_case_id: dict[str, JudgmentCard] = {}
    by_cnr: dict[str, JudgmentCard] = {}
    by_nc: dict[str, JudgmentCard] = {}
    for m in meta_cards:
        if m.case_id and m.case_id not in by_case_id:
            by_case_id[m.case_id] = m
        if m.cnr and m.cnr.strip():
            by_cnr.setdefault(m.cnr.strip().upper(), m)
        if m.neutral_citation and m.neutral_citation.strip():
            by_nc.setdefault(m.neutral_citation.strip().upper(), m)

    enriched: list[JudgmentCard] = []
    for c in cards:
        match = by_case_id.get(c.case_id)
        if match is None and c.cnr and c.cnr.strip():
            match = by_cnr.get(c.cnr.strip().upper())
        if match is None and c.neutral_citation and c.neutral_citation.strip():
            match = by_nc.get(c.neutral_citation.strip().upper())
        if match is None:
            enriched.append(c)
            continue

        updates: dict[str, Any] = {}
        if c.cnr is None and match.cnr:
            updates["cnr"] = match.cnr
        if match.cited_by_count is not None and (
            c.cited_by_count is None or match.cited_by_count > c.cited_by_count
        ):
            updates["cited_by_count"] = match.cited_by_count
        if match.bench_strength is not None and (
            c.bench_strength is None or match.bench_strength > c.bench_strength
        ):
            updates["bench_strength"] = match.bench_strength
        if not c.reporter_citations and match.reporter_citations:
            updates["reporter_citations"] = list(match.reporter_citations)
        if not c.coram and match.coram:
            updates["coram"] = list(match.coram)
        enriched.append(c.model_copy(update=updates) if updates else c)
    return enriched


def _lance_row_to_judgment_card(
    row: dict[str, Any],
    *,
    tier: CourtTier,
    matched_via: str = "direct",
) -> JudgmentCard:
    reps = [str(row.get(k)) for k in ("air_citation", "scc_citation") if row.get(k)]
    d_raw = str(row.get("decision_date") or "")[:10]
    try:
        d_val = Date.fromisoformat(d_raw) if d_raw else None
    except ValueError:
        d_val = None
    court_code = str(row.get("court_code") or ("SCI" if tier == "supreme_court" else ""))
    court_name = (
        "Supreme Court of India"
        if tier == "supreme_court"
        else _resolve_court_display_name(
            row.get("court_name"),
            court_code,
            fallback="Tribunal" if tier == "tribunal" else "High Court",
        )
    )
    title_str = str(row.get("title") or "Untitled")
    text_str = str(row.get("text") or "")
    default_source = (
        "dattam-sc"
        if tier == "supreme_court"
        else ("vaquill_tribunals" if tier == "tribunal" else "dattam-hc")
    )
    source_id = str(row.get("source_id") or default_source)
    text_avail: TextAvailability = (
        "on_demand_s3_pdf"
        if source_id in _DATTAM_SOURCES and len(text_str) <= len(title_str) + 60
        else "indexed_bm25"
    )
    return JudgmentCard(
        case_id=str(row["case_id"]),
        cnr=row.get("cnr") or None,
        neutral_citation=row.get("neutral_citation") or None,
        reporter_citations=reps,
        title=title_str,
        court=court_name,
        court_code=court_code,
        court_tier=tier,
        bench=row.get("bench"),
        decision_date=d_val,
        author_judge=row.get("author_judge"),
        bench_strength=int(row["bench_strength"]) if row.get("bench_strength") is not None else None,
        disposal_nature=row.get("disposal_nature"),
        acts_cited=[str(a) for a in (row.get("acts_cited") or [])],
        matched_via=matched_via,  # type: ignore[arg-type]
        snippet=text_str[:450],
        text_availability=text_avail,
        provenance=SourceProvenance(
            source_id=source_id,
            source_name="Dattam Labs Judgments",
            source_url=str(row.get("source_url") or "https://aws.amazon.com/opendata"),
            license_spdx=str(row.get("license_spdx") or "CC-BY-4.0"),
            commercial_safe=bool(row.get("commercial_safe", True)),
            terms_status=row.get("terms_status") or "cleared",
            as_of=d_val or Date(2026, 11, 22),
            content_sha256=row.get("text_sha256"),
        ),
    )


def _cad_row_to_statute_hit(row: dict[str, Any]) -> StatuteHit:
    sitting_raw = str(row.get("sitting_date") or "").strip()
    d_raw = sitting_raw[:10]
    try:
        d_val = Date.fromisoformat(d_raw) if d_raw else None
    except ValueError:
        d_val = None
    speaker = str(row.get("speaker") or "").strip()
    volume = str(row.get("volume") or "").strip()
    article_ref = str(row.get("article_ref") or volume or row.get("debate_id") or "Debate").strip()
    base_title = str(row.get("title") or "").strip() or "Constituent Assembly Debate"
    vol_label = (
        volume
        if not volume or volume.lower().startswith("vol")
        else f"Vol. {volume}"
    )
    meta_parts = [
        part
        for part in (vol_label, sitting_raw, speaker)
        if part and part.lower() not in base_title.lower()
    ]
    title = f"{base_title} [{', '.join(meta_parts)}]" if meta_parts else base_title
    return StatuteHit(
        doc_id=str(row.get("chunk_id") or row.get("debate_id") or f"cad:{article_ref}"),
        act="CAD",
        jurisdiction="Central",
        kind="cad_debate",
        ref=article_ref,
        title=title,
        status="in_force",
        snippet=str(row.get("text") or "")[:400],
        bm25_score=float(row.get("_score") or 0.0),
        provenance=SourceProvenance(
            source_id=str(row.get("source_id") or "cad_debates"),
            source_name="Constituent Assembly Debates",
            source_url=str(row.get("source_url") or "https://eparlib.nic.in"),
            license_spdx=str(row.get("license_spdx") or "CC0-1.0"),
            commercial_safe=bool(row.get("commercial_safe", True)),
            terms_status=row.get("terms_status") or "cleared",
            as_of=d_val or Date(1950, 1, 26),
            content_sha256=row.get("text_sha256"),
        ),
    )


def _call_hybrid_search(
    lance: Any,
    table_name: str,
    query: str,
    *,
    filters: list[str],
    embedding_provider: Any,
    query_vector: list[float] | None,
    commercial_safe_only: bool,
    limit: int,
) -> list[dict[str, Any]]:
    if query_vector is not None:
        try:
            return lance.hybrid_search(
                table_name,
                query,
                filters=filters,
                embedding_provider=embedding_provider,
                query_vector=query_vector,
                commercial_safe_only=commercial_safe_only,
                limit=limit,
            )
        except TypeError as exc:
            if "query_vector" not in str(exc):
                raise
    return lance.hybrid_search(
        table_name,
        query,
        filters=filters,
        embedding_provider=embedding_provider,
        commercial_safe_only=commercial_safe_only,
        limit=limit,
    )


class LexicalRetrievalEngine:
    """Lexical + Metadata + Citation-Graph RetrievalEngine."""

    def __init__(
        self,
        settings: Settings,
        backend: CorpusBackend,
        *,
        lance: LanceStore | None = None,
        duckdb: DuckDBStore | None = None,
        embedder: Any = None,
        reranker: Any = None,
    ) -> None:
        self.settings = settings
        self.backend = backend
        self.lance = lance
        self.duckdb = duckdb
        self.embedder = embedder
        self.reranker = reranker
        self._executor_lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None

    def _get_executor(self) -> ThreadPoolExecutor:
        with self._executor_lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=6, thread_name_prefix="nyaya-retrieval"
                )
            return self._executor

    def close(self) -> None:
        with self._executor_lock:
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=False)

    def _resolve_embedding_provider(self) -> Any:
        if not self.settings.hybrid_search:
            return None
        if self.embedder is not None:
            return self.embedder
        lance_ep = getattr(self.lance, "embedding_provider", None) if self.lance is not None else None
        if lance_ep is not None:
            self.embedder = lance_ep
            return lance_ep
        self.embedder = get_default_embedding_provider(self.settings)
        return self.embedder

    def _effective_cs(self, commercial_safe_only: bool | None) -> bool:
        return (
            self.settings.commercial_safe_only
            if commercial_safe_only is None
            else bool(commercial_safe_only or self.settings.commercial_safe_only)
        )

    def search_statutes(self, q: StatuteSearchQuery) -> StatuteSearchResponse:
        cs_only = self._effective_cs(q.commercial_safe_only)
        limit = max(1, min(int(q.limit), 25))
        offset = decode_cursor(q.cursor, q.offset)
        degraded: list[str] = []

        alias_map = self.backend.get_alias_map()
        analyzed = analyze_query(
            q.query,
            act=q.act,
            include_equivalent_provisions=True,
            alias_map=alias_map,
            backend=self.backend,
        )
        scoring_query = _cap_query_tokens(q.query)
        fetch_window = _bounded_fetch_window(limit)
        lance_window = min(fetch_window, _LANCE_CANDIDATE_WINDOW)

        cad_only = (q.kind == "cad_debate") or (
            q.act is not None and q.act.strip().upper() == "CAD"
        )
        include_cad = (
            q.kind in (None, "cad_debate")
            and q.category in (None, "cad_debate")
            and (not q.jurisdiction or q.jurisdiction.strip().lower() == "central")
            and (not q.act or q.act.strip().upper() == "CAD")
        )

        # 1. Exact statutory citation matches
        exact_hits: list[StatuteHit] = []
        if not cad_only:
            try:
                for s_act, s_ref in analyzed.exact_statute_refs:
                    if q.act and q.act.strip().lower() not in {s_act.lower(), alias_map.get(s_act.lower(), "").lower()}:
                        continue
                    rec = self.backend.get_provision(
                        s_act,
                        s_ref,
                        jurisdiction=q.jurisdiction,
                        include_links=False,
                        commercial_safe_only=cs_only,
                    )
                    if rec is not None:
                        if q.status != "all" and rec.validity.status != q.status:
                            continue
                        exact_hits.append(
                            StatuteHit(
                                doc_id=rec.doc_id,
                                act=rec.act,
                                jurisdiction=rec.jurisdiction,
                                kind=rec.kind,
                                ref=rec.ref,
                                title=rec.title,
                                status=rec.validity.status,
                                replaced_by=rec.validity.replaced_by,
                                snippet=rec.text[:400],
                                bm25_score=100.0,
                                provenance=rec.provenance,
                            )
                        )
            except StorageUnavailable:
                # Degrade instead of surfacing the backend's internal error text
                # (which can name the absolute core-DB path) to an MCP client.
                if "sqlite_core" not in degraded:
                    degraded.append("sqlite_core")

        # 2-3. Concurrent fan-out: SQLite FTS5 + LanceDB State Acts/Regulators, Core Provisions, CAD Debates
        sqlite_hits: list[StatuteHit] = []
        lance_hits: list[StatuteHit] = []
        core_hybrid_hits: list[StatuteHit] = []
        hybrid_rrf_doc_ids: set[str] = set()
        hybrid_provider = self._resolve_embedding_provider()

        use_lance_hybrid = (
            self.lance is not None
            and hybrid_provider is not None
            and hasattr(self.lance, "hybrid_search")
        )
        q_vec: list[float] | None = None
        if (
            use_lance_hybrid
            and bool(q.query and q.query.strip())
            and (not cad_only or (include_cad and hasattr(self.lance, "search_cad_debates")))
        ):
            try:
                q_vec = hybrid_provider.embed_query(scoring_query.strip())
            except Exception:
                q_vec = None

        def _run_sqlite() -> tuple[list[StatuteHit], bool]:
            try:
                if isinstance(self.backend, SqliteStore):
                    return (
                        self.backend.search_statutes_fts(
                            scoring_query,
                            act=q.act,
                            jurisdiction=q.jurisdiction,
                            kind=q.kind,
                            category=q.category,
                            status=q.status,
                            exact_phrase=(q.query_mode == "exact_phrase"),
                            limit=fetch_window,
                            offset=0,
                            commercial_safe_only=cs_only,
                        ),
                        False,
                    )
                if isinstance(self.backend, InMemoryCorpusBackend):
                    return (
                        self.backend.search_statutes_simple(
                            scoring_query,
                            act=q.act,
                            commercial_safe_only=cs_only,
                            limit=fetch_window,
                        ),
                        False,
                    )
                return [], False
            except StorageUnavailable:
                return [], True

        def _run_state_reg() -> tuple[list[dict[str, Any]], bool]:
            assert self.lance is not None
            try:
                if use_lance_hybrid:
                    sr_clauses: list[str] = []
                    if cs_only:
                        sr_clauses.append("commercial_safe = true")
                    if q.act:
                        sr_clauses.append(f"short_name = {_sql_str(q.act.strip())}")
                    norm_juris = normalize_jurisdiction(q.jurisdiction)
                    if norm_juris:
                        sr_clauses.append(f"jurisdiction = {_sql_str(norm_juris)}")
                    if q.category:
                        sr_clauses.append(f"category = {_sql_str(q.category.strip())}")
                    if q.status and q.status != "all":
                        sr_clauses.append(f"status = {_sql_str(q.status.strip())}")
                    rows = _call_hybrid_search(
                        self.lance,
                        STATE_ACTS_REGULATORS_TABLE,
                        scoring_query,
                        filters=sr_clauses,
                        embedding_provider=hybrid_provider,
                        query_vector=q_vec,
                        commercial_safe_only=cs_only,
                        limit=lance_window,
                    )
                else:
                    rows = self.lance.search_state_regulators(
                        scoring_query,
                        act=q.act,
                        jurisdiction=q.jurisdiction,
                        category=q.category,
                        status=q.status,
                        commercial_safe_only=cs_only,
                        limit=lance_window,
                    )
                return rows, False
            except StorageUnavailable:
                return [], True

        def _run_core_prov() -> tuple[list[dict[str, Any]], bool]:
            assert self.lance is not None
            try:
                core_clauses: list[str] = []
                if cs_only:
                    core_clauses.append("commercial_safe = true")
                if q.act:
                    core_clauses.append(f"short_name = {_sql_str(q.act.strip())}")
                if q.category:
                    core_clauses.append(f"category = {_sql_str(q.category.strip())}")
                if q.status and q.status != "all":
                    core_clauses.append(f"status = {_sql_str(q.status.strip())}")
                rows = _call_hybrid_search(
                    self.lance,
                    CORE_PROVISIONS_TABLE,
                    scoring_query,
                    filters=core_clauses,
                    embedding_provider=hybrid_provider,
                    query_vector=q_vec,
                    commercial_safe_only=cs_only,
                    limit=lance_window,
                )
                return rows, False
            except StorageUnavailable as exc:
                return [], ("could not be opened" not in str(exc))

        def _run_cad() -> tuple[list[dict[str, Any]], bool]:
            assert self.lance is not None
            cad_query = expand_cad_article_query(scoring_query)
            cad_limit = lance_window if cad_only else min(10, max(5, limit))
            cad_q_vec = q_vec if cad_query.strip() == q.query.strip() else None
            try:
                if use_lance_hybrid:
                    cad_clauses = ["commercial_safe = true"] if cs_only else []
                    rows = _call_hybrid_search(
                        self.lance,
                        CAD_DEBATES_TABLE,
                        cad_query,
                        filters=cad_clauses,
                        embedding_provider=hybrid_provider,
                        query_vector=cad_q_vec,
                        commercial_safe_only=cs_only,
                        limit=cad_limit,
                    )
                else:
                    rows = self.lance.search_cad_debates(
                        cad_query,
                        commercial_safe_only=cs_only,
                        limit=cad_limit,
                    )
                return rows, False
            except StorageUnavailable as exc:
                return [], ("could not be opened" not in str(exc))

        include_sqlite = not cad_only and isinstance(
            self.backend, (SqliteStore, InMemoryCorpusBackend)
        )
        include_state_reg = self.lance is not None and not cad_only
        include_core_provisions = (
            self.lance is not None
            and not cad_only
            and use_lance_hybrid
            and (not q.category or q.category in ("central_act", "constitution"))
            and (not q.jurisdiction or q.jurisdiction.strip().lower() == "central")
        )
        include_cad_task = (
            self.lance is not None
            and include_cad
            and hasattr(self.lance, "search_cad_debates")
        )

        active_tasks: dict[str, Callable[[], Any]] = {}
        if include_sqlite:
            active_tasks["sqlite"] = _run_sqlite
        if include_state_reg:
            active_tasks["state_reg"] = _run_state_reg
        if include_core_provisions:
            active_tasks["core_prov"] = _run_core_prov
        if include_cad_task:
            active_tasks["cad"] = _run_cad

        statute_results: dict[str, Any] = {}
        if len(active_tasks) > 1:
            executor = self._get_executor()
            futures: dict[str, Future[Any]] = {
                name: executor.submit(fn) for name, fn in active_tasks.items()
            }
            for name, fut in futures.items():
                statute_results[name] = fut.result()
        elif len(active_tasks) == 1:
            only_name, only_fn = next(iter(active_tasks.items()))
            statute_results[only_name] = only_fn()

        if "sqlite" in statute_results:
            sqlite_hits, deg_sqlite = statute_results["sqlite"]
            if deg_sqlite and "sqlite_core" not in degraded:
                degraded.append("sqlite_core")

        if "state_reg" in statute_results:
            l_rows, deg_sr = statute_results["state_reg"]
            if deg_sr:
                degraded.append("lance_fts")
            else:
                for r in l_rows:
                    hit = _lance_row_to_statute_hit(r)
                    if r.get("_rrf_score") is not None:
                        hybrid_rrf_doc_ids.add(hit.doc_id)
                    lance_hits.append(hit)

        if "core_prov" in statute_results:
            core_rows, deg_core = statute_results["core_prov"]
            if deg_core:
                degraded.append("lance_fts")
            else:
                for r in core_rows:
                    hit = _lance_row_to_statute_hit(r)
                    if r.get("_rrf_score") is not None:
                        hybrid_rrf_doc_ids.add(hit.doc_id)
                    core_hybrid_hits.append(hit)

        if "cad" in statute_results:
            cad_rows, deg_cad = statute_results["cad"]
            if deg_cad:
                degraded.append("lance_fts")
            else:
                for r in cad_rows:
                    hit = _cad_row_to_statute_hit(r)
                    if r.get("_rrf_score") is not None:
                        hybrid_rrf_doc_ids.add(hit.doc_id)
                    lance_hits.append(hit)

        # Stopword-aware multi-token word-boundary overlap guard to suppress LanceDB OR-noise
        # (preserve dense-vector RRF semantic matches so concept-only queries survive)
        if lance_hits and q.query_mode != "exact_phrase" and not exact_hits and not q.act and not cad_only:
            _, raw_content_tokens = _extract_fts_tokens(q.query)
            # Bound the per-candidate token loop and build each hit's haystack
            # once instead of once per token.
            content_tokens = _distinct_lower(raw_content_tokens)[:MAX_SCORING_TOKENS]
            if len(content_tokens) >= 2:
                min_matches = _multitoken_min_required(len(content_tokens))
                filtered_hits: list[StatuteHit] = []
                for lh in lance_hits:
                    if lh.doc_id in hybrid_rrf_doc_ids:
                        filtered_hits.append(lh)
                        continue
                    hay = f"{lh.act} {lh.ref} {lh.title or ''} {lh.snippet}".lower()
                    if sum(
                        1 for tok in content_tokens if _token_matches_boundary(tok, hay)
                    ) >= min_matches:
                        filtered_hits.append(lh)
                lance_hits = filtered_hits

        # Promote LanceDB state/regulator hits whose act/alias + ref match the query or parsed citations
        exact_doc_ids = {h.doc_id for h in exact_hits}
        q_lower = q.query.lower()
        q_tokens = {t.lower() for t in _STATUTE_TOKEN_RE.findall(q.query)}
        act_aliases: dict[str, set[str]] = {}
        for alias_k, target_short in alias_map.items():
            act_aliases.setdefault(target_short.lower(), set()).add(alias_k.lower())
        exact_ref_pairs = {(a.lower(), r.lower()) for a, r in analyzed.exact_statute_refs}

        lance_promoted: list[StatuteHit] = []
        for lh in lance_hits:
            act_l = lh.act.lower()
            ref_l = lh.ref.lower()
            aliases_for_act = act_aliases.get(act_l, set()) | {act_l}
            act_matched = (
                (q.act is not None and q.act.strip().lower() in aliases_for_act)
                or any(
                    al in q_tokens
                    or (len(al) >= 4 and re.search(rf"(?<![A-Za-z0-9]){re.escape(al)}(?![A-Za-z0-9])", q_lower))
                    for al in aliases_for_act
                )
            )
            ref_matched = (
                (act_l, ref_l) in exact_ref_pairs
                or bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(ref_l)}(?![A-Za-z0-9])", q_lower))
            )
            if (act_l, ref_l) in exact_ref_pairs or (act_matched and ref_matched):
                if lh.doc_id not in exact_doc_ids:
                    exact_hits.append(lh.model_copy(update={"bm25_score": max(lh.bm25_score, 100.0)}))
                    exact_doc_ids.add(lh.doc_id)
            elif act_matched:
                lance_promoted.append(lh)

        # Lookup practitioner-shorthand / pari-materia equivalent statutory provisions
        equiv_hits: list[StatuteHit] = []
        if not cad_only and (not q.category or q.category == "central_act"):
            canon_q_act = alias_map.get(q.act.strip().lower(), q.act.strip()) if q.act else None
            try:
                for s_act, s_ref in analyzed.equivalent_statute_refs:
                    if canon_q_act and canon_q_act.lower() not in {
                        s_act.lower(),
                        alias_map.get(s_act.lower(), "").lower(),
                    }:
                        continue
                    rec = self.backend.get_provision(
                        s_act,
                        s_ref,
                        jurisdiction=q.jurisdiction,
                        include_links=False,
                        commercial_safe_only=cs_only,
                    )
                    if rec is not None and rec.doc_id not in exact_doc_ids:
                        if q.status != "all" and rec.validity.status != q.status:
                            continue
                        equiv_hits.append(
                            StatuteHit(
                                doc_id=rec.doc_id,
                                act=rec.act,
                                jurisdiction=rec.jurisdiction,
                                kind=rec.kind,
                                ref=rec.ref,
                                title=rec.title,
                                status=rec.validity.status,
                                replaced_by=rec.validity.replaced_by,
                                snippet=rec.text[:400],
                                bm25_score=50.0,
                                provenance=rec.provenance,
                            )
                        )
            except StorageUnavailable:
                if "sqlite_core" not in degraded:
                    degraded.append("sqlite_core")

        # 4. Weighted RRF (k=60) + definition promotion + exact-citation top-3 floor
        sql_w = 1.2 if (q.category is None and q.jurisdiction is None) else 1.0
        lance_w = 0.75 if (q.category is None and q.jurisdiction is None) else 0.95
        core_w = 1.1 if (q.category is None and q.jurisdiction is None) else 1.0
        fused_pairs = reciprocal_rank_fusion(
            [
                (1.5, exact_hits),
                (1.15, lance_promoted),
                (1.1, equiv_hits),
                (sql_w, sqlite_hits),
                (core_w, core_hybrid_hits),
                (lance_w, lance_hits),
            ],
            key_fn=lambda h: h.doc_id,
            k=60,
        )
        fused = [
            item.model_copy(
                update={"bm25_score": round(max(item.bm25_score, rrf_score * 100.0), 4)}
            )
            for item, rrf_score in fused_pairs
        ]
        if q.promote_definitions:
            fused = apply_definition_promotion(fused)
        ordered = apply_exact_citation_floor(fused, exact_hits, key_fn=lambda h: h.doc_id, floor=3)

        total = len(ordered)
        page = ordered[offset : offset + limit]
        has_more = (offset + len(page)) < total
        next_cursor = encode_cursor(offset + len(page)) if has_more else None

        return StatuteSearchResponse(
            query=q.query,
            query_mode=q.query_mode,
            total=total,
            returned=len(page),
            next_cursor=next_cursor,
            has_more=has_more,
            results=page,
            degraded_sources=list(dict.fromkeys(degraded)),
        )

    def search_judgments(self, q: JudgmentSearchQuery) -> JudgmentSearchResponse:
        cs_only = self._effective_cs(q.commercial_safe_only)
        limit = max(1, min(int(q.limit), 25))
        offset = decode_cursor(q.cursor, q.offset)
        degraded: list[str] = []

        year_from = q.year_from or (q.date_from.year if q.date_from else None)
        year_to = q.year_to or (q.date_to.year if q.date_to else None)
        tier = q.court_tier or "all"

        if cs_only and tier == "district_court":
            raise CommercialLicenseBlocked(
                "District Court dataset (DDL ~80.9M, CC-BY-NC-SA-4.0) is blocked when commercial_safe_only=True.",
                license_spdx="CC-BY-NC-SA-4.0",
            )

        # Breadth guard for unfiltered HC/District scans
        narrow_year = year_from is not None and year_to is not None and (year_to - year_from) <= 5
        has_narrow_filter = any(
            [
                q.query and q.query.strip(),
                q.court,
                q.act,
                q.section,
                q.judge,
                q.author_judge,
                q.party,
                narrow_year,
                tier == "supreme_court",
            ]
        )
        if not has_narrow_filter:
            raise QueryTooBroad(
                "Judgment search over High Court / District tiers requires a query or at least one narrowing filter "
                "(court, act, judge, party, or date range <= 5 years).",
                hint="Provide query='...' or court='DHC' or date_from/date_to within 5 years.",
            )

        alias_map = self.backend.get_alias_map()
        analyzed = analyze_query(
            q.query,
            act=q.act,
            section=q.section,
            include_equivalent_provisions=q.include_equivalent_provisions,
            alias_map=alias_map,
            backend=self.backend,
        )
        scoring_query = _cap_query_tokens(q.query)
        fetch_window = _bounded_fetch_window(limit)
        expanded_strs = [f"{a} s.{r}" for a, r in analyzed.equivalent_statute_refs]

        # 1. Exact judgment citation hits
        exact_cards: list[JudgmentCard] = []
        try:
            for j_ref in analyzed.exact_judgment_refs:
                metas = self.backend.resolve_judgment_id(j_ref, commercial_safe_only=cs_only)
                for m in metas:
                    exact_cards.append(SqliteStore._meta_to_card(m, matched_via="direct"))
        except StorageUnavailable:
            degraded.append("sqlite_core")

        # 2-4. Concurrent fan-out: SQLite FTS5, LanceDB (SC, HC, Tribunal, SC equiv, HC equiv), DuckDB
        sqlite_cards: list[JudgmentCard] = []
        lance_direct: list[JudgmentCard] = []
        lance_equiv: list[JudgmentCard] = []
        hybrid_rrf_case_ids: set[str] = set()
        hybrid_provider = self._resolve_embedding_provider()

        has_lance_query = self.lance is not None and bool(
            q.query or analyzed.exact_statute_refs or analyzed.equivalent_statute_refs
        )
        base_q = (q.query or "").strip() if has_lance_query else ""
        if has_lance_query and not base_q and analyzed.exact_statute_refs:
            base_q = " ".join(f"{a} {r}" for a, r in analyzed.exact_statute_refs)
        base_q = _cap_query_tokens(base_q)

        c_code: str | None = None
        if isinstance(q.court, str):
            variants = court_code_variants(q.court)
            c_code = next((v for v in variants if "_" in v), None)

        use_hybrid = bool(
            self.lance is not None
            and hybrid_provider is not None
            and hasattr(self.lance, "hybrid_search")
        )
        q_vec: list[float] | None = None
        if (
            has_lance_query
            and use_hybrid
            and base_q
            and tier in ("all", "supreme_court", "high_court", "tribunal")
        ):
            try:
                q_vec = hybrid_provider.embed_query(base_q)
            except Exception:
                q_vec = None

        def _run_sqlite_j() -> tuple[list[JudgmentCard], bool]:
            assert isinstance(self.backend, SqliteStore)
            try:
                return (
                    self.backend.search_judgments_fts(
                        scoring_query,
                        court=q.court if isinstance(q.court, (str, list)) else None,
                        tier=tier,
                        judge=q.judge,
                        author_judge=q.author_judge,
                        party=q.party,
                        min_bench_strength=q.min_bench_strength,
                        year_from=year_from,
                        year_to=year_to,
                        disposal_nature=q.disposal_nature,
                        case_type=q.case_type,
                        limit=fetch_window,
                        commercial_safe_only=cs_only,
                    ),
                    False,
                )
            except StorageUnavailable:
                return [], True

        def _run_sc() -> tuple[list[dict[str, Any]], bool]:
            assert self.lance is not None
            try:
                if use_hybrid:
                    sc_clauses: list[str] = []
                    if cs_only:
                        sc_clauses.append("commercial_safe = true")
                    if year_from is not None:
                        sc_clauses.append(f"year >= {int(year_from)}")
                    if year_to is not None:
                        sc_clauses.append(f"year <= {int(year_to)}")
                    if q.author_judge:
                        sc_clauses.append(f"author_judge = {_sql_str(q.author_judge.strip())}")
                    if q.min_bench_strength is not None:
                        sc_clauses.append(f"bench_strength >= {int(q.min_bench_strength)}")
                    rows = _call_hybrid_search(
                        self.lance,
                        SC_CHUNKS_TABLE,
                        base_q,
                        filters=sc_clauses,
                        embedding_provider=hybrid_provider,
                        query_vector=q_vec,
                        commercial_safe_only=cs_only,
                        limit=30,
                    )
                else:
                    rows = self.lance.search_sc(
                        base_q,
                        year_from=year_from,
                        year_to=year_to,
                        author_judge=q.author_judge,
                        min_bench_strength=q.min_bench_strength,
                        commercial_safe_only=cs_only,
                        limit=30,
                    )
                return rows, False
            except StorageUnavailable:
                return [], True

        def _run_hc() -> tuple[list[dict[str, Any]], bool]:
            assert self.lance is not None
            hc_limit = 150 if (tier == "high_court" and q.court is None) else 30
            try:
                if use_hybrid:
                    hc_clauses: list[str] = []
                    if cs_only:
                        hc_clauses.append("commercial_safe = true")
                    if c_code:
                        hc_clauses.append(f"court_code = {_sql_str(c_code.strip())}")
                    if q.bench:
                        hc_clauses.append(f"bench = {_sql_str(q.bench.strip())}")
                    if year_from is not None:
                        hc_clauses.append(f"year >= {int(year_from)}")
                    if year_to is not None:
                        hc_clauses.append(f"year <= {int(year_to)}")
                    if q.min_bench_strength is not None:
                        hc_clauses.append(f"bench_strength >= {int(q.min_bench_strength)}")
                    if q.disposal_nature:
                        hc_clauses.append(f"disposal_nature = {_sql_str(q.disposal_nature.strip())}")
                    rows = _call_hybrid_search(
                        self.lance,
                        HC_HOT_CHUNKS_TABLE,
                        base_q,
                        filters=hc_clauses,
                        embedding_provider=hybrid_provider,
                        query_vector=q_vec,
                        commercial_safe_only=cs_only,
                        limit=hc_limit,
                    )
                else:
                    rows = self.lance.search_hc(
                        base_q,
                        court_code=c_code,
                        bench=q.bench,
                        year_from=year_from,
                        year_to=year_to,
                        min_bench_strength=q.min_bench_strength,
                        disposal_nature=q.disposal_nature,
                        commercial_safe_only=cs_only,
                        limit=hc_limit,
                    )
                return rows, False
            except StorageUnavailable:
                return [], True

        trib_court = str(q.court).strip() if isinstance(q.court, str) and q.court.strip() else None

        def _run_tribunal() -> tuple[list[dict[str, Any]], bool]:
            assert self.lance is not None
            try:
                if use_hybrid:
                    trib_clauses: list[str] = []
                    if cs_only:
                        trib_clauses.append("commercial_safe = true")
                    if trib_court:
                        trib_clauses.append(f"court_code = {_sql_str(trib_court)}")
                    if year_from is not None:
                        trib_clauses.append(f"year >= {int(year_from)}")
                    if year_to is not None:
                        trib_clauses.append(f"year <= {int(year_to)}")
                    if q.disposal_nature:
                        trib_clauses.append(f"disposal_nature = {_sql_str(q.disposal_nature.strip())}")
                    rows = _call_hybrid_search(
                        self.lance,
                        TRIBUNAL_CHUNKS_TABLE,
                        base_q,
                        filters=trib_clauses,
                        embedding_provider=hybrid_provider,
                        query_vector=q_vec,
                        commercial_safe_only=cs_only,
                        limit=25,
                    )
                else:
                    rows = self.lance.search_tribunals(
                        base_q,
                        court_code=trib_court,
                        year_from=year_from,
                        year_to=year_to,
                        disposal_nature=q.disposal_nature,
                        commercial_safe_only=cs_only,
                        limit=25,
                    )
                return rows, False
            except StorageUnavailable as exc:
                return [], ("could not be opened" not in str(exc))

        eq_q = (
            " ".join(f"{base_q} {a} {r}".strip() for a, r in analyzed.equivalent_statute_refs)
            if analyzed.equivalent_statute_refs
            else ""
        )

        def _run_sc_equiv() -> tuple[list[dict[str, Any]], bool]:
            assert self.lance is not None
            try:
                rows = self.lance.search_sc(
                    eq_q,
                    year_from=year_from,
                    year_to=year_to,
                    commercial_safe_only=cs_only,
                    limit=10,
                )
                return rows, False
            except StorageUnavailable:
                return [], True

        def _run_hc_equiv() -> tuple[list[dict[str, Any]], bool]:
            assert self.lance is not None
            eq_hc_limit = 30 if (tier == "high_court" and q.court is None) else 10
            try:
                rows = self.lance.search_hc(
                    eq_q,
                    court_code=c_code,
                    year_from=year_from,
                    year_to=year_to,
                    commercial_safe_only=cs_only,
                    limit=eq_hc_limit,
                )
                return rows, False
            except StorageUnavailable:
                return [], True

        def _run_duckdb() -> tuple[list[dict[str, Any]], tuple[int, int, int] | None, Exception | None]:
            assert self.duckdb is not None
            try:
                d_rows, _ = self.duckdb.search_judgments(
                    tier=tier,
                    query=_cap_query_tokens(q.query),
                    court=q.court,
                    state=q.court if (tier == "district_court" and isinstance(q.court, str)) else None,
                    bench=q.bench,
                    judge=q.judge or q.author_judge,
                    party=q.party,
                    act=q.act,
                    disposal_nature=q.disposal_nature,
                    case_type=q.case_type,
                    year_from=year_from,
                    year_to=year_to,
                    limit=25,
                    commercial_safe_only=cs_only,
                )
                local_state = getattr(self.duckdb, "_local", None)
                part_info = getattr(local_state, "last_search_partition_info", None) if local_state else None
                return d_rows, part_info, None
            except (QueryTooBroad, StorageUnavailable) as exc:
                return [], None, exc

        j_tasks: dict[str, Callable[[], Any]] = {}
        if isinstance(self.backend, SqliteStore) and tier in (
            "all",
            "supreme_court",
            "high_court",
            "tribunal",
        ):
            j_tasks["sqlite"] = _run_sqlite_j
        if has_lance_query and base_q and tier in ("all", "supreme_court"):
            j_tasks["sc"] = _run_sc
        if has_lance_query and base_q and tier in ("all", "high_court"):
            j_tasks["hc"] = _run_hc
        if (
            has_lance_query
            and base_q
            and tier in ("all", "tribunal")
            and hasattr(self.lance, "search_tribunals")
        ):
            j_tasks["tribunal"] = _run_tribunal
        if has_lance_query and analyzed.equivalent_statute_refs and tier in ("all", "supreme_court"):
            j_tasks["sc_equiv"] = _run_sc_equiv
        if has_lance_query and analyzed.equivalent_statute_refs and tier in ("all", "high_court"):
            j_tasks["hc_equiv"] = _run_hc_equiv
        if self.duckdb is not None and tier in ("high_court", "district_court", "tribunal"):
            j_tasks["duckdb"] = _run_duckdb

        j_results: dict[str, Any] = {}
        if len(j_tasks) > 1:
            executor = self._get_executor()
            j_futures: dict[str, Future[Any]] = {
                name: executor.submit(fn) for name, fn in j_tasks.items()
            }
            for name, fut in j_futures.items():
                j_results[name] = fut.result()
        elif len(j_tasks) == 1:
            only_name, only_fn = next(iter(j_tasks.items()))
            j_results[only_name] = only_fn()

        if "sqlite" in j_results:
            sqlite_cards, deg_sqlite_j = j_results["sqlite"]
            if deg_sqlite_j and "sqlite_core" not in degraded:
                degraded.append("sqlite_core")

        lance_degraded = False
        for key, card_tier in (
            ("sc", "supreme_court"),
            ("hc", "high_court"),
            ("tribunal", "tribunal"),
        ):
            if key not in j_results:
                continue
            rows, deg = j_results[key]
            if deg:
                lance_degraded = True
            else:
                for r in rows:
                    if r.get("_rrf_score") is not None:
                        hybrid_rrf_case_ids.add(str(r["case_id"]))
                    lance_direct.append(
                        _lance_row_to_judgment_card(r, tier=card_tier, matched_via="direct")  # type: ignore[arg-type]
                    )

        for key, card_tier in (("sc_equiv", "supreme_court"), ("hc_equiv", "high_court")):
            if key not in j_results:
                continue
            rows, deg = j_results[key]
            if deg:
                lance_degraded = True
            else:
                for r in rows:
                    lance_equiv.append(
                        _lance_row_to_judgment_card(
                            r,
                            tier=card_tier,  # type: ignore[arg-type]
                            matched_via="pari_materia_equivalent",
                        )
                    )

        if lance_degraded:
            degraded.append("lance_fts")

        # Multi-token word-boundary precision guard for LanceDB direct judgment hits
        # (preserve dense-vector RRF semantic matches so concept-only queries survive)
        if lance_direct and q.query and not exact_cards:
            _, raw_j_tokens = _extract_fts_tokens(q.query)
            # Cap the token list and build each candidate haystack once. An
            # uncapped 4 KB query otherwise forces one regex match per distinct
            # token per candidate on the shared retrieval workers.
            j_tokens = _distinct_lower(raw_j_tokens)[:MAX_SCORING_TOKENS]
            if len(j_tokens) >= 4:
                min_j_matches = _multitoken_min_required(len(j_tokens))
                filtered_direct: list[JudgmentCard] = []
                for card in lance_direct:
                    if card.case_id in hybrid_rrf_case_ids:
                        filtered_direct.append(card)
                        continue
                    hay = _card_search_haystack(card)
                    if sum(
                        1 for tok in j_tokens if _token_matches_boundary(tok, hay)
                    ) >= min_j_matches:
                        filtered_direct.append(card)
                lance_direct = filtered_direct

        # Word-boundary precision guard for High Court OR-expanded equivalent hits
        if lance_equiv and tier == "high_court" and not exact_cards:
            _, raw_eq_q_tokens = _extract_fts_tokens(q.query or "")
            q_eq_tokens = _distinct_lower(raw_eq_q_tokens)[:MAX_SCORING_TOKENS]
            min_q_eq = _multitoken_min_required(len(q_eq_tokens)) if q_eq_tokens else 0
            equiv_pairs: list[list[str]] = []
            for eq_act, eq_ref in analyzed.equivalent_statute_refs:
                _, pair_toks = _extract_fts_tokens(f"{eq_act} {eq_ref}")
                if pair_toks:
                    equiv_pairs.append(_distinct_lower(pair_toks))
            filtered_equiv: list[JudgmentCard] = []
            for card in lance_equiv:
                hay = _card_search_haystack(card)
                q_ok = bool(q_eq_tokens) and (
                    sum(1 for tok in q_eq_tokens if _token_matches_boundary(tok, hay))
                    >= min_q_eq
                )
                pair_ok = any(
                    all(_token_matches_boundary(tok, hay) for tok in pair)
                    for pair in equiv_pairs
                )
                if q_ok or pair_ok:
                    filtered_equiv.append(card)
            lance_equiv = filtered_equiv

        # Strict anticipatory bail precision filter so plain BAIL APPLN. never slips through
        if (
            q.query
            and re.search(r"\banticipatory\b", q.query, re.IGNORECASE)
            and re.search(r"\bbail\b", q.query, re.IGNORECASE)
        ):
            lance_direct = [c for c in lance_direct if _has_anticipatory_bail_signal(c)]
            lance_equiv = [c for c in lance_equiv if _has_anticipatory_bail_signal(c)]
            sqlite_cards = [c for c in sqlite_cards if _has_anticipatory_bail_signal(c)]

        # 4. Collect DuckDB Parquet metadata search result (executed concurrently above)
        duck_cards: list[JudgmentCard] = []
        duck_part_info: tuple[int, int, int] | None = None
        if "duckdb" in j_results:
            d_rows, duck_part_info, duck_exc = j_results["duckdb"]
            if duck_exc is not None:
                logger.warning("DuckDB search_judgments fallback triggered: %s", duck_exc)
                if not (sqlite_cards or lance_direct or lance_equiv or exact_cards):
                    raise duck_exc
            else:
                for dr in d_rows:
                    d_raw = str(dr.get("decision_date") or "")[:10]
                    try:
                        d_date = Date.fromisoformat(d_raw) if d_raw else None
                    except ValueError:
                        d_date = None
                    is_nc = tier == "district_court"
                    d_court_code = dr.get("court_code")
                    d_court_name = _resolve_court_display_name(
                        dr.get("court_name"),
                        str(d_court_code) if d_court_code is not None else None,
                        fallback=str(tier),
                    )
                    duck_cards.append(
                        JudgmentCard(
                            case_id=str(dr.get("case_id") or dr.get("cnr") or ""),
                            cnr=dr.get("cnr"),
                            neutral_citation=dr.get("neutral_citation"),
                            title=str(dr.get("title") or "Untitled"),
                            court=d_court_name,
                            court_code=d_court_code,
                            court_tier=tier,
                            bench=dr.get("bench"),
                            decision_date=d_date,
                            author_judge=dr.get("author_judge") or dr.get("judge"),
                            bench_strength=int(dr["bench_strength"]) if dr.get("bench_strength") is not None else None,
                            disposal_nature=dr.get("disposal_nature"),
                            case_type=dr.get("case_type"),
                            acts_cited=[str(dr["act"])] if dr.get("act") else [],
                            matched_via="metadata",
                            text_availability="metadata_only" if is_nc else "on_demand_s3_pdf",
                            provenance=SourceProvenance(
                                source_id="ddl-district" if is_nc else f"parquet-{tier}",
                                source_name="DDL Judicial Dataset" if is_nc else f"Parquet {tier}",
                                source_url="https://www.devdatalab.org/judicial-data" if is_nc else "s3://nyaya-bucket/parquet",
                                license_spdx="CC-BY-NC-SA-4.0" if is_nc else "CC-BY-4.0",
                                commercial_safe=not is_nc,
                                terms_status="non_commercial_only" if is_nc else "cleared",
                                as_of=d_date or Date(2026, 11, 22),
                            ),
                        )
                    )

        # 5. Enrich metadata across sources (batched when supported), deduplicate by canonical judgment identity,
        # weighted RRF (k=60), authority ranking, and exact-citation top-3 floor
        meta_sources = exact_cards + sqlite_cards
        known_meta_ids = {c.case_id for c in meta_sources}
        missing_meta_ids: list[str] = []
        for c in (*lance_direct, *lance_equiv, *duck_cards):
            if c.case_id and c.case_id not in known_meta_ids and c.cited_by_count is None:
                known_meta_ids.add(c.case_id)
                missing_meta_ids.append(c.case_id)

        if missing_meta_ids:
            batch_fn = getattr(self.backend, "resolve_judgment_ids_batch", None)
            if callable(batch_fn):
                try:
                    resolved_map = batch_fn(missing_meta_ids, commercial_safe_only=cs_only)
                    for cid in missing_meta_ids:
                        m = resolved_map.get(cid)
                        if m is not None:
                            for item in (m if isinstance(m, list) else [m]):
                                meta_sources.append(
                                    SqliteStore._meta_to_card(item, matched_via="metadata")
                                )
                except Exception as exc:
                    logger.debug("resolve_judgment_ids_batch enrichment skipped: %s", exc)
            else:
                for cid in missing_meta_ids:
                    try:
                        resolved = self.backend.resolve_judgment_id(
                            cid, commercial_safe_only=cs_only
                        )
                        for m in resolved:
                            meta_sources.append(
                                SqliteStore._meta_to_card(m, matched_via="metadata")
                            )
                    except Exception as exc:
                        logger.debug(
                            "resolve_judgment_id enrichment skipped for %s: %s", cid, exc
                        )
        exact_cards = _dedup_cards(exact_cards)
        sqlite_cards = _dedup_cards(sqlite_cards)
        lance_direct = _dedup_cards(_enrich_cards_from_meta(lance_direct, meta_sources))
        lance_equiv = _dedup_cards(_enrich_cards_from_meta(lance_equiv, meta_sources))
        duck_cards = _dedup_cards(_enrich_cards_from_meta(duck_cards, meta_sources))

        fused_pairs = reciprocal_rank_fusion(
            [
                (1.5, exact_cards),
                (1.1, lance_direct),
                (1.0, sqlite_cards),
                (0.95, lance_equiv),
                (0.85, duck_cards),
            ],
            key_fn=_canonical_judgment_key,
            k=60,
        )
        rrf_scores = {c.case_id: sc for c, sc in fused_pairs}
        fused_cards = _enrich_cards_from_meta([c for c, _ in fused_pairs], meta_sources)

        ranked = rank_judgment_cards(
            fused_cards,
            rrf_scores,
            binding_for_court=q.binding_for_court,
            sort_by=q.sort_by,
        )
        ordered = apply_exact_citation_floor(
            ranked, exact_cards, key_fn=_canonical_judgment_key, floor=3
        )
        if tier == "high_court" and q.court is None and q.sort_by == "relevance":
            if exact_cards:
                exact_keys = {_canonical_judgment_key(c) for c in exact_cards}
                pinned = [c for c in ordered if _canonical_judgment_key(c) in exact_keys]
                rest = [c for c in ordered if _canonical_judgment_key(c) not in exact_keys]
                ordered = pinned + _interleave_by_court(rest)
            else:
                ordered = _interleave_by_court(ordered)

        total = len(ordered)
        page = ordered[offset : offset + limit]
        has_more = (offset + len(page)) < total
        next_cursor = encode_cursor(offset + len(page)) if has_more else None

        coverage_note = (
            "Indexed BM25 covers Supreme Court and hot/reportable High Court judgments; "
            "broader High Court (~20.9M), Tribunal & Consumer Commission (24 forums), and DDL District (~80.9M, 2010-2018) "
            "records are searched via compacted Parquet metadata."
        )
        if tier == "all":
            coverage_note += (
                " Note: court_tier='all' searches indexed hot tiers (SQLite/LanceDB) and skips "
                "the DuckDB Parquet cold tier; specify court_tier='high_court', 'district_court', "
                "or 'tribunal' to query Parquet metadata."
            )
        if duck_part_info is not None:
            scanned_p, total_p, cap_p = duck_part_info
            if total_p > scanned_p:
                coverage_note += (
                    f" Partition-sampled Parquet scan: searched {scanned_p} of {total_p} "
                    f"matching partitions (cap {cap_p})."
                )

        return JudgmentSearchResponse(
            query=q.query,
            total=total,
            total_is_estimate=False,
            returned=len(page),
            next_cursor=next_cursor,
            has_more=has_more,
            expanded_provisions=expanded_strs,
            results=page,
            coverage_note=coverage_note,
            degraded_sources=list(dict.fromkeys(degraded)),
        )

    def health(self) -> dict[str, Any]:
        return {
            "mode": "hybrid_rrf" if self.settings.hybrid_search else "lexical_bm25",
            "lance": self.lance.health() if self.lance else {"status": "unconfigured"},
            "duckdb": "ok" if self.duckdb else "unconfigured",
        }


def build_retrieval_engine(
    settings: Settings,
    backend: CorpusBackend,
    *,
    lance: LanceStore | None = None,
    duckdb: DuckDBStore | None = None,
    embedder: Any = None,
    reranker: Any = None,
) -> LexicalRetrievalEngine:
    """Factory constructing the pure-lexical RetrievalEngine."""
    return LexicalRetrievalEngine(
        settings=settings,
        backend=backend,
        lance=lance,
        duckdb=duckdb,
        embedder=embedder,
        reranker=reranker,
    )
