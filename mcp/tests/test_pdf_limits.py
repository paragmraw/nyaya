"""PDF read-path limits: page windows, 1200-page cap, cache bounds, admission slots."""

from __future__ import annotations

import asyncio
import threading
from datetime import date
from pathlib import Path

import httpx
import pytest

from nyaya.exceptions import PdfFetchError, TextUnavailableMetadataOnly
from nyaya.models import JudgmentMeta, SourceProvenance
from nyaya.storage import pdf_fetcher
from nyaya.storage.pdf_fetcher import (
    MAX_OCR_PAGES_PER_REQUEST,
    MAX_PAGE_WINDOW,
    MAX_PDF_PAGES,
    DirectS3PdfFetcher,
    _DiskZstdLru,
    _extract_pdf_sync,
)
from tests.fixtures.mini_corpus.builder import make_minimal_pdf


def _meta(key: str = "data/pdf/year=1973/english/kesavananda.pdf") -> JudgmentMeta:
    return JudgmentMeta(
        case_id="sc:1973:kesavananda",
        court_tier="supreme_court",
        court_code="SCI",
        court_name="Supreme Court of India",
        title="Kesavananda Bharati v. State of Kerala",
        decision_date=date(1973, 4, 24),
        year=1973,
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


def test_extract_clamps_user_page_window() -> None:
    pages = [f"Page {i} text for the window clamp regression test." for i in range(1, 16)]
    pdf_bytes = make_minimal_pdf(pages)
    result = _extract_pdf_sync(pdf_bytes, page_start=1, page_end=15, enforce_page_cap=True)
    assert len(result["page_numbers"]) == MAX_PAGE_WINDOW
    assert result["page_numbers"] == list(range(1, MAX_PAGE_WINDOW + 1))


def test_extract_enforces_page_cap_for_sliced_reads() -> None:
    pdf_bytes = make_minimal_pdf([""] * (MAX_PDF_PAGES + 1))
    with pytest.raises(PdfFetchError) as exc_info:
        _extract_pdf_sync(pdf_bytes, page_start=1, page_end=2, enforce_page_cap=True)
    assert exc_info.value.reason == "size_limit"


def test_zstd_cache_decompress_is_bounded(tmp_path: Path) -> None:
    cache = _DiskZstdLru(tmp_path / "cache")
    cache.put("k", {"payload": "x" * 512})
    assert cache.get("k") is not None
    # A too-small output bound fails closed instead of allocating the payload.
    assert cache.get("k", max_output_size=8) is None


async def test_fetch_document_text_returns_full_text_and_fails_closed_on_scanned(
    tmp_path: Path,
) -> None:
    pdf_bytes = make_minimal_pdf(
        ["The matter was heard in camera and the record shall not be published."]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=pdf_bytes)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetcher = DirectS3PdfFetcher(cache_dir=tmp_path / "cache", client=client)
    try:
        text = await fetcher.fetch_document_text(_meta())
        assert text is not None and "in camera" in text
    finally:
        await fetcher.aclose()

    scanned_bytes = make_minimal_pdf([""])
    client2 = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=scanned_bytes)),
        follow_redirects=False,
    )
    fetcher2 = DirectS3PdfFetcher(cache_dir=tmp_path / "cache2", client=client2)
    try:
        # A scanned image has no text layer to scan: fail closed with the
        # metadata-only refusal (including the OCR hint).
        with pytest.raises(TextUnavailableMetadataOnly) as exc_info:
            await fetcher2.fetch_document_text(_meta())
        assert exc_info.value.hint is not None
        assert "NYAYA_ENABLE_OCR=true" in exc_info.value.hint
    finally:
        await fetcher2.aclose()


def _active_slots(fetcher: DirectS3PdfFetcher) -> int:
    return sum(state.active_count for state in fetcher._admission._states.values())


async def test_cancelled_extraction_keeps_slot_until_worker_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_bytes = make_minimal_pdf(["A short judgment page for the cancellation test."])
    started = threading.Event()
    release = threading.Event()

    def fake_extract(*args: object, **kwargs: object) -> dict[str, object]:
        started.set()
        release.wait(5.0)
        return {
            "total_pages": 1,
            "pages": ["A short judgment page for the cancellation test."],
            "page_numbers": [1],
            "paragraphs": ["A short judgment page for the cancellation test."],
            "chars_per_page": 60.0,
            "extraction_quality": "verified",
            "used_ocr": False,
            "ocr_engine_name": None,
            "ocr_truncated": False,
            "overview_sliced": False,
            "warning": None,
            "sha256": "0" * 64,
        }

    monkeypatch.setattr(pdf_fetcher, "_extract_pdf_sync", fake_extract)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=pdf_bytes)),
        follow_redirects=False,
    )
    fetcher = DirectS3PdfFetcher(cache_dir=tmp_path / "cache", client=client)
    try:
        task = asyncio.create_task(fetcher.fetch_and_read(_meta(), mode="paragraphs"))
        assert await asyncio.to_thread(started.wait, 5.0)
        assert _active_slots(fetcher) == 1

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # The coroutine is gone but the worker (and its reservation) still run.
        await asyncio.sleep(0.05)
        assert _active_slots(fetcher) == 1

        release.set()
        for _ in range(100):
            if _active_slots(fetcher) == 0:
                break
            await asyncio.sleep(0.02)
        assert _active_slots(fetcher) == 0
    finally:
        release.set()
        await fetcher.aclose()


# ---------------------------------------------------------------------------
# F1/F6: a truncated OCR "full-document" scan must fail closed, so a page
# window can never serve text the ban regex never examined.
# ---------------------------------------------------------------------------

_BAN_DIRECTIVE = (
    "The matter was heard in camera and the record shall not be published."
)


def _scanned_pdf_pages(total: int = 100) -> list[str]:
    """Blank pages: the text layer is empty, so the OCR branch is exercised."""
    return [""] * total


def _page_sample(total: int) -> list[int]:
    """The page numbers a bounded OCR scan samples (first 10 + last 5)."""
    indices = list(range(total))
    sample = indices[:10] + indices[-5:]
    return [i + 1 for i in sample]


def _fake_renderer(total: int, counter: list[int]):
    """Render a page-number token so the fake OCR engine can simulate content."""
    rendered = iter(_page_sample(total))

    def fake_render(page: object) -> bytes:
        del page
        counter[0] += 1
        return f"PAGE:{next(rendered)}".encode()

    return fake_render


@pytest.mark.asyncio
async def test_truncated_ocr_document_scan_is_unscannable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_bytes = make_minimal_pdf(_scanned_pdf_pages(100))
    calls = [0]

    class FakeEngine:
        name = "fake"

        def is_available(self) -> bool:
            return True

        def extract_text(self, image_bytes: bytes, *, lang: str | None = None) -> str:
            del lang
            page_no = int(image_bytes.decode().split(":", 1)[1])
            # A suppression directive on page 60 is outside the sampled window.
            if page_no == 60:
                return _BAN_DIRECTIVE
            return "Ordinary judgment text for a scanned page. " * 4

    monkeypatch.setattr(
        pdf_fetcher, "render_pdf_page_to_png", _fake_renderer(100, calls)
    )

    # The bounded scan never reads page 60, so its directive is absent.
    result = _extract_pdf_sync(pdf_bytes, enable_ocr=True, ocr_engine=FakeEngine())
    assert result["ocr_truncated"] is True
    assert result["total_pages"] == 100
    assert len(result["page_numbers"]) == MAX_OCR_PAGES_PER_REQUEST
    assert 60 not in result["page_numbers"]
    assert _BAN_DIRECTIVE not in "\n".join(result["pages"])
    assert calls[0] == MAX_OCR_PAGES_PER_REQUEST

    # End-to-end: fetch_document_text must refuse a partial-coverage scan.
    calls[0] = 0
    monkeypatch.setattr(
        pdf_fetcher, "render_pdf_page_to_png", _fake_renderer(100, calls)
    )
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=pdf_bytes)),
        follow_redirects=False,
    )
    fetcher = DirectS3PdfFetcher(
        cache_dir=tmp_path / "cache_truncated",
        client=client,
        enable_ocr=True,
        ocr_engine=FakeEngine(),
    )
    try:
        assert await fetcher.fetch_document_text(_meta()) is None
    finally:
        await fetcher.aclose()

    # A direct page-window read must refuse body text; overview degrades to
    # already-scanned metadata only.
    monkeypatch.setattr("nyaya.storage.get_pdf_fetcher", lambda: fetcher)
    import importlib

    guard_mod = importlib.import_module("nyaya.tools._publication_guard")
    gj_mod = importlib.import_module("nyaya.tools.get_judgment")

    meta = _meta()
    monkeypatch.setattr(
        gj_mod, "resolve_judgment_across_tiers", lambda *a, **k: [meta]
    )
    guard_mod.clear_document_ban_cache()
    try:
        with pytest.raises(PdfFetchError) as exc_info:
            await gj_mod.get_judgment(
                identifier="sc:1973:kesavananda", view="pages", page_start=60, page_end=69
            )
        assert exc_info.value.reason in {"ban_scan_unavailable", "ban_scan_budget_exhausted"}

        overview = await gj_mod.get_judgment(
            identifier="sc:1973:kesavananda", view="overview"
        )
        assert overview.extraction_method == "metadata_only"
        assert overview.warning is not None
        assert all(_BAN_DIRECTIVE not in ex.text for ex in overview.excerpts)
    finally:
        guard_mod.clear_document_ban_cache()


# ---------------------------------------------------------------------------
# F29: the OCR render scale must fit the bitmap cap without an unsafe floor.
# ---------------------------------------------------------------------------


def test_ocr_render_scale_fits_cap_for_huge_pages() -> None:
    from nyaya.ingest.extract.ocr import MAX_OCR_BITMAP_SIDE, render_pdf_page_to_png

    captured: dict[str, float] = {}

    class FakeBitmap:
        def __init__(self, width: int, height: int) -> None:
            self.width = width
            self.height = height
            self.n_channels = 1
            self.stride = width
            self.buffer = b"\x00" * (width * height)

        def close(self) -> None:
            pass

    class HugePage:
        def get_size(self) -> tuple[float, float]:
            return (1_000_000.0, 1_000_000.0)

        def render(self, *, scale: float, rev_byteorder: bool = True) -> FakeBitmap:
            del rev_byteorder
            captured["scale"] = scale
            return FakeBitmap(int(1_000_000.0 * scale), int(1_000_000.0 * scale))

    png = render_pdf_page_to_png(HugePage(), scale=2.0, max_side=64)
    assert png.startswith(b"\x89PNG")
    # No 0.1 floor: the scale shrinks all the way to fit the pixel budget.
    assert captured["scale"] < 0.1
    assert 1_000_000.0 * captured["scale"] <= MAX_OCR_BITMAP_SIDE

    class BrokenGeometry:
        def get_size(self) -> tuple[float, float]:
            raise RuntimeError("geometry unavailable")

        def render(self, *, scale: float, rev_byteorder: bool = True) -> bytes:
            raise AssertionError("must not render without geometry")

    with pytest.raises(ValueError):
        render_pdf_page_to_png(BrokenGeometry())

    class OversizedRender:
        def get_size(self) -> tuple[float, float]:
            return (10.0, 10.0)

        def render(self, *, scale: float, rev_byteorder: bool = True) -> FakeBitmap:
            return FakeBitmap(MAX_OCR_BITMAP_SIDE + 1, 10)

    with pytest.raises(ValueError):
        render_pdf_page_to_png(OversizedRender())
