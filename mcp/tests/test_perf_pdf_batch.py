"""TDD tests for PDF cleaning deduplication, overview fast-path, and bounded batch concurrency."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
from datetime import date
from pathlib import Path

import httpx
import pytest

from nyaya.exceptions import AmbiguousReference, NotFound, PdfFetchError
from nyaya.models import JudgmentCard, JudgmentMeta, JudgmentViewResponse, SourceProvenance
from nyaya.storage import pdf_fetcher
from nyaya.storage.pdf_fetcher import (
    OVERVIEW_HEAD_PAGES,
    OVERVIEW_SLICE_THRESHOLD_PAGES,
    OVERVIEW_TAIL_PAGES,
    DirectS3PdfFetcher,
    _extract_pdf_sync,
    _split_paragraphs,
)
from nyaya.tools.get_judgments_batch import get_judgments_batch
from tests.fixtures.mini_corpus.builder import make_minimal_pdf

pytestmark = pytest.mark.slow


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
    case_id: str = "sc:2024:huge_case",
    key: str = "data/pdf/year=2024/english/huge_case.pdf",
) -> JudgmentMeta:
    return JudgmentMeta(
        case_id=case_id,
        court_tier="supreme_court",
        court_code="SCI",
        court_name="Supreme Court of India",
        title="Appellant v. Union of India",
        decision_date=date(2024, 5, 1),
        year=2024,
        pdf_s3_bucket="indian-supreme-court-judgments",
        pdf_s3_key=key,
        provenance=_prov(),
    )


def _view_resp(case_id: str) -> JudgmentViewResponse:
    prov = _prov()
    return JudgmentViewResponse(
        card=JudgmentCard(
            case_id=case_id,
            title=f"Case {case_id}",
            court="Supreme Court of India",
            court_tier="supreme_court",
            provenance=prov,
        ),
        view="overview",
        provenance=prov,
    )


def test_split_paragraphs_already_cleaned_skips_recleaning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    real_clean = pdf_fetcher._clean_pdf_text

    def spy_clean(text: str) -> str:
        nonlocal calls
        calls += 1
        return real_clean(text)

    monkeypatch.setattr(pdf_fetcher, "_clean_pdf_text", spy_clean)

    pages = [
        "1. First legal paragraph with enough content.",
        "2. Second legal paragraph with enough content.",
    ]
    paras_skip = _split_paragraphs(pages, already_cleaned=True)
    assert calls == 0
    assert len(paras_skip) == 2

    paras_default = _split_paragraphs(pages)
    assert calls == 2
    assert paras_default == paras_skip


def test_extract_pdf_sync_cleans_each_page_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    real_clean = pdf_fetcher._clean_pdf_text

    def spy_clean(text: str) -> str:
        nonlocal calls
        calls += 1
        return real_clean(text)

    monkeypatch.setattr(pdf_fetcher, "_clean_pdf_text", spy_clean)

    pages = [
        f"{i}. Substantive constitutional reasoning on page {i} exceeding fifty characters easily."
        for i in range(1, 6)
    ]
    pdf_bytes = make_minimal_pdf(pages)
    res = _extract_pdf_sync(pdf_bytes)

    assert res["extraction_quality"] == "verified"
    assert len(res["pages"]) == 5
    assert len(res["paragraphs"]) == 5
    assert calls == 5


def test_overview_constants_and_effective_cache_key() -> None:
    assert OVERVIEW_SLICE_THRESHOLD_PAGES == 80
    assert OVERVIEW_HEAD_PAGES == 25
    assert OVERVIEW_TAIL_PAGES == 15

    full_default = DirectS3PdfFetcher._effective_cache_key(
        "base123",
        enable_ocr=False,
        ocr_engine_hint="default",
        page_start=None,
        page_end=None,
    )
    full_false = DirectS3PdfFetcher._effective_cache_key(
        "base123",
        enable_ocr=False,
        ocr_engine_hint="default",
        page_start=None,
        page_end=None,
        overview_only=False,
    )
    assert full_default == full_false

    ov_true = DirectS3PdfFetcher._effective_cache_key(
        "base123",
        enable_ocr=False,
        ocr_engine_hint="default",
        page_start=None,
        page_end=None,
        overview_only=True,
    )
    expected_ov = hashlib.sha256(
        b"base123:ocr=0:eng=default:ps=None:pe=None:ov=1"
    ).hexdigest()
    assert ov_true == expected_ov
    assert ov_true != full_default


def test_extract_pdf_sync_overview_fast_path_slices_only_head_and_tail() -> None:
    pages_90 = [
        f"{i}. Substantive legal reasoning on page {i} exceeding fifty characters for verification."
        for i in range(1, 91)
    ]
    pdf_90 = make_minimal_pdf(pages_90)

    res_ov = _extract_pdf_sync(pdf_90, overview_only=True)
    assert res_ov["overview_sliced"] is True
    assert res_ov["total_pages"] == 90
    assert res_ov["extraction_quality"] == "verified"
    assert res_ov["page_numbers"] == list(range(1, 26)) + list(range(76, 91))
    assert len(res_ov["pages"]) == 40
    joined = "\n".join(res_ov["paragraphs"])
    assert "page 1 " in joined
    assert "page 25 " in joined
    assert "page 76 " in joined
    assert "page 90 " in joined
    assert "page 45 " not in joined

    res_full = _extract_pdf_sync(pdf_90, overview_only=False)
    assert res_full["overview_sliced"] is False
    assert len(res_full["page_numbers"]) == 90

    res_slice = _extract_pdf_sync(pdf_90, page_start=30, page_end=32, overview_only=True)
    assert res_slice["overview_sliced"] is False
    assert res_slice["page_numbers"] == [30, 31, 32]

    pages_80 = pages_90[:80]
    pdf_80 = make_minimal_pdf(pages_80)
    res_80 = _extract_pdf_sync(pdf_80, overview_only=True)
    assert res_80["overview_sliced"] is False
    assert len(res_80["page_numbers"]) == 80


async def test_fetch_and_read_overview_cache_isolation_and_reuse(tmp_path: Path) -> None:
    pages_90 = [
        f"{i}. Constitutional judgment paragraph on page {i} with enough characters to pass threshold."
        for i in range(1, 91)
    ]
    pdf_90 = make_minimal_pdf(pages_90)
    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, content=pdf_90)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetcher = DirectS3PdfFetcher(cache_dir=tmp_path / "ov_cache", client=client)
    meta = _meta()
    base_key = hashlib.sha256(f"{meta.pdf_s3_bucket}/{meta.pdf_s3_key}".encode()).hexdigest()
    full_key = fetcher._effective_cache_key(
        base_key,
        enable_ocr=False,
        ocr_engine_hint="default",
        page_start=None,
        page_end=None,
        overview_only=False,
    )
    ov_key = fetcher._effective_cache_key(
        base_key,
        enable_ocr=False,
        ocr_engine_hint="default",
        page_start=None,
        page_end=None,
        overview_only=True,
    )
    try:
        # 1. Huge PDF overview caches ONLY under overview_cache_key, sets has_more=True
        res_ov = await fetcher.fetch_and_read(meta, mode="overview")
        assert http_calls == 1
        assert res_ov.total_pages == 90
        assert res_ov.total_paragraphs is None
        assert res_ov.has_more is True
        assert res_ov.extraction_quality == "verified"
        assert any(ex.para_num is None for ex in res_ov.excerpts)
        assert fetcher.cache.get(ov_key) is not None
        assert fetcher.cache.get(full_key) is None

        # 2. Repeat overview hits overview_cache_key (zero HTTP calls)
        res_ov2 = await fetcher.fetch_and_read(meta, mode="overview")
        assert http_calls == 1
        assert res_ov2.has_more is True
        assert res_ov2.excerpts == res_ov.excerpts

        # 3. Full paragraphs mode misses overview cache, extracts full PDF, caches under full_key
        res_paras = await fetcher.fetch_and_read(meta, mode="paragraphs", para_start=40, para_end=45)
        assert http_calls == 2
        assert res_paras.total_paragraphs == 90
        assert fetcher.cache.get(full_key) is not None

        # 4. Subsequent overview reuses full_cache_key (zero HTTP calls)
        res_ov3 = await fetcher.fetch_and_read(meta, mode="overview")
        assert http_calls == 2
        assert res_ov3.total_paragraphs == 90
    finally:
        await fetcher.aclose()


async def test_fetch_and_read_small_pdf_overview_populates_full_cache(tmp_path: Path) -> None:
    pages_10 = [
        f"{i}. Short judgment paragraph on page {i} with enough characters to pass threshold."
        for i in range(1, 11)
    ]
    pdf_10 = make_minimal_pdf(pages_10)
    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, content=pdf_10)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetcher = DirectS3PdfFetcher(cache_dir=tmp_path / "small_cache", client=client)
    meta = _meta(case_id="sc:2024:small_case", key="data/pdf/year=2024/english/small_case.pdf")
    base_key = hashlib.sha256(f"{meta.pdf_s3_bucket}/{meta.pdf_s3_key}".encode()).hexdigest()
    full_key = fetcher._effective_cache_key(
        base_key,
        enable_ocr=False,
        ocr_engine_hint="default",
        page_start=None,
        page_end=None,
        overview_only=False,
    )
    ov_key = fetcher._effective_cache_key(
        base_key,
        enable_ocr=False,
        ocr_engine_hint="default",
        page_start=None,
        page_end=None,
        overview_only=True,
    )
    try:
        res_ov = await fetcher.fetch_and_read(meta, mode="overview")
        assert http_calls == 1
        assert res_ov.total_pages == 10
        assert res_ov.has_more is False
        assert fetcher.cache.get(full_key) is not None
        assert fetcher.cache.get(ov_key) is None

        # Subsequent paragraphs mode hits full_cache_key directly
        res_paras = await fetcher.fetch_and_read(meta, mode="paragraphs", para_start=1, para_end=10)
        assert http_calls == 1
        assert res_paras.total_paragraphs == 10
    finally:
        await fetcher.aclose()


def test_overview_fast_path_preserves_1200_page_truncation_and_scanned_check() -> None:
    blank_90 = make_minimal_pdf([""] * 90)
    res_scan = _extract_pdf_sync(blank_90, overview_only=True, enable_ocr=False)
    assert res_scan["extraction_quality"] == "scanned_image_only"
    assert res_scan["overview_sliced"] is True

    blank_1201 = make_minimal_pdf([""] * 1201)
    with pytest.raises(PdfFetchError) as exc_info:
        _extract_pdf_sync(blank_1201, overview_only=True, enforce_page_cap=True)
    assert exc_info.value.reason == "size_limit"

    pages_1205 = [
        f"{i}. Long judgment page {i} with sufficient characters to clear per-page threshold."
        for i in range(1, 1206)
    ]
    pdf_1205 = make_minimal_pdf(pages_1205)
    res_trunc = _extract_pdf_sync(pdf_1205, overview_only=True, enforce_page_cap=False)
    assert res_trunc["overview_sliced"] is False
    assert res_trunc["extraction_quality"] == "truncated"
    assert len(res_trunc["page_numbers"]) == 70


async def test_get_judgments_batch_bounded_concurrency_and_exact_ordering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_flight = 0
    max_in_flight = 0
    delays: dict[str, float] = {
        "ok-1": 0.06,
        "ok-2": 0.04,
        "nf-1": 0.05,
        "amb-1": 0.03,
        "err-1": 0.02,
        "ok-3": 0.01,
        "nf-2": 0.01,
        "amb-2": 0.01,
        "err-2": 0.01,
    }

    async def fake_get_judgment(
        *,
        identifier: str,
        view: str = "overview",
        commercial_safe_only: bool = False,
    ) -> JudgmentViewResponse:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(delays.get(identifier, 0.01))
            if identifier.startswith("nf-"):
                raise NotFound(f"Missing {identifier}", kind="judgment")
            if identifier.startswith("amb-"):
                raise AmbiguousReference(
                    f"Ambiguous {identifier}",
                    candidates=[{"case_id": f"{identifier}:a"}],
                )
            if identifier.startswith("err-"):
                raise PdfFetchError(f"Fetch failed for {identifier}", reason="http_error")
            return _view_resp(identifier)
        finally:
            in_flight -= 1

    batch_mod = importlib.import_module("nyaya.tools.get_judgments_batch")
    monkeypatch.setattr(batch_mod, "get_judgment", fake_get_judgment)

    identifiers = [
        "ok-1",
        "   ",
        "nf-1",
        "ok-2",
        "amb-1",
        "err-1",
        "ok-3",
        "nf-2",
        "amb-2",
        "err-2",
    ]
    resp = await get_judgments_batch(identifiers, view="overview")

    assert 2 <= max_in_flight <= 4
    assert resp.total_requested == 10
    assert resp.returned == 3
    assert [r.card.case_id for r in resp.results] == ["ok-1", "ok-2", "ok-3"]
    assert resp.not_found == ["nf-1", "nf-2"]
    assert [a["identifier"] for a in resp.ambiguous] == ["amb-1", "amb-2"]
    assert [e["identifier"] for e in resp.errors] == ["   ", "err-1", "err-2"]
    assert resp.errors[0]["code"] == "invalid_filter"
    assert resp.errors[1]["code"] == "pdf_fetch_error"
    assert resp.errors[2]["code"] == "pdf_fetch_error"


async def test_fetch_and_read_singleflight_dedup_concurrent_downloads(tmp_path: Path) -> None:
    pages_12 = [
        f"{i}. Concurrent singleflight paragraph on page {i} with enough characters."
        for i in range(1, 13)
    ]
    pdf_12 = make_minimal_pdf(pages_12)
    http_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(200, content=pdf_12)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetcher = DirectS3PdfFetcher(cache_dir=tmp_path / "sf_cache", client=client)
    meta = _meta(case_id="sc:2024:sf_case", key="data/pdf/year=2024/english/sf_case.pdf")
    try:
        res_list = await asyncio.gather(
            *(fetcher.fetch_and_read(meta, mode="search_within", query="singleflight") for _ in range(4))
        )
        assert len(res_list) == 4
        assert http_calls == 1
        assert all(r.total_pages == 12 for r in res_list)
    finally:
        await fetcher.aclose()


async def test_fetch_and_read_overview_ocr_truncated_does_not_poison_full_cache(
    tmp_path: Path,
) -> None:
    blank_90 = make_minimal_pdf([""] * 90)
    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, content=blank_90)

    class _OcrStub:
        name = "tesseract"

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def extract_text(self, image_bytes: bytes, *, lang: str = "eng") -> str:
            del image_bytes, lang
            self.calls += 1
            return (
                f"{self.calls}. Scanned OCR paragraph {self.calls} discussing Article 21 "
                "constitutional protection and procedural fairness in India."
            )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    ocr = _OcrStub()
    fetcher = DirectS3PdfFetcher(
        cache_dir=tmp_path / "ocr_iso_cache",
        client=client,
        enable_ocr=True,
        ocr_engine=ocr,
    )
    meta = _meta(case_id="sc:1990:ocr_90", key="data/pdf/year=1990/english/ocr_90.pdf")
    base_key = hashlib.sha256(f"{meta.pdf_s3_bucket}/{meta.pdf_s3_key}".encode()).hexdigest()
    full_key = fetcher._effective_cache_key(
        base_key,
        enable_ocr=True,
        ocr_engine_hint="tesseract",
        page_start=None,
        page_end=None,
        overview_only=False,
    )
    ov_key = fetcher._effective_cache_key(
        base_key,
        enable_ocr=True,
        ocr_engine_hint="tesseract",
        page_start=None,
        page_end=None,
        overview_only=True,
    )
    try:
        res_ov = await fetcher.fetch_and_read(meta, mode="overview")
        assert res_ov.extraction_quality == "truncated"
        assert res_ov.warning is not None and "of 90 pages)" in res_ov.warning
        assert fetcher.cache.get(ov_key) is not None
        assert fetcher.cache.get(full_key) is None

        # Subsequent explicit page slice is NOT served from truncated cache
        res_mid = await fetcher.fetch_and_read(meta, mode="pages", page_start=11, page_end=12)
        assert res_mid.extraction_quality == "verified"
        assert http_calls == 2
    finally:
        await fetcher.aclose()
