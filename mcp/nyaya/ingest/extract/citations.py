"""Citation graph edge extractor delegating to shared ``nyaya.citations.parse_citations``."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal

from ...citations import parse_citations

CitationTreatment = Literal["referred", "relied_on", "distinguished", "overruled"]

_OVERRULED_RE = re.compile(
    r"\b(?:overruled|per\s+incuriam|set\s+aside)\b",
    re.IGNORECASE,
)
_NEGATED_OVERRULED_RE = re.compile(
    r"\b(?:not|never|neither|nor|no|hardly|scarcely|cannot\s+be\s+(?:said\s+to\s+be|treated\s+as))\s+"
    r"(?:been\s+|expressly\s+|specifically\s+|impliedly\s+|in\s+any\s+way\s+|held\s+to\s+be\s+){0,3}"
    r"(?:overruled|per\s+incuriam|set\s+aside)\b",
    re.IGNORECASE,
)
_DISTINGUISHED_RE = re.compile(
    r"\b(?:distinguished|not\s+applicable|inapplicable|confined\s+to\s+its\s+(?:own\s+)?facts)\b",
    re.IGNORECASE,
)
_RELIED_ON_RE = re.compile(
    r"\b(?:relied\s+(?:upon|on)|relying\s+(?:upon|on)|followed|(?<!the\s)following|affirmed|binding|applied)\b",
    re.IGNORECASE,
)

_VS_NORM_RE = re.compile(r"\b(?:vs?\.?|versus)\b", re.IGNORECASE)
_PUNCT_SPACE_RE = re.compile(r"[.,;:'\"()\[\]]+")
_WS_RE = re.compile(r"\s+")

_TITLE_CONNECTOR = r"(?:of|the|and|&|for|in|on|at|to|re|anr\.?|ors\.?)"
_TITLE_TOKEN = r"[A-Z][A-Za-z0-9.&'’()/-]*"
_PARTY_EXPR = rf"(?:{_TITLE_TOKEN}(?:\s+(?:{_TITLE_CONNECTOR}|{_TITLE_TOKEN})){{0,9}})"
_TITLE_YEAR_RE = re.compile(
    rf"\b(?P<p1>{_PARTY_EXPR})\s+(?i:v\.?|vs\.?|versus)\s+(?P<p2>{_PARTY_EXPR})"
    rf"\s*,?\s*[\(\[](?P<year>(?:19|20)\d{{2}})[\)\]]"
)


class _NormalizedTitleYearDict(dict[tuple[str, int], str]):
    """Marker dict subclass indicating keys are already normalized via ``normalize_case_title``."""


def normalize_case_title(title: str) -> str:
    """Normalize a case title (parties + v./vs.) for deterministic matching."""
    if not title:
        return ""
    cleaned = _VS_NORM_RE.sub(" v ", title.lower())
    cleaned = _PUNCT_SPACE_RE.sub(" ", cleaned)
    return _WS_RE.sub(" ", cleaned).strip()


def build_normalized_title_year_map(
    raw_map: Mapping[tuple[str, int], str] | None,
) -> dict[tuple[str, int], str]:
    """Normalize keys of a ``(title, year) -> case_id`` mapping once."""
    if not raw_map:
        return _NormalizedTitleYearDict()
    if isinstance(raw_map, _NormalizedTitleYearDict):
        return raw_map
    normalized = _NormalizedTitleYearDict()
    for (raw_title, raw_year), case_id in raw_map.items():
        if not raw_title or not case_id:
            continue
        try:
            year_int = int(raw_year)
        except (TypeError, ValueError):
            continue
        norm_title = normalize_case_title(str(raw_title))
        if norm_title:
            normalized.setdefault((norm_title, year_int), str(case_id))
    return normalized


def classify_citation_treatment(excerpt: str) -> CitationTreatment:
    """Classify precedent treatment from the surrounding citation excerpt."""
    normalized = _WS_RE.sub(" ", (excerpt or "").strip())
    if not normalized:
        return "referred"
    positive_overrule_text = _NEGATED_OVERRULED_RE.sub(" ", normalized)
    if _OVERRULED_RE.search(positive_overrule_text):
        return "overruled"
    if _DISTINGUISHED_RE.search(normalized):
        return "distinguished"
    if _RELIED_ON_RE.search(normalized):
        return "relied_on"
    return "referred"


def _excerpt_around(text: str, span: tuple[int, int] | None, window: int = 120) -> str:
    if not span:
        return text[: window * 2].strip()
    start = max(0, span[0] - window)
    end = min(len(text), span[1] + window)
    return " ".join(text[start:end].split())


def _overlaps(span: tuple[int, int], occupied: list[tuple[int, int]]) -> bool:
    s, e = span
    return any(s < oe and os < e for os, oe in occupied)


def _resolve_title_year_match(
    p1: str,
    p2: str,
    year: int,
    norm_title_map: Mapping[tuple[str, int], str],
) -> tuple[str | None, int]:
    """Match ``(p1, p2, year)`` against ``norm_title_map``, dropping leading cue words if needed.

    Returns ``(case_id, trimmed_word_count)``.
    """
    p2_norm = normalize_case_title(p2)
    if not p2_norm:
        return None, 0
    p1_words = p1.split()
    for start_idx in range(len(p1_words)):
        candidate_p1 = normalize_case_title(" ".join(p1_words[start_idx:]))
        if not candidate_p1:
            continue
        case_id = norm_title_map.get((f"{candidate_p1} v {p2_norm}", year))
        if case_id:
            return case_id, start_idx
    return None, 0


def extract_citation_edges(
    *,
    from_id: str,
    from_kind: Literal["provision", "judgment"],
    text: str,
    from_year: int | None = None,
    from_bench_strength: int | None = None,
    alias_map: Mapping[str, str] | None = None,
    known_judgment_map: Mapping[str, str] | None = None,
    known_provision_map: Mapping[str, str] | None = None,
    known_title_year_map: Mapping[tuple[str, int], str] | None = None,
    para_ref: str | None = None,
) -> list[dict[str, Any]]:
    """Extract deduplicated citation graph edges from judgment or provision text."""
    parsed_list = parse_citations(text, alias_map=alias_map)
    j_map = known_judgment_map or {}
    p_map = known_provision_map or {}
    norm_title_map = build_normalized_title_year_map(known_title_year_map)

    seen: set[tuple[str, str, str]] = set()
    edges: list[dict[str, Any]] = []
    occupied_spans: list[tuple[int, int]] = []

    for p in parsed_list:
        if p.span is not None:
            occupied_spans.append(p.span)
        to_kind: Literal["provision", "judgment"]
        relation: str
        if p.kind in ("cnr", "sc_neutral", "hc_neutral", "air", "scc", "scr", "other_reporter"):
            to_kind = "judgment"
            to_id = j_map.get(p.canonical_key, p.canonical_key)
            relation = "cites"
        else:
            to_kind = "provision"
            to_id = p_map.get(p.canonical_key, p.canonical_key)
            relation = "interprets" if from_kind == "judgment" else "references"

        if to_id == from_id:
            continue

        edge_key = (from_id, to_id, relation)
        if edge_key in seen:
            continue
        seen.add(edge_key)

        excerpt = _excerpt_around(text, p.span)
        edges.append(
            {
                "from_id": from_id,
                "from_kind": from_kind,
                "to_id": to_id,
                "to_kind": to_kind,
                "relation": relation,
                "para_ref": para_ref,
                "quoting_excerpt": excerpt,
                "treatment": classify_citation_treatment(excerpt),
                "from_year": from_year,
                "from_bench_str": from_bench_strength,
                "precedent_status": "unverified_automated",
            }
        )

    if norm_title_map and text:
        for m in _TITLE_YEAR_RE.finditer(text):
            # Skip if the (YYYY) token is already part of an adjacent reporter citation
            year_span = (max(0, m.start("year") - 1), min(len(text), m.end("year") + 1))
            if _overlaps(year_span, occupied_spans):
                continue

            year_val = int(m.group("year"))
            resolved_id, dropped = _resolve_title_year_match(
                m.group("p1"), m.group("p2"), year_val, norm_title_map
            )
            if not resolved_id or resolved_id == from_id:
                continue

            edge_key = (from_id, resolved_id, "cites")
            if edge_key in seen:
                continue
            seen.add(edge_key)

            span_start = m.start("p1")
            if dropped > 0:
                p1_text = m.group("p1")
                words = list(re.finditer(r"\S+", p1_text))
                if dropped < len(words):
                    span_start += words[dropped].start()
            span = (span_start, m.end())
            excerpt = _excerpt_around(text, span)

            edges.append(
                {
                    "from_id": from_id,
                    "from_kind": from_kind,
                    "to_id": resolved_id,
                    "to_kind": "judgment",
                    "relation": "cites",
                    "para_ref": para_ref,
                    "quoting_excerpt": excerpt,
                    "treatment": classify_citation_treatment(excerpt),
                    "from_year": from_year,
                    "from_bench_str": from_bench_strength,
                    "precedent_status": "unverified_automated",
                }
            )

    return edges
