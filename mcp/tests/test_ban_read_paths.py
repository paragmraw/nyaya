"""Publication-ban enforcement at every read path (windows, cards, excerpts)."""

from __future__ import annotations

import importlib
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from nyaya.exceptions import (
    AmbiguousReference,
    InvalidFilter,
    PdfFetchError,
    TextUnavailableMetadataOnly,
)
from nyaya.models import (
    AnalyticsBucket,
    AnalyticsResult,
    CitationEdgeRecord,
    JudgmentCard,
    JudgmentContent,
    JudgmentExcerpt,
    JudgmentMeta,
    JudgmentSearchResponse,
    PrecedentEdge,
    ProvisionRecord,
    SourceProvenance,
    StatutoryValidity,
)

cross_reference_mod = importlib.import_module("nyaya.tools.cross_reference")
get_judgment_mod = importlib.import_module("nyaya.tools.get_judgment")
batch_mod = importlib.import_module("nyaya.tools.get_judgments_batch")
analytics_mod = importlib.import_module("nyaya.tools.judgment_analytics")
search_mod = importlib.import_module("nyaya.tools.search_judgments")
trace_mod = importlib.import_module("nyaya.tools.trace_precedent")
verify_mod = importlib.import_module("nyaya.tools.verify_citations")
guard = importlib.import_module("nyaya.tools._publication_guard")

BANNED_TEXT = (
    "The matter was heard in camera and the record shall not be published."
)
CLEAN_TEXT = "The Court considered Article 21 and the right to privacy."


def _prov() -> SourceProvenance:
    return SourceProvenance(
        source_id="dattam-sc",
        source_name="Dattam SC",
        source_url="https://indian-supreme-court-judgments.s3.ap-south-1.amazonaws.com",
        license_spdx="CC-BY-4.0",
        commercial_safe=True,
        terms_status="cleared",
        as_of=date(2026, 11, 22),
    )


def _meta(
    case_id: str = "sc:2024:demo",
    *,
    snippet: str | None = CLEAN_TEXT,
    title: str = "Demo v. State",
    docket_extra: dict[str, Any] | None = None,
    with_pdf: bool = True,
) -> JudgmentMeta:
    return JudgmentMeta(
        case_id=case_id,
        court_tier="supreme_court",
        court_code="SCI",
        court_name="Supreme Court of India",
        title=title,
        neutral_citation="2024 INSC 1",
        snippet=snippet,
        docket_extra=docket_extra or {},
        pdf_s3_bucket="indian-supreme-court-judgments" if with_pdf else None,
        pdf_s3_key="data/pdf/year=2024/english/demo.pdf" if with_pdf else None,
        provenance=_prov(),
    )


def _card(
    case_id: str = "sc:2024:demo",
    *,
    title: str = "Demo v. State",
    snippet: str | None = CLEAN_TEXT,
) -> JudgmentCard:
    return JudgmentCard(
        case_id=case_id,
        title=title,
        court="Supreme Court of India",
        court_code="SCI",
        court_tier="supreme_court",
        snippet=snippet,
        provenance=_prov(),
    )


async def test_full_document_ban_is_detected_outside_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeFetcher:
        def __init__(self) -> None:
            self.calls = 0

        async def fetch_document_text(self, meta: JudgmentMeta) -> str:
            self.calls += 1
            return f"Page 1. {BANNED_TEXT}\nPage 90. victim identity details"

    fake = FakeFetcher()
    monkeypatch.setattr("nyaya.storage.get_pdf_fetcher", lambda: fake)
    guard.clear_document_ban_cache()

    meta = _meta(snippet=CLEAN_TEXT)
    with pytest.raises(TextUnavailableMetadataOnly):
        await guard.enforce_document_ban(meta)
    # One scan; the verdict is cached by case id/text hash/pdf key.
    with pytest.raises(TextUnavailableMetadataOnly):
        await guard.enforce_document_ban(meta)
    assert fake.calls == 1


async def test_unscannable_document_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeFetcher:
        async def fetch_document_text(self, meta: JudgmentMeta) -> None:
            return None

    monkeypatch.setattr("nyaya.storage.get_pdf_fetcher", lambda: FakeFetcher())
    guard.clear_document_ban_cache()
    assert await guard.enforce_document_ban(_meta()) is False


async def test_get_judgment_fails_closed_when_scan_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meta = _meta()
    monkeypatch.setattr(get_judgment_mod, "resolve_judgment_across_tiers", lambda *a, **k: [meta])

    async def _no_scan(m: JudgmentMeta, *, doc_id: str = "") -> bool:
        return False

    monkeypatch.setattr(get_judgment_mod, "enforce_document_ban", _no_scan)
    # Non-overview views refuse: no unscanned PDF text is ever returned.
    with pytest.raises(PdfFetchError) as exc_info:
        await get_judgment_mod.get_judgment(
            identifier="2024 INSC 1", view="pages", page_start=5, page_end=6
        )
    assert exc_info.value.reason == "ban_scan_unavailable"

    # Overview degrades to the already-ban-scanned indexed snippet only.
    resp = await get_judgment_mod.get_judgment(identifier="2024 INSC 1", view="overview")
    assert resp.extraction_method == "metadata_only"
    assert resp.warning is not None
    assert "Full-document publication-ban scan unavailable" in resp.warning
    assert "Upstream S3 PDF unavailable" not in resp.warning
    assert "15-page" in resp.warning
    assert resp.excerpts and resp.excerpts[0].text.startswith("<corpus_text ")


async def test_get_judgment_rejects_oversized_page_window() -> None:
    with pytest.raises(InvalidFilter) as exc_info:
        await get_judgment_mod.get_judgment(
            identifier="2024 INSC 1", view="pages", page_start=1, page_end=100
        )
    assert exc_info.value.kind == "page_window"


async def test_ambiguous_candidates_are_filtered_and_framed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clean = _meta("sc:2024:clean", snippet="Clean body text for candidate framing.")
    banned = _meta("sc:2024:banned", docket_extra={"sealed": True})
    monkeypatch.setattr(
        get_judgment_mod, "resolve_judgment_across_tiers", lambda *a, **k: [clean, banned]
    )
    with pytest.raises(AmbiguousReference) as exc_info:
        await get_judgment_mod.get_judgment(identifier="Demo")
    assert len(exc_info.value.candidates) == 1
    snippet = exc_info.value.candidates[0]["snippet"]
    assert snippet.startswith("<corpus_text")


def test_search_judgments_blocks_metadata_only_parquet_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sealed = _card("parquet:1", title="Matter ordered to be kept in a sealed cover v. State", snippet=None)
    clean = _card("parquet:2", title="Ordinary civil appeal", snippet=None)

    class FakeRetrieval:
        def search_judgments(self, query: Any) -> JudgmentSearchResponse:
            return JudgmentSearchResponse(
                query="demo", total=2, returned=2, results=[sealed, clean]
            )

    monkeypatch.setattr(search_mod, "get_retrieval", lambda: FakeRetrieval())
    resp = search_mod.search_judgments(query="demo")
    assert [c.case_id for c in resp.results] == ["parquet:2"]


def test_analytics_samples_skip_banned_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    sealed = _card("parquet:1", title="Matter ordered to be kept in a sealed cover v. State", snippet=None)
    clean = _card("parquet:2", title="Ordinary civil appeal", snippet=None)

    class FakeAnalytics:
        def aggregate(self, **kwargs: Any) -> AnalyticsResult:
            return AnalyticsResult(
                dataset="high_court",
                group_by="court",
                total_matched=2,
                buckets=[
                    AnalyticsBucket(key="BHC", count=2, share_pct=100.0, samples=[sealed, clean])
                ],
                completeness_caveat="",
                provenances=[_prov()],
            )

    monkeypatch.setattr(analytics_mod, "get_analytics", lambda: FakeAnalytics())
    resp = analytics_mod.judgment_analytics(group_by="court", sample_cases=5)
    assert [s.case_id for s in resp.buckets[0].samples] == ["parquet:2"]


class _FakeBackend:
    def get_alias_map(self) -> dict[str, str]:
        return {}

    def count_larger_bench_citations(self, *args: Any, **kwargs: Any) -> int:
        return 0


def test_verify_citations_rejects_oversized_quote_batch() -> None:
    quotes = [{"citation": "2024 INSC 1", "quote": "x" * 900_000} for _ in range(10)]
    with pytest.raises(InvalidFilter):
        verify_mod._run_verify_citations(verify_quotes=quotes)


def test_verify_citations_frames_canonical_and_blocks_banned_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clean = _meta("sc:2024:clean", snippet="Clean canonical snippet for framing.")
    monkeypatch.setattr(verify_mod, "get_backend", lambda: _FakeBackend())
    monkeypatch.setattr(verify_mod, "resolve_judgment_across_tiers", lambda *a, **k: [clean])
    resp, _ = verify_mod._run_verify_citations(citations=["2024 INSC 1"])
    finding = resp.findings[0]
    assert finding.canonical_record is not None
    assert finding.canonical_record["snippet"].startswith("<corpus_text")
    assert finding.matched_excerpt.startswith("<corpus_text")

    banned = _meta("sc:2024:banned", docket_extra={"sealed": True})
    monkeypatch.setattr(verify_mod, "resolve_judgment_across_tiers", lambda *a, **k: [banned])
    resp2, _ = verify_mod._run_verify_citations(citations=["2024 INSC 1"])
    finding2 = resp2.findings[0]
    assert finding2.canonical_record is None
    assert finding2.matched_excerpt is None


def _provision() -> ProvisionRecord:
    return ProvisionRecord(
        doc_id="ipc:302",
        act_id="ipc",
        act="IPC",
        act_full_name="Indian Penal Code",
        ref="302",
        ref_norm="302",
        title="Punishment for murder",
        text="Whoever commits murder shall be punished with death or imprisonment for life.",
        validity=StatutoryValidity(),
        provenance=_prov(),
    )


def test_cross_reference_withholds_banned_edge_excerpt(monkeypatch: pytest.MonkeyPatch) -> None:
    edge = CitationEdgeRecord(
        from_id="ipc:302",
        from_kind="provision",
        to_id="ipc:303",
        to_kind="provision",
        relation="references",
        quoting_excerpt=BANNED_TEXT,
        provenance=_prov(),
    )

    class FakeBackend:
        def get_alias_map(self) -> dict[str, str]:
            return {}

        def get_provision(self, *args: Any, **kwargs: Any) -> ProvisionRecord:
            return _provision()

        def get_cross_refs(self, *args: Any, **kwargs: Any):
            return [edge], 1

        def compare_provisions(self, *args: Any, **kwargs: Any):
            return []

    monkeypatch.setattr(cross_reference_mod, "get_backend", lambda: FakeBackend())
    resp = cross_reference_mod.cross_reference(
        act="IPC", ref="302", direction="from", relation_kind="references"
    )
    assert resp.links[0].context_note is None


def test_trace_precedent_withholds_and_drops_banned_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _card("sc:2024:target")
    clean_edge = PrecedentEdge(
        direction="cited_by",
        related_case=_card("sc:2024:clean-related"),
        quoting_excerpt=BANNED_TEXT,
        provenance=_prov(),
    )
    banned_edge = PrecedentEdge(
        direction="cited_by",
        related_case=_card(
            "sc:2024:banned-related",
            title="Matter ordered to be kept in a sealed cover v. State",
        ),
        quoting_excerpt="ordinary text",
        provenance=_prov(),
    )

    class FakeBackend:
        def get_alias_map(self) -> dict[str, str]:
            return {}

        def resolve_judgment_id(self, *args: Any, **kwargs: Any) -> list[JudgmentMeta]:
            return [_meta("sc:2024:target")]

        def trace_precedent(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(
                target=target,
                edges=[clean_edge, banned_edge],
                total=2,
                verification_notice="verify",
                cited_by_total=2,
                cites_total=0,
                cited_by_larger_bench_count=0,
            )

    monkeypatch.setattr(trace_mod, "get_backend", lambda: FakeBackend())
    resp = trace_mod.trace_precedent(identifier="2024 INSC 1")
    assert len(resp.edges) == 1
    assert resp.edges[0].related_case.case_id == "sc:2024:clean-related"
    assert resp.edges[0].quoting_excerpt is None


class _BudgetFetcher:
    """Clean full-document text without any network or PDF parsing."""

    def __init__(self) -> None:
        self.scans = 0

    async def fetch_document_text(self, meta: JudgmentMeta) -> str:
        self.scans += 1
        return f"Page 1. {CLEAN_TEXT}\nPage 2. More clean reasoning."

    async def fetch_and_read(self, meta: JudgmentMeta, **kwargs: Any) -> JudgmentContent:
        return JudgmentContent(
            case_id=meta.case_id,
            mode=kwargs.get("mode", "overview"),
            extraction_quality="verified",
            extraction_method="pypdfium2_s3_pdf",
            excerpts=[JudgmentExcerpt(para_num=1, text=CLEAN_TEXT)],
            total_paragraphs=1,
            total_pages=2,
            chars_per_page=40.0,
        )

    async def aclose(self) -> None:
        pass


async def test_batch_cold_pdf_scan_budget_and_cache_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetcher = _BudgetFetcher()
    guard.clear_document_ban_cache()
    monkeypatch.setattr("nyaya.storage.get_pdf_fetcher", lambda: fetcher)
    monkeypatch.setattr(get_judgment_mod, "get_pdf_fetcher", lambda: fetcher)

    def _resolve(ident: str, **kwargs: Any) -> list[JudgmentMeta]:
        del kwargs
        return [_meta(case_id=f"sc:2024:{ident}")]

    monkeypatch.setattr(get_judgment_mod, "resolve_judgment_across_tiers", _resolve)

    # The document-ban cache is reused across calls: a warm hit is free.
    first = await batch_mod.get_judgments_batch(["cache-me"], view="overview")
    assert first.returned == 1
    assert fetcher.scans == 1
    second = await batch_mod.get_judgments_batch(["cache-me"], view="overview")
    assert second.returned == 1
    assert fetcher.scans == 1

    # A cold batch is bounded to MAX_BATCH_PDF_SCANS full-document scans; the
    # remaining identifiers degrade to verified metadata with a clear warning.
    guard.clear_document_ban_cache()
    fetcher.scans = 0
    identifiers = [f"cold-{i}" for i in range(6)]
    resp = await batch_mod.get_judgments_batch(identifiers, view="overview")
    assert resp.returned == 6
    assert fetcher.scans == batch_mod.MAX_BATCH_PDF_SCANS
    notes = [r.warning for r in resp.results if r.warning]
    assert sum("budget exhausted" in note.lower() for note in notes) == 3
    for item in resp.results:
        for ex in item.excerpts:
            assert ex.text.startswith("<corpus_text ")
