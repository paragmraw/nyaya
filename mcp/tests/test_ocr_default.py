"""Hermetic tests for Task 2.2: bounded OCR by default, cache isolation, and get_judgment propagation."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from nyaya import storage
from nyaya.exceptions import TextUnavailableMetadataOnly
from nyaya.models import JudgmentMeta, SourceProvenance
from nyaya.storage.memory_backend import InMemoryCorpusBackend
from nyaya.storage.pdf_fetcher import (
    MAX_OCR_PAGES_PER_REQUEST,
    DirectS3PdfFetcher,
    _extract_pdf_sync,
)
from nyaya.tools.get_judgment import get_judgment
from tests.fixtures.mini_corpus.builder import make_minimal_pdf


def _sc_meta(
    case_id: str = "sc:1995:scanned_case",
    key: str = "data/pdf/year=1995/english/scanned_case.pdf",
) -> JudgmentMeta:
    return JudgmentMeta(
        case_id=case_id,
        court_tier="supreme_court",
        court_code="SCI",
        court_name="Supreme Court of India",
        title="State of Maharashtra v. Scanned Appellant",
        decision_date=date(1995, 5, 10),
        year=1995,
        pdf_s3_bucket="indian-supreme-court-judgments",
        pdf_s3_key=key,
        provenance=SourceProvenance(
            source_id="dattam-sc",
            source_name="Dattam SC",
            source_url="https://indian-supreme-court-judgments.s3.ap-south-1.amazonaws.com",
            license_spdx="CC-BY-4.0",
            commercial_safe=True,
            terms_status="cleared",
            as_of=date(2026, 11, 22),
        ),
    )


class _RecordingOcrEngine:
    def __init__(self, *, name: str = "tesseract", text_fn: Any = None) -> None:
        self.name = name
        self.calls: int = 0
        self._text_fn = text_fn or (
            lambda n: (
                f"{n}. This pre-2010 scanned judgment paragraph {n} discusses constitutional "
                "validity and statutory interpretation under Article 14 of the Constitution."
            )
        )

    def is_available(self) -> bool:
        return True

    def extract_text(self, image_bytes: bytes, *, lang: str = "eng") -> str:
        del image_bytes, lang
        self.calls += 1
        return str(self._text_fn(self.calls))


def test_max_ocr_pages_constant_and_bounded_extract_sync() -> None:
    assert MAX_OCR_PAGES_PER_REQUEST == 15

    # 22-page scanned PDF (> MAX_OCR_PAGES_PER_REQUEST)
    blank_22 = make_minimal_pdf([""] * 22)
    engine = _RecordingOcrEngine(name="tesseract")

    res = _extract_pdf_sync(blank_22, enable_ocr=True, ocr_engine=engine)
    assert engine.calls == 15
    assert res["total_pages"] == 22
    assert res["used_ocr"] is True
    assert res["ocr_engine_name"] == "tesseract"
    assert res["ocr_truncated"] is True
    assert res["extraction_quality"] == "truncated"
    assert res["page_numbers"] == list(range(1, 11)) + list(range(18, 23))
    assert res["warning"] is not None
    assert "15" in res["warning"]
    assert "page_start" in res["warning"] and "page_end" in res["warning"]


def test_extract_pdf_sync_unbounded_under_15_and_explicit_page_slice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blank_22 = make_minimal_pdf([""] * 22)
    engine = _RecordingOcrEngine(name="rapidocr")
    monkeypatch.setattr("nyaya.storage.pdf_fetcher.get_default_ocr_engine", lambda: engine)

    # Explicit middle slice of 5 pages (11..15) via default engine selector
    res_slice = _extract_pdf_sync(blank_22, page_start=11, page_end=15, enable_ocr=True)
    assert engine.calls == 5
    assert res_slice["used_ocr"] is True
    assert res_slice["ocr_engine_name"] == "rapidocr"
    assert res_slice["ocr_truncated"] is False
    assert res_slice["warning"] is None
    assert res_slice["extraction_quality"] == "verified"
    assert res_slice["page_numbers"] == [11, 12, 13, 14, 15]

    # Small <= 15-page scanned PDF needs no truncation
    blank_4 = make_minimal_pdf([""] * 4)
    engine2 = _RecordingOcrEngine(name="tesseract")
    res_small = _extract_pdf_sync(blank_4, enable_ocr=True, ocr_engine=engine2)
    assert engine2.calls == 4
    assert res_small["ocr_truncated"] is False
    assert res_small["warning"] is None
    assert res_small["extraction_quality"] == "verified"


@pytest.mark.parametrize(
    ("engine_name", "expected_method"),
    [
        ("tesseract", "tesseract_ocr"),
        ("rapidocr", "rapidocr_ocr"),
        ("custom_unknown_ocr", "tesseract_ocr"),
    ],
)
async def test_fetch_and_read_maps_ocr_engine_to_extraction_method_and_warns(
    tmp_path: Path,
    engine_name: str,
    expected_method: str,
) -> None:
    blank_18 = make_minimal_pdf([""] * 18)
    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, content=blank_18)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    engine = _RecordingOcrEngine(name=engine_name)
    fetcher = DirectS3PdfFetcher(
        cache_dir=tmp_path / f"cache_{engine_name}",
        client=client,
        enable_ocr=True,
        ocr_engine=engine,
    )
    try:
        res1 = await fetcher.fetch_and_read(_sc_meta(), mode="overview")
        assert res1.extraction_method == expected_method
        assert res1.extraction_quality == "truncated"
        assert res1.warning is not None
        assert "15" in res1.warning
        assert "page_start" in res1.warning
        assert engine.calls == 15
        assert http_calls == 1

        # Repeated read of same full view hits zstd LRU cache (zero HTTP, zero OCR CPU)
        res2 = await fetcher.fetch_and_read(_sc_meta(), mode="paragraphs", para_start=1, para_end=5)
        assert res2.extraction_method == expected_method
        assert res2.warning == res1.warning
        assert engine.calls == 15
        assert http_calls == 1

        # Explicit page_start/page_end middle slice (pages 11..14) is NOT served from truncated cache
        res_mid = await fetcher.fetch_and_read(
            _sc_meta(), mode="pages", page_start=11, page_end=14
        )
        assert res_mid.extraction_method == expected_method
        assert res_mid.extraction_quality == "verified"
        assert res_mid.warning is None
        assert [ex.page_num for ex in res_mid.excerpts] == [11, 12, 13, 14]
        assert engine.calls == 19  # 15 + 4
        assert http_calls == 2

        # Repeated read of that exact slice hits slice cache (zero HTTP, zero OCR CPU)
        res_mid_cached = await fetcher.fetch_and_read(
            _sc_meta(), mode="pages", page_start=11, page_end=14
        )
        assert res_mid_cached.excerpts == res_mid.excerpts
        assert engine.calls == 19
        assert http_calls == 2
    finally:
        await fetcher.aclose()


async def test_cache_key_isolates_enable_ocr_false_from_true(tmp_path: Path) -> None:
    blank_3 = make_minimal_pdf([""] * 3)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=blank_3)),
        follow_redirects=False,
    )
    shared_cache = tmp_path / "shared_cache"
    fetcher_off = DirectS3PdfFetcher(cache_dir=shared_cache, client=client, enable_ocr=False)
    engine = _RecordingOcrEngine(name="tesseract")
    fetcher_on = DirectS3PdfFetcher(
        cache_dir=shared_cache,
        client=client,
        enable_ocr=True,
        ocr_engine=engine,
    )
    try:
        res_off = await fetcher_off.fetch_and_read(_sc_meta(), mode="overview")
        assert res_off.extraction_quality == "scanned_image_only"

        # Switching to enable_ocr=True on the same cache_dir must NEVER serve scanned_image_only
        res_on = await fetcher_on.fetch_and_read(_sc_meta(), mode="overview")
        assert res_on.extraction_quality == "verified"
        assert res_on.extraction_method == "tesseract_ocr"
        assert engine.calls == 3
        assert len(res_on.excerpts) >= 1
    finally:
        await fetcher_off.aclose()
        await fetcher_on.aclose()


async def test_get_judgment_propagates_ocr_method_warning_and_updated_hint(
    tmp_path: Path,
) -> None:
    backend = InMemoryCorpusBackend()
    meta = _sc_meta()
    backend.judgments[meta.case_id] = meta
    storage.set_backend(backend)

    blank_20 = make_minimal_pdf([""] * 20)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=blank_20)),
        follow_redirects=False,
    )

    try:
        # 1. OCR disabled -> TextUnavailableMetadataOnly with NYAYA_ENABLE_OCR / tesseract hint
        fetcher_off = DirectS3PdfFetcher(
            cache_dir=tmp_path / "gj_off",
            client=client,
            enable_ocr=False,
        )
        storage.set_pdf_fetcher(fetcher_off)
        with pytest.raises(TextUnavailableMetadataOnly) as exc_info:
            await get_judgment(identifier=meta.case_id, view="overview")
        assert exc_info.value.hint is not None
        assert "NYAYA_ENABLE_OCR=true" in exc_info.value.hint
        assert "tesseract" in exc_info.value.hint.lower()

        # 2. OCR enabled with RapidOCR on >15 pages -> rapidocr_ocr + warning preserved
        rapid_engine = _RecordingOcrEngine(name="rapidocr")
        fetcher_rapid = DirectS3PdfFetcher(
            cache_dir=tmp_path / "gj_rapid",
            client=client,
            enable_ocr=True,
            ocr_engine=rapid_engine,
        )
        storage.set_pdf_fetcher(fetcher_rapid)
        resp = await get_judgment(identifier=meta.case_id, view="overview")
        # F1/F6: a sampled OCR pass cannot authorise a full-document ban
        # verdict, so the overview fails closed to metadata-only.
        assert resp.extraction_method == "metadata_only"
        assert resp.warning is not None
        assert "ban" in resp.warning.lower() or "full-document" in resp.warning.lower()
        assert "Upstream S3 PDF unavailable" not in resp.warning
        assert "15-page" in resp.warning
        assert resp.excerpts and resp.excerpts[0].text.startswith("<corpus_text ")

        # Non-overview view fails closed with accurate ban_scan_unavailable messaging
        from nyaya.exceptions import PdfFetchError

        with pytest.raises(PdfFetchError) as exc_ban:
            await get_judgment(
                identifier=meta.case_id, view="pages", page_start=1, page_end=5
            )
        assert exc_ban.value.reason == "ban_scan_unavailable"
        assert "15-page" in exc_ban.value.message
        assert "publication-ban" in exc_ban.value.message
        assert exc_ban.value.hint is not None and "15-page" in exc_ban.value.hint

        # 3. Scanned PDF <= 15 pages covers every page for ban scan and returns OCR text
        blank_5 = make_minimal_pdf([""] * 5)
        client_small = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, content=blank_5)),
            follow_redirects=False,
        )
        small_meta = _sc_meta(
            case_id="sc:1995:scanned_small",
            key="data/pdf/year=1995/english/scanned_small.pdf",
        )
        backend.judgments[small_meta.case_id] = small_meta
        small_engine = _RecordingOcrEngine(name="rapidocr")
        fetcher_small = DirectS3PdfFetcher(
            cache_dir=tmp_path / "gj_small_ocr",
            client=client_small,
            enable_ocr=True,
            ocr_engine=small_engine,
        )
        storage.set_pdf_fetcher(fetcher_small)
        resp_small = await get_judgment(identifier=small_meta.case_id, view="overview")
        assert resp_small.extraction_method == "rapidocr_ocr"
        assert resp_small.excerpts and resp_small.excerpts[0].text.startswith("<corpus_text ")
        assert small_engine.calls == 5
    finally:
        await storage.aclose_all()
