"""verify_citations: deterministic citation & verbatim-quote audit against the Nyaya corpus."""

from __future__ import annotations

import asyncio
import re
import unicodedata
from datetime import date as Date
from typing import Any

from ..citations import ParsedCitation, parse_citations, parse_single_citation
from ..config import get_settings
from ..exceptions import CommercialLicenseBlocked, InvalidFilter, PdfFetchError, StorageUnavailable
from ..limits import (
    MAX_CITATION_LENGTH,
    MAX_CITATIONS,
    MAX_VERIFY_QUOTE_LENGTH,
    MAX_VERIFY_QUOTES,
    validate_text_length,
)
from ..models import (
    AuditFinding,
    AuditStatus,
    CitationAuditResponse,
    JudgmentCard,
    JudgmentMeta,
    QuoteCheckInput,
    SourceProvenance,
)
from ..storage import get_backend, get_pdf_fetcher, get_retrieval
from ..storage.sqlite_store import SqliteStore
from ._error import structured_errors
from ._publication_guard import document_ban, excerpt_allowed, record_ban
from ._util import (
    MAX_DRAFT_TEXT_LENGTH,
    effective_commercial_safe,
    ensure_framed,
    parse_optional_date,
    validate_query_length,
)
from .get_judgment import resolve_judgment_across_tiers

_WS_RE = re.compile(r"\s+")
_CURLY_QUOTE_TRANS = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u201f": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u2212": "-",
    }
)
_MD_STRIP_RE = re.compile(r"\*\*|__|##+")
_INDIACODE_SUPERSCRIPT_RE = re.compile(r"(?<!\w)\d+\[")
_PROVISION_KINDS = frozenset(
    {
        "statute_section",
        "constitution_article",
        "constitution_schedule",
        "cpc_order_rule",
        "regulation_clause",
    }
)


def _excerpt_cap(compact: bool) -> int:
    return 180 if compact else 400


# Resource ceilings for one audit request.
MAX_TEXT_DERIVED_CITATIONS = MAX_CITATIONS  # 50 unique citations parsed from free text
MAX_PDF_AUDITS_PER_REQUEST = 3
MAX_TOTAL_AUDIT_FINDINGS = MAX_CITATIONS * 2 + MAX_VERIFY_QUOTES  # 110


def _card_is_banned(card: JudgmentCard, docket_extra: Any = None) -> bool:
    return record_ban(
        (
            card.snippet,
            card.title,
            card.cnr,
            card.case_id,
            card.court,
            card.court_code,
            card.bench,
            card.author_judge,
            card.disposal_nature,
            card.case_type,
            *card.coram,
        ),
        docket_extra if isinstance(docket_extra, dict) else None,
    ).blocked


def _meta_is_banned(meta: JudgmentMeta) -> bool:
    return record_ban(
        (
            meta.snippet,
            meta.title,
            meta.cnr,
            meta.case_id,
            meta.court_name,
            meta.court_code,
            meta.bench,
            meta.author_judge,
            meta.disposal_nature,
            meta.case_type,
            meta.petitioner,
            meta.respondent,
            *meta.coram,
        ),
        meta.docket_extra if isinstance(meta.docket_extra, dict) else None,
    ).blocked


def _framed_card_dict(
    card: JudgmentCard, *, cap: int = 400
) -> dict[str, Any] | None:
    """Return a card dict with its snippet framed, or None when banned."""
    if _card_is_banned(card):
        return None
    if card.snippet:
        card = card.model_copy(
            update={
                "snippet": ensure_framed(
                    card.snippet[:cap],
                    doc_id=card.case_id,
                    provenance=card.provenance,
                )
            }
        )
    return card.model_dump(mode="json")


def _banned_judgment_finding(
    raw_citation: str,
    span: Any,
    parsed_dict: dict[str, Any] | None,
) -> AuditFinding:
    return AuditFinding(
        raw_citation=raw_citation,
        span=span,
        parsed=parsed_dict,
        status="NOT_FOUND_IN_CORPUS",
        coverage_note=(
            "Matched a judgment subject to a statutory/judicial publication ban; "
            "its text and metadata are withheld."
        ),
    )


def _summarize_findings(findings: list[AuditFinding]) -> dict[str, int]:
    summary: dict[str, int] = {}
    for f in findings:
        summary[f.status] = summary.get(f.status, 0) + 1
    return summary


def _framed_or_raw(text: str, *, cap: int, doc_id: str, provenance: SourceProvenance | None) -> str:
    """Return ``text[:cap]`` wrapped in the provenance frame when provenance is known."""
    if provenance is None:
        return text[:cap]
    return ensure_framed(text[:cap], doc_id=doc_id, provenance=provenance)


def _norm_quote(s: str) -> str:
    norm = unicodedata.normalize("NFKC", s)
    norm = norm.translate(_CURLY_QUOTE_TRANS)
    norm = _MD_STRIP_RE.sub("", norm)
    norm = _INDIACODE_SUPERSCRIPT_RE.sub("[", norm)
    return _WS_RE.sub(" ", norm.strip().lower())


def _audit_parsed_citation(
    p: ParsedCitation,
    *,
    backend: Any,
    check_date: Date,
    cs_only: bool,
    compact: bool = False,
) -> AuditFinding:
    parsed_dict = None if compact else p.model_dump(mode="json")
    excerpt_cap = _excerpt_cap(compact)

    # 1. Statutory / Constitutional / Regulatory provisions
    if p.kind in _PROVISION_KINDS:
        act_name = p.act_or_court or "Constitution"
        # Carry the subsection into the lookup so the backend reports
        # requested_sub_ref/sub_ref_found for the verification decision.
        lookup_ref = p.base_ref
        if p.sub_ref:
            if p.kind == "constitution_schedule":
                lookup_ref = f"{p.base_ref} {p.sub_ref}"
            else:
                lookup_ref = f"{p.base_ref}{p.sub_ref}"
        try:
            rec = backend.get_provision(
                act_name,
                lookup_ref,
                include_text=True,
                include_links=False,
                commercial_safe_only=cs_only,
            )
        except CommercialLicenseBlocked as exc:
            return AuditFinding(
                raw_citation=p.raw_text,
                span=p.span,
                parsed=parsed_dict,
                status="COMMERCIAL_LICENSE_BLOCKED",
                coverage_note=exc.message,
            )

        if rec is None:
            if p.kind == "cpc_order_rule":
                return AuditFinding(
                    raw_citation=p.raw_text,
                    span=p.span,
                    parsed=parsed_dict,
                    status="NOT_FOUND_IN_CORPUS",
                    coverage_note=(
                        f"CPC Order/Rule {p.base_ref!r} is not indexed in the local SQLite core "
                        "(partial CPC Order/Rule coverage)."
                    ),
                )
            # Check if the Act itself exists in catalog
            try:
                backend.browse_statute(act=act_name, commercial_safe_only=cs_only)
                status: AuditStatus = "INVALID_STATUTORY_REF"
                note = f"Act {act_name!r} is indexed, but provision {p.base_ref!r} does not exist."
            except Exception:
                status = "NOT_FOUND_IN_CORPUS"
                note = f"Neither Act {act_name!r} nor provision {p.base_ref!r} was found in the indexed corpus."
            return AuditFinding(
                raw_citation=p.raw_text,
                span=p.span,
                parsed=parsed_dict,
                status=status,
                coverage_note=note,
            )

        val = rec.validity
        if p.sub_ref:
            meta = rec.metadata or {}
            requested_sub = meta.get("requested_sub_ref")
            if requested_sub is not None:
                sub_found = bool(meta.get("sub_ref_found"))
            else:
                sub_found = str(p.sub_ref) in (rec.text or "")
            if not sub_found:
                return AuditFinding(
                    raw_citation=p.raw_text,
                    span=p.span,
                    parsed=parsed_dict,
                    status="NOT_FOUND_IN_CORPUS",
                    canonical_record={
                        "doc_id": rec.doc_id,
                        "act": rec.act,
                        "ref": rec.ref,
                        "title": rec.title,
                        "status": val.status,
                    },
                    validity=val,
                    coverage_note=(
                        f"Subsection/clause {str(p.sub_ref)[:64]!r} of "
                        f"{rec.act} {rec.ref} was not found in the indexed provision text."
                    ),
                    provenance=rec.provenance,
                )

        if val.status in {"struck_down", "read_down", "partially_struck_down", "kept_in_abeyance"} or val.invalidating_judgment is not None:
            st: AuditStatus = "VERIFIED_STRUCK_DOWN_OR_READ_DOWN"
        elif val.status in {"repealed", "omitted"} and (val.repeal_date is None or val.repeal_date <= check_date):
            st = "VERIFIED_REPEALED"
        else:
            st = "VERIFIED"

        return AuditFinding(
            raw_citation=p.raw_text,
            span=p.span,
            parsed=parsed_dict,
            status=st,
            canonical_record={
                "doc_id": rec.doc_id,
                "act": rec.act,
                "ref": rec.ref,
                "title": rec.title,
                "status": val.status,
            },
            validity=val,
            matched_excerpt=ensure_framed(
                rec.text[:excerpt_cap],
                doc_id=rec.doc_id,
                provenance=rec.provenance,
            ),
            provenance=rec.provenance,
        )

    # 2. Constitutional Amendment
    if p.kind == "constitution_amendment":
        try:
            num = int(p.base_ref)
            hist = backend.get_provision_history(
                "Constitution",
                amendment_number=num,
                commercial_safe_only=cs_only,
            )
        except Exception:
            hist = None
        if hist and hist.amendments:
            am = hist.amendments[0]
            am_record = am.model_dump(mode="json")
            if am.summary:
                am_record["summary"] = ensure_framed(
                    am.summary[:excerpt_cap],
                    doc_id=am.amendment_id,
                    provenance=am.provenance,
                )
            return AuditFinding(
                raw_citation=p.raw_text,
                span=p.span,
                parsed=parsed_dict,
                status="VERIFIED",
                canonical_record=am_record,
                matched_excerpt=ensure_framed(
                    am.summary[:excerpt_cap],
                    doc_id=am.amendment_id,
                    provenance=am.provenance,
                ),
                provenance=am.provenance,
            )
        return AuditFinding(
            raw_citation=p.raw_text,
            span=p.span,
            parsed=parsed_dict,
            status="NOT_FOUND_IN_CORPUS",
            coverage_note="Constitutional amendment not found in verified Amendments 1-106 table.",
        )

    # 3. Judicial citations (CNR, INSC, HC neutral, AIR, SCC, SCR, other reporters)
    try:
        metas = resolve_judgment_across_tiers(p.base_ref, commercial_safe_only=cs_only)
    except CommercialLicenseBlocked as exc:
        return AuditFinding(
            raw_citation=p.raw_text,
            span=p.span,
            parsed=parsed_dict,
            status="COMMERCIAL_LICENSE_BLOCKED",
            coverage_note=exc.message,
        )

    if not metas:
        return AuditFinding(
            raw_citation=p.raw_text,
            span=p.span,
            parsed=parsed_dict,
            status="NOT_FOUND_IN_CORPUS",
            coverage_note="Citation did not match any indexed judgment record.",
        )
    if len(metas) > 1:
        candidates: list[dict[str, Any]] = []
        banned = 0
        for m in metas[:5]:
            framed_candidate = _framed_card_dict(
                SqliteStore._meta_to_card(m), cap=excerpt_cap
            )
            if framed_candidate is None:
                banned += 1
                continue
            candidates.append(framed_candidate)
        if not candidates:
            return _banned_judgment_finding(p.raw_text, p.span, parsed_dict)
        return AuditFinding(
            raw_citation=p.raw_text,
            span=p.span,
            parsed=parsed_dict,
            status="AMBIGUOUS",
            candidates=candidates,
            coverage_note=(
                f"Matched {len(metas)} distinct judgments"
                + (f"; {banned} publication-banned candidate(s) withheld." if banned else ".")
            ),
        )

    meta = metas[0]
    if _meta_is_banned(meta):
        return _banned_judgment_finding(p.raw_text, p.span, parsed_dict)

    card = SqliteStore._meta_to_card(meta)
    larger_cnt = 0
    try:
        if hasattr(backend, "count_larger_bench_citations"):
            larger_cnt = int(backend.count_larger_bench_citations(meta.case_id, meta.bench_strength))
        else:
            tr = backend.trace_precedent(meta.case_id, limit=1, commercial_safe_only=cs_only)
            larger_cnt = tr.cited_by_larger_bench_count
    except Exception:
        larger_cnt = 0

    framed_card = _framed_card_dict(card, cap=excerpt_cap)
    if framed_card is None:
        return _banned_judgment_finding(p.raw_text, p.span, parsed_dict)
    excerpt_ok = bool(meta.snippet) and excerpt_allowed(meta.snippet, meta.docket_extra)
    return AuditFinding(
        raw_citation=p.raw_text,
        span=p.span,
        parsed=parsed_dict,
        status="VERIFIED",
        canonical_record=framed_card,
        cited_by_count=meta.cited_by_count,
        cited_by_larger_bench_count=larger_cnt,
        matched_excerpt=ensure_framed(
            meta.snippet[:excerpt_cap],
            doc_id=meta.case_id,
            provenance=meta.provenance,
        )
        if excerpt_ok and meta.snippet
        else None,
        provenance=meta.provenance,
    )


def _run_verify_citations(
    text: str | None = None,
    citations: list[str] | None = None,
    check_date: Date | str | None = None,
    verify_quotes: list[QuoteCheckInput | dict[str, str]] | None = None,
    commercial_safe_only: bool = False,
    compact: bool = False,
) -> tuple[CitationAuditResponse, list[tuple[int, QuoteCheckInput, JudgmentMeta]]]:
    if not text and not citations and not verify_quotes:
        raise InvalidFilter(
            "Provide at least one of text, citations, or verify_quotes.",
            kind="input",
            hint="Pass draft text or an explicit list of citation strings to audit.",
        )
    if text is not None:
        validate_query_length(text, max_length=MAX_DRAFT_TEXT_LENGTH, field="text")
    if citations is not None and len(citations) > 50:
        raise InvalidFilter(
            f"Too many explicit citations ({len(citations)}); maximum is 50 per call.",
            kind="citations",
        )
    if verify_quotes is not None and len(verify_quotes) > 10:
        raise InvalidFilter(
            f"Too many verify_quotes items ({len(verify_quotes)}); maximum is 10 per call.",
            kind="verify_quotes",
        )
    # Bound every citation-like string before it reaches the regex parser.
    for raw in citations or ():
        validate_text_length(raw, MAX_CITATION_LENGTH, field="citations")
    for item in verify_quotes or ():
        if isinstance(item, QuoteCheckInput):
            raw_citation = item.citation
            raw_quote = item.quote
        elif isinstance(item, dict):
            raw_citation = str(item.get("citation") or "")
            raw_quote = str(item.get("quote") or "")
        else:
            continue
        validate_text_length(raw_citation, MAX_CITATION_LENGTH, field="verify_quotes.citation")
        validate_text_length(raw_quote, MAX_VERIFY_QUOTE_LENGTH, field="verify_quotes.quote")

    effective_date = parse_optional_date(check_date, field="check_date") or Date.today()
    cs_only = effective_commercial_safe(commercial_safe_only)
    backend = get_backend()
    alias_map = backend.get_alias_map()

    findings: list[AuditFinding] = []
    pdf_candidates: list[tuple[int, QuoteCheckInput, JudgmentMeta]] = []
    audit_cache: dict[tuple[str, str, str, str], AuditFinding] = {}

    def _audit_cached(p: ParsedCitation) -> AuditFinding:
        cache_key = (
            p.kind,
            (p.act_or_court or "").lower(),
            p.base_ref.lower(),
            (p.sub_ref or "").lower(),
        )
        cached = audit_cache.get(cache_key)
        if cached is not None:
            return cached.model_copy(
                update={
                    "raw_citation": p.raw_text,
                    "span": p.span,
                    "parsed": None if compact else p.model_dump(mode="json"),
                }
            )
        finding = _audit_parsed_citation(
            p,
            backend=backend,
            check_date=effective_date,
            cs_only=cs_only,
            compact=compact,
        )
        audit_cache[cache_key] = finding
        return finding

    if text and text.strip():
        # Cap unique text-derived citations: a 50k draft of distinct fake
        # citations must never fan out into thousands of cold-tier lookups.
        seen_text_citations: set[tuple[str, str, str, str]] = set()
        for p in parse_citations(text, alias_map=alias_map):
            key = (
                p.kind,
                (p.act_or_court or "").lower(),
                p.base_ref.lower(),
                (p.sub_ref or "").lower(),
            )
            if key in seen_text_citations:
                continue
            if len(seen_text_citations) >= MAX_TEXT_DERIVED_CITATIONS:
                break
            seen_text_citations.add(key)
            findings.append(_audit_cached(p))

    if citations:
        for raw in citations:
            clean = (raw or "").strip()
            if not clean:
                continue
            parsed = parse_single_citation(clean, alias_map=alias_map)
            if parsed is None:
                findings.append(
                    AuditFinding(
                        raw_citation=clean,
                        status="NOT_FOUND_IN_CORPUS",
                        coverage_note="Could not parse as a recognized Indian statutory or judicial citation.",
                    )
                )
            else:
                findings.append(_audit_cached(parsed.model_copy(update={"raw_text": clean})))

    if verify_quotes:
        excerpt_cap = _excerpt_cap(compact)
        for item in verify_quotes:
            q_in = item if isinstance(item, QuoteCheckInput) else QuoteCheckInput(**item)
            parsed = parse_single_citation(q_in.citation, alias_map=alias_map)
            doc_id = q_in.citation
            prov = None
            canon_rec: dict[str, Any] | None = None
            norm_needle = _norm_quote(q_in.quote)
            q_status: AuditStatus = "NOT_FOUND_IN_CORPUS"
            matched_para: int | None = None
            excerpt: str | None = None
            resolved_jm: JudgmentMeta | None = None
            doc_banned = False

            if parsed is not None and parsed.kind in _PROVISION_KINDS:
                rec = backend.get_provision(
                    parsed.act_or_court or "Constitution",
                    parsed.base_ref,
                    include_text=True,
                    include_links=False,
                    commercial_safe_only=cs_only,
                )
                if rec is not None:
                    doc_id = rec.doc_id
                    prov = rec.provenance
                    canon_rec = {"act": rec.act, "ref": rec.ref, "title": rec.title}
                    if rec.text and norm_needle and norm_needle in _norm_quote(rec.text):
                        q_status = "QUOTE_VERIFIED"
                        matched_para = 1
                    else:
                        q_status = "QUOTE_MISMATCH" if rec.text else "NOT_FOUND_IN_CORPUS"
                    if rec.text and prov is not None:
                        excerpt = ensure_framed(
                            rec.text[:excerpt_cap], doc_id=doc_id, provenance=prov
                        )
                    elif rec.text and q_status == "QUOTE_VERIFIED":
                        excerpt = rec.text[:excerpt_cap]
            else:
                ident = parsed.base_ref if parsed is not None else q_in.citation
                try:
                    metas = resolve_judgment_across_tiers(ident, commercial_safe_only=cs_only)
                except CommercialLicenseBlocked as exc:
                    q_status = "COMMERCIAL_LICENSE_BLOCKED"
                    metas = []
                    findings.append(
                        AuditFinding(
                            raw_citation=q_in.citation,
                            parsed=None if compact else (parsed.model_dump(mode="json") if parsed else None),
                            status=q_status,
                            coverage_note=exc.message,
                        )
                    )
                    continue
                if len(metas) == 1:
                    jm = metas[0]
                    resolved_jm = jm
                    doc_id = jm.case_id
                    prov = jm.provenance
                    if _meta_is_banned(jm):
                        findings.append(
                            _banned_judgment_finding(
                                q_in.citation,
                                None,
                                None if compact else (parsed.model_dump(mode="json") if parsed else None),
                            )
                        )
                        continue
                    canon_rec = _framed_card_dict(
                        SqliteStore._meta_to_card(jm), cap=excerpt_cap
                    )
                    if canon_rec is None:
                        findings.append(
                            _banned_judgment_finding(
                                q_in.citation,
                                None,
                                None if compact else (parsed.model_dump(mode="json") if parsed else None),
                            )
                        )
                        continue

                    # 1. Check LanceDB judgment chunks first when full-text chunks exist (for accurate para_start)
                    if jm.has_lance_text:
                        try:
                            lance = getattr(get_retrieval(), "lance", None)
                            if lance is not None and hasattr(lance, "get_judgment_chunks"):
                                chunks = lance.get_judgment_chunks(
                                    jm.case_id, commercial_safe_only=cs_only
                                )
                                chunk_texts = [str(ch.get("text") or "") for ch in chunks]
                                if record_ban(
                                    (jm.snippet, *chunk_texts), jm.docket_extra
                                ).blocked:
                                    doc_banned = True
                                else:
                                    for ch, ch_text in zip(chunks, chunk_texts):
                                        if (
                                            ch_text
                                            and norm_needle
                                            and norm_needle in _norm_quote(ch_text)
                                        ):
                                            q_status = "QUOTE_VERIFIED"
                                            matched_para = int(ch.get("para_start") or 1)
                                            excerpt = _framed_or_raw(
                                                ch_text, cap=excerpt_cap, doc_id=doc_id, provenance=prov
                                            )
                                            break
                        except StorageUnavailable:
                            pass

                    # 2. Check jm.snippet and jm.title
                    if not doc_banned and q_status != "QUOTE_VERIFIED":
                        matched_src: str | None = None
                        for candidate in (jm.snippet, jm.title):
                            if (
                                candidate
                                and norm_needle
                                and norm_needle in _norm_quote(candidate)
                                and excerpt_allowed(candidate, jm.docket_extra)
                            ):
                                matched_src = candidate
                                break

                        if matched_src is not None:
                            q_status = "QUOTE_VERIFIED"
                            matched_para = 1
                            excerpt = _framed_or_raw(
                                matched_src, cap=excerpt_cap, doc_id=doc_id, provenance=prov
                            )
                        else:
                            # 3. Check LanceDB judgment chunks if not yet checked
                            if not jm.has_lance_text:
                                try:
                                    lance = getattr(get_retrieval(), "lance", None)
                                    if lance is not None and hasattr(lance, "get_judgment_chunks"):
                                        chunks = lance.get_judgment_chunks(
                                            jm.case_id, commercial_safe_only=cs_only
                                        )
                                        chunk_texts = [
                                            str(ch.get("text") or "") for ch in chunks
                                        ]
                                        if record_ban(
                                            (jm.snippet, *chunk_texts), jm.docket_extra
                                        ).blocked:
                                            doc_banned = True
                                        else:
                                            for ch, ch_text in zip(chunks, chunk_texts):
                                                if (
                                                    ch_text
                                                    and norm_needle
                                                    and norm_needle in _norm_quote(ch_text)
                                                ):
                                                    q_status = "QUOTE_VERIFIED"
                                                    matched_para = int(ch.get("para_start") or 1)
                                                    excerpt = _framed_or_raw(
                                                        ch_text, cap=excerpt_cap, doc_id=doc_id, provenance=prov
                                                    )
                                                    break
                                except StorageUnavailable:
                                    pass

                            if not doc_banned and q_status != "QUOTE_VERIFIED":
                                fallback_text: str | None = jm.snippet or jm.title
                                if fallback_text and not excerpt_allowed(
                                    fallback_text, jm.docket_extra
                                ):
                                    fallback_text = None
                                q_status = "QUOTE_MISMATCH" if fallback_text else "NOT_FOUND_IN_CORPUS"
                                if fallback_text and prov is not None:
                                    excerpt = ensure_framed(
                                        fallback_text[:excerpt_cap],
                                        doc_id=doc_id,
                                        provenance=prov,
                                    )

            if doc_banned:
                q_status = "NOT_FOUND_IN_CORPUS"
                excerpt = None
                canon_rec = None
                matched_para = None
            finding_idx = len(findings)
            findings.append(
                AuditFinding(
                    raw_citation=q_in.citation,
                    parsed=None if compact else (parsed.model_dump(mode="json") if parsed else None),
                    status=q_status,
                    canonical_record=canon_rec,
                    matched_para_num=matched_para,
                    matched_excerpt=excerpt,
                    provenance=prov,
                )
            )
            if (
                q_status == "QUOTE_MISMATCH"
                and resolved_jm is not None
                and resolved_jm.pdf_s3_bucket
                and resolved_jm.pdf_s3_key
            ):
                pdf_candidates.append((finding_idx, q_in, resolved_jm))

    # Hard ceilings: bounded findings and a bounded number of PDF upgrades per
    # audit request, regardless of how many quotes/citations were admitted.
    findings = findings[:MAX_TOTAL_AUDIT_FINDINGS]
    pdf_candidates = [
        c for c in pdf_candidates[:MAX_PDF_AUDITS_PER_REQUEST] if c[0] < len(findings)
    ]
    return (
        CitationAuditResponse(
            checked_as_of=effective_date,
            precedent_status="unverified_automated",
            summary=_summarize_findings(findings),
            findings=findings,
        ),
        pdf_candidates,
    )


async def verify_citations(
    text: str | None = None,
    citations: list[str] | None = None,
    check_date: Date | str | None = None,
    verify_quotes: list[QuoteCheckInput | dict[str, str]] | None = None,
    commercial_safe_only: bool = False,
    compact: bool = False,
) -> CitationAuditResponse:
    """Audit citations and verbatim quotes in a legal brief or explicit citation list."""
    resp, pdf_candidates = await asyncio.to_thread(
        _run_verify_citations,
        text=text,
        citations=citations,
        check_date=check_date,
        verify_quotes=verify_quotes,
        commercial_safe_only=commercial_safe_only,
        compact=compact,
    )
    if pdf_candidates:
        try:
            offline = get_settings().offline_only
        except Exception:
            offline = True
        if not offline:
            try:
                fetcher = get_pdf_fetcher()
            except StorageUnavailable:
                fetcher = None
            if fetcher is not None:
                excerpt_cap = _excerpt_cap(compact)
                sem = asyncio.Semaphore(4)

                async def _check_pdf(
                    idx: int, q_in: QuoteCheckInput, jm: JudgmentMeta
                ) -> tuple[int, int, str] | None:
                    norm_needle = _norm_quote(q_in.quote)
                    if not norm_needle:
                        return None
                    # Fail closed: never upgrade a finding from a PDF whose full
                    # text could not be scanned for a publication-ban directive.
                    try:
                        ban = await document_ban(jm)
                    except Exception:
                        ban = None
                    if ban is None or ban.blocked:
                        return None
                    async with sem:
                        try:
                            content = await fetcher.fetch_and_read(
                                jm,
                                mode="search_within",
                                query=q_in.quote,
                                max_chars=24_000,
                                # Quote verification never needs OCR (cost/CPU).
                                enable_ocr=False,
                            )
                        except (PdfFetchError, StorageUnavailable):
                            return None
                    for ex in content.excerpts:
                        if (
                            ex.text
                            and norm_needle in _norm_quote(ex.text)
                            and excerpt_allowed(ex.text, jm.docket_extra)
                        ):
                            framed = _framed_or_raw(
                                ex.text,
                                cap=excerpt_cap,
                                doc_id=jm.case_id,
                                provenance=jm.provenance,
                            )
                            return (idx, ex.para_num or 1, framed)
                    return None

                results = await asyncio.gather(
                    *(_check_pdf(idx, q_in, jm) for idx, q_in, jm in pdf_candidates)
                )
                upgraded = False
                for res in results:
                    if res is None:
                        continue
                    idx, para_num, framed = res
                    finding = resp.findings[idx]
                    finding.status = "QUOTE_VERIFIED"
                    finding.matched_para_num = para_num
                    finding.matched_excerpt = framed
                    upgraded = True
                if upgraded:
                    resp.summary = _summarize_findings(resp.findings)
    return resp


def register(mcp: Any) -> None:
    @mcp.tool(
        name="verify_citations",
        description=(
            "Deterministically extract and audit every Indian statutory and judicial citation in a "
            "legal brief (text up to 50,000 chars) or explicit citations list, plus optional verbatim "
            "quote checks (verify_quotes). Classifies each citation into VERIFIED, VERIFIED_REPEALED "
            "(e.g. IPC/CrPC/IEA after 2024-07-01), VERIFIED_STRUCK_DOWN_OR_READ_DOWN (e.g. IT Act s.66A, "
            "IPC s.497), NOT_FOUND_IN_CORPUS (hallucinated citations like AIR 1973 SC 9999), "
            "INVALID_STATUTORY_REF, AMBIGUOUS, QUOTE_VERIFIED, QUOTE_MISMATCH, or COMMERCIAL_LICENSE_BLOCKED."
        ),
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
            "title": "Audit legal brief citations, statutory validity & quotes",
        },
    )
    @structured_errors
    async def _tool(
        text: str | None = None,
        citations: list[str] | None = None,
        check_date: str | None = None,
        verify_quotes: list[QuoteCheckInput | dict[str, str]] | None = None,
        commercial_safe_only: bool = False,
        compact: bool = False,
    ) -> CitationAuditResponse:
        return await verify_citations(
            text=text,
            citations=citations,
            check_date=check_date,
            verify_quotes=verify_quotes,
            commercial_safe_only=commercial_safe_only,
            compact=compact,
        )
