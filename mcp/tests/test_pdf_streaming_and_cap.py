"""Comprehensive tests for streamed 200 MiB PDF fetching, Range resume, admission gate, and file extraction."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Callable
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pypdfium2 as pdfium
import pytest

from nyaya.config import (
    DEFAULT_MAX_PDF_BYTES,
    MAX_MAX_PDF_BYTES,
    MIN_MAX_PDF_BYTES,
    get_settings,
)
from nyaya.exceptions import ConfigurationError, PdfFetchError
from nyaya.ingest.extract.pdf import PdfExtractionError, extract_pdf_file
from nyaya.models import JudgmentMeta, SourceProvenance
from nyaya.storage import aclose_all, get_pdf_fetcher, set_pdf_fetcher
from nyaya.storage import pdf_fetcher as pdf_fetcher_mod
from nyaya.storage.pdf_fetcher import (
    STREAM_CHUNK_BYTES,
    DirectS3PdfFetcher,
    _DownloadAdmissionGate,
)
from tests.fixtures.mini_corpus.builder import make_minimal_pdf


def _meta(
    bucket: str = "indian-supreme-court-judgments",
    key: str = "data/pdf/year=2024/english/streamed_case.pdf",
) -> JudgmentMeta:
    return JudgmentMeta(
        case_id=f"sc:2024:{Path(key).stem}",
        court_tier="supreme_court",
        court_code="SCI",
        court_name="Supreme Court of India",
        title="Streamed Judgment Test v. Union of India",
        decision_date=date(2024, 5, 1),
        year=2024,
        pdf_s3_bucket=bucket,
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


def _sample_pdf(tag: str = "Kesavananda") -> bytes:
    return make_minimal_pdf(
        [
            f"1. {tag} first paragraph discussing constitutional supremacy and judicial review under Article 32.\n"
            f"2. {tag} second paragraph analyzing Article 368 and the basic structure doctrine in detail.\n"
            f"3. {tag} third paragraph holding that Parliament cannot alter essential constitutional features.",
        ]
    )


class _CallbackByteStream(httpx.AsyncByteStream):
    """AsyncByteStream driven by an async generator factory with optional close hook."""

    def __init__(
        self,
        factory: Callable[[], AsyncIterator[bytes]],
        *,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self._factory = factory
        self._on_close = on_close

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._factory():
            yield chunk

    async def aclose(self) -> None:
        if self._on_close is not None:
            self._on_close()


def test_nyaya_max_pdf_bytes_config_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    get_settings.cache_clear()
    try:
        monkeypatch.delenv("NYAYA_MAX_PDF_BYTES", raising=False)
        assert get_settings().max_pdf_bytes == DEFAULT_MAX_PDF_BYTES == 200 * 1024 * 1024

        get_settings.cache_clear()
        monkeypatch.setenv("NYAYA_MAX_PDF_BYTES", "157286400")
        assert get_settings().max_pdf_bytes == 157286400

        for boundary in (MIN_MAX_PDF_BYTES, MAX_MAX_PDF_BYTES):
            get_settings.cache_clear()
            monkeypatch.setenv("NYAYA_MAX_PDF_BYTES", str(boundary))
            assert get_settings().max_pdf_bytes == boundary

        for invalid in ("not-an-int", "200MiB", "15.5", ""):
            get_settings.cache_clear()
            monkeypatch.setenv("NYAYA_MAX_PDF_BYTES", invalid)
            with pytest.raises(ConfigurationError, match="NYAYA_MAX_PDF_BYTES"):
                get_settings()

        for out_of_range in (
            str(MIN_MAX_PDF_BYTES - 1),
            "0",
            "-1024",
            str(MAX_MAX_PDF_BYTES + 1),
        ):
            get_settings.cache_clear()
            monkeypatch.setenv("NYAYA_MAX_PDF_BYTES", out_of_range)
            with pytest.raises(ConfigurationError, match="NYAYA_MAX_PDF_BYTES"):
                get_settings()
    finally:
        get_settings.cache_clear()


async def test_get_pdf_fetcher_propagates_max_pdf_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    get_settings.cache_clear()
    set_pdf_fetcher(None)
    try:
        monkeypatch.setenv("NYAYA_MAX_PDF_BYTES", "157286400")
        monkeypatch.setenv("NYAYA_CACHE_DIR", str(tmp_path / "cache"))
        get_settings.cache_clear()

        fetcher = get_pdf_fetcher()
        assert isinstance(fetcher, DirectS3PdfFetcher)
        assert fetcher.max_pdf_bytes == 157286400
    finally:
        await aclose_all()
        set_pdf_fetcher(None)
        get_settings.cache_clear()


async def test_stream_to_disk_extracts_path_via_pdfium_and_cleans_part_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pdf_bytes = _sample_pdf("StreamDisk")
    expected_sha = hashlib.sha256(pdf_bytes).hexdigest()
    cache_dir = tmp_path / "cache"

    seen_sources: list[Any] = []
    orig_extract_sync = pdf_fetcher_mod._extract_pdf_sync

    def spy_extract_sync(pdf_source: bytes | Path, *args: Any, **kwargs: Any) -> dict[str, Any]:
        seen_sources.append(pdf_source)
        return orig_extract_sync(pdf_source, *args, **kwargs)

    load_doc_calls = 0
    load_mem_calls = 0
    orig_load_doc = pdfium.raw.FPDF_LoadDocument
    orig_load_mem = pdfium.raw.FPDF_LoadMemDocument64

    def spy_load_doc(*args: Any, **kwargs: Any) -> Any:
        nonlocal load_doc_calls
        load_doc_calls += 1
        return orig_load_doc(*args, **kwargs)

    def spy_load_mem(*args: Any, **kwargs: Any) -> Any:
        nonlocal load_mem_calls
        load_mem_calls += 1
        return orig_load_mem(*args, **kwargs)

    monkeypatch.setattr(pdf_fetcher_mod, "_extract_pdf_sync", spy_extract_sync)
    monkeypatch.setattr(pdfium.raw, "FPDF_LoadDocument", spy_load_doc)
    monkeypatch.setattr(pdfium.raw, "FPDF_LoadMemDocument64", spy_load_mem)

    # 1. Success path: Path passed to _extract_pdf_sync and FPDF_LoadDocument, zero .part left
    client_ok = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=pdf_bytes)),
        follow_redirects=False,
    )
    fetcher_ok = DirectS3PdfFetcher(cache_dir=cache_dir, client=client_ok)
    try:
        res = await fetcher_ok.fetch_and_read(_meta(key="data/pdf/year=2024/english/ok.pdf"))
        assert res.extraction_quality == "verified"
        assert res.content_sha256 == expected_sha
        assert len(seen_sources) == 1
        assert isinstance(seen_sources[0], Path)
        assert seen_sources[0].parent == cache_dir / "pdf_tmp"
        assert load_doc_calls == 1
        assert load_mem_calls == 0
        assert list((cache_dir / "pdf_tmp").glob("*.part")) == []
    finally:
        await fetcher_ok.aclose()

    # 2. Corrupt non-%PDF- payload: zero .part files remain
    client_bad = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=b"<html>corrupt payload</html>")
        ),
        follow_redirects=False,
    )
    fetcher_bad = DirectS3PdfFetcher(cache_dir=cache_dir, client=client_bad)
    try:
        with pytest.raises(PdfFetchError) as exc_corrupt:
            await fetcher_bad.fetch_and_read(_meta(key="data/pdf/year=2024/english/bad.pdf"))
        assert exc_corrupt.value.reason == "corrupt_pdf"
        assert list((cache_dir / "pdf_tmp").glob("*.part")) == []
    finally:
        await fetcher_bad.aclose()

    # 3. Size-limit error: zero .part files remain
    client_big = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=b"%PDF-1.4\n" + b"0" * 500)
        ),
        follow_redirects=False,
    )
    fetcher_big = DirectS3PdfFetcher(cache_dir=cache_dir, client=client_big, max_pdf_bytes=128)
    try:
        with pytest.raises(PdfFetchError) as exc_size:
            await fetcher_big.fetch_and_read(_meta(key="data/pdf/year=2024/english/big.pdf"))
        assert exc_size.value.reason == "size_limit"
        assert list((cache_dir / "pdf_tmp").glob("*.part")) == []
    finally:
        await fetcher_big.aclose()


async def test_mid_stream_disconnect_resumes_with_range_and_if_range(tmp_path: Path) -> None:
    # Build a valid PDF larger than STREAM_CHUNK_BYTES (64 KiB) so at least one chunk
    # is flushed to disk before the mid-stream disconnect occurs.
    large_pages = [
        f"{i}. MidStreamDisconnect paragraph {i}: " + ("constitutional law precedent " * 40)
        for i in range(1, 80)
    ]
    pdf_bytes = make_minimal_pdf(large_pages)
    total = len(pdf_bytes)
    assert total > STREAM_CHUNK_BYTES + 1024
    expected_sha = hashlib.sha256(pdf_bytes).hexdigest()
    split = STREAM_CHUNK_BYTES
    etag = '"etag-midstream-1"'

    attempt = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            async def first_stream() -> AsyncIterator[bytes]:
                yield pdf_bytes[:split]
                raise httpx.RemoteProtocolError("peer reset connection mid-stream")

            return httpx.Response(
                200,
                headers={"Content-Length": str(total), "ETag": etag},
                stream=_CallbackByteStream(first_stream),
            )

        assert request.headers.get("range") == f"bytes={split}-"
        assert request.headers.get("if-range") == etag
        return httpx.Response(
            206,
            headers={
                "Content-Range": f"bytes {split}-{total - 1}/{total}",
                "Content-Length": str(total - split),
                "ETag": etag,
            },
            content=pdf_bytes[split:],
        )

    cache_dir = tmp_path / "cache"
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetcher = DirectS3PdfFetcher(cache_dir=cache_dir, client=client)
    try:
        res = await fetcher.fetch_and_read(_meta(), mode="paragraphs", para_start=1, para_end=5)
        assert attempt == 2
        assert res.extraction_quality == "verified"
        assert res.content_sha256 == expected_sha
        assert any("MidStreamDisconnect" in ex.text for ex in res.excerpts)
        assert list((cache_dir / "pdf_tmp").glob("*.part")) == []
    finally:
        await fetcher.aclose()


async def test_truncated_body_triggers_range_resume(tmp_path: Path) -> None:
    pdf_bytes = _sample_pdf("TruncatedResume")
    expected_sha = hashlib.sha256(pdf_bytes).hexdigest()
    total = len(pdf_bytes)
    split = total // 3
    assert split > 5
    etag = '"etag-truncated-1"'

    attempt = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return httpx.Response(
                200,
                headers={"Content-Length": str(total), "ETag": etag},
                content=pdf_bytes[:split],
            )
        assert request.headers.get("range") == f"bytes={split}-"
        assert request.headers.get("if-range") == etag
        return httpx.Response(
            206,
            headers={
                "Content-Range": f"bytes {split}-{total - 1}/{total}",
                "Content-Length": str(total - split),
                "ETag": etag,
            },
            content=pdf_bytes[split:],
        )

    cache_dir = tmp_path / "cache"
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetcher = DirectS3PdfFetcher(cache_dir=cache_dir, client=client)
    try:
        res = await fetcher.fetch_and_read(_meta(), mode="paragraphs", para_start=1, para_end=5)
        assert attempt == 2
        assert res.extraction_quality == "verified"
        assert res.content_sha256 == expected_sha
        assert any("TruncatedResume" in ex.text for ex in res.excerpts)
        assert list((cache_dir / "pdf_tmp").glob("*.part")) == []
    finally:
        await fetcher.aclose()


async def test_server_ignoring_range_200_resets_tempfile_and_hash(tmp_path: Path) -> None:
    pdf_bytes = _sample_pdf("IgnoreRange200")
    expected_sha = hashlib.sha256(pdf_bytes).hexdigest()
    total = len(pdf_bytes)
    split = total // 2
    assert split > 5

    attempt = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return httpx.Response(
                200,
                headers={"Content-Length": str(total), "ETag": '"etag-full-reset"'},
                content=pdf_bytes[:split],
            )
        assert request.headers.get("range") == f"bytes={split}-"
        # Server ignores Range and returns full 200 from byte 0
        return httpx.Response(
            200,
            headers={"Content-Length": str(total)},
            content=pdf_bytes,
        )

    cache_dir = tmp_path / "cache"
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetcher = DirectS3PdfFetcher(cache_dir=cache_dir, client=client)
    try:
        res = await fetcher.fetch_and_read(_meta(), mode="paragraphs", para_start=1, para_end=5)
        assert attempt == 2
        assert res.extraction_quality == "verified"
        assert res.content_sha256 == expected_sha
        assert any("IgnoreRange200" in ex.text for ex in res.excerpts)
        assert list((cache_dir / "pdf_tmp").glob("*.part")) == []
    finally:
        await fetcher.aclose()


async def test_missing_content_length_chunked_exceeding_cap_aborts_and_cleans_up(
    tmp_path: Path,
) -> None:
    chunks_yielded = 0

    async def chunked_body() -> AsyncIterator[bytes]:
        nonlocal chunks_yielded
        chunks_yielded += 1
        yield b"%PDF-1.4\n"
        # Yield 16 KiB chunks past STREAM_CHUNK_BYTES + cap so the fetcher aborts mid-stream
        for _ in range(16):
            chunks_yielded += 1
            yield b"A" * 16_384

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Transfer-Encoding": "chunked"},
            stream=_CallbackByteStream(chunked_body),
        )

    cache_dir = tmp_path / "cache"
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetcher = DirectS3PdfFetcher(
        cache_dir=cache_dir,
        client=client,
        max_pdf_bytes=STREAM_CHUNK_BYTES + 1024,
    )
    try:
        with pytest.raises(PdfFetchError) as exc_info:
            await fetcher.fetch_and_read(_meta(), mode="overview")
        assert exc_info.value.reason == "size_limit"
        assert chunks_yielded < 17
        assert list((cache_dir / "pdf_tmp").glob("*.part")) == []
    finally:
        await fetcher.aclose()


async def test_admission_gate_enforces_budget_for_concurrent_large_pdfs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pdf1 = _sample_pdf("ConcurrentOne")
    pdf2 = _sample_pdf("ConcurrentTwo")
    assert 600 <= len(pdf1) <= 1200
    assert 600 <= len(pdf2) <= 1200
    max_inflight = max(len(pdf1), len(pdf2)) + 200
    assert len(pdf1) + len(pdf2) > max_inflight

    monkeypatch.setattr(pdf_fetcher_mod, "INITIAL_RESERVATION_BYTES", 100)

    pdf1_started = asyncio.Event()
    pdf1_allow_finish = asyncio.Event()
    pdf2_header_closed = asyncio.Event()
    pdf2_attempts = 0
    pdf2_first_body_bytes_yielded = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal pdf2_attempts, pdf2_first_body_bytes_yielded
        url_str = str(request.url)
        if "one.pdf" in url_str:
            async def stream_one() -> AsyncIterator[bytes]:
                yield pdf1[:100]
                pdf1_started.set()
                await pdf1_allow_finish.wait()
                yield pdf1[100:]

            return httpx.Response(
                200,
                headers={"Content-Length": str(len(pdf1))},
                stream=_CallbackByteStream(stream_one),
            )

        pdf2_attempts += 1
        if pdf2_attempts == 1:
            async def stream_two_first() -> AsyncIterator[bytes]:
                nonlocal pdf2_first_body_bytes_yielded
                pdf2_first_body_bytes_yielded += len(pdf2)
                yield pdf2

            return httpx.Response(
                200,
                headers={"Content-Length": str(len(pdf2))},
                stream=_CallbackByteStream(
                    stream_two_first,
                    on_close=pdf2_header_closed.set,
                ),
            )

        # Second attempt after pdf1 finishes
        assert pdf1_allow_finish.is_set()
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(pdf2))},
            content=pdf2,
        )

    cache_dir = tmp_path / "cache"
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetcher = DirectS3PdfFetcher(
        cache_dir=cache_dir,
        client=client,
        max_pdf_bytes=5000,
        max_inflight_bytes=max_inflight,
    )

    max_observed_active_bytes = 0
    orig_acquire = fetcher._admission.acquire
    orig_upgrade = fetcher._admission.upgrade
    orig_release = fetcher._admission.release

    def _record_active() -> None:
        nonlocal max_observed_active_bytes
        state = fetcher._admission._states.get(id(asyncio.get_running_loop()))
        if state is not None:
            max_observed_active_bytes = max(max_observed_active_bytes, state.active_bytes)

    async def spy_acquire(initial_bytes: int) -> int:
        res = await orig_acquire(initial_bytes)
        _record_active()
        return res

    async def spy_upgrade(current_reserved: int, actual_bytes: int) -> int:
        res = await orig_upgrade(current_reserved, actual_bytes)
        _record_active()
        return res

    async def spy_release(reserved: int) -> None:
        _record_active()
        await orig_release(reserved)

    monkeypatch.setattr(fetcher._admission, "acquire", spy_acquire)
    monkeypatch.setattr(fetcher._admission, "upgrade", spy_upgrade)
    monkeypatch.setattr(fetcher._admission, "release", spy_release)

    try:
        task1 = asyncio.create_task(
            fetcher.fetch_and_read(_meta(key="data/pdf/year=2024/english/one.pdf"))
        )
        await asyncio.wait_for(pdf1_started.wait(), timeout=5.0)

        task2 = asyncio.create_task(
            fetcher.fetch_and_read(_meta(key="data/pdf/year=2024/english/two.pdf"))
        )
        # PDF 2 must open header-only stream, close it without reading body, and wait for PDF 1
        await asyncio.wait_for(pdf2_header_closed.wait(), timeout=5.0)
        assert pdf2_attempts == 1
        assert pdf2_first_body_bytes_yielded == 0
        assert not task2.done()

        pdf1_allow_finish.set()
        res1, res2 = await asyncio.wait_for(asyncio.gather(task1, task2), timeout=5.0)
        assert res1.extraction_quality == "verified"
        assert res2.extraction_quality == "verified"
        assert res1.content_sha256 == hashlib.sha256(pdf1).hexdigest()
        assert res2.content_sha256 == hashlib.sha256(pdf2).hexdigest()
        assert pdf2_attempts == 2
        assert max_observed_active_bytes <= max_inflight
        assert fetcher._admission._states == {}
    finally:
        pdf1_allow_finish.set()
        await fetcher.aclose()


async def test_admission_gate_single_pdf_at_max_pdf_bytes_never_deadlocks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. Direct gate check when actual_bytes == max_pdf_bytes >= max_inflight_bytes
    gate = _DownloadAdmissionGate(max_concurrent=4, max_inflight_bytes=500)
    reserved = await asyncio.wait_for(gate.acquire(100), timeout=2.0)
    assert reserved == 100
    assert gate.needs_wait_for_upgrade(reserved, 1000) is False
    upgraded = await asyncio.wait_for(gate.upgrade(reserved, 1000), timeout=2.0)
    assert upgraded == 500
    await gate.release(upgraded)
    assert gate._states == {}

    # 2. Full fetcher check when actual_bytes == max_pdf_bytes and max_pdf_bytes >= max_inflight_bytes
    pdf_bytes = _sample_pdf("ExactMaxPdfBytes")
    exact_size = len(pdf_bytes)
    monkeypatch.setattr(pdf_fetcher_mod, "INITIAL_RESERVATION_BYTES", 64)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"Content-Length": str(exact_size)},
                content=pdf_bytes,
            )
        ),
        follow_redirects=False,
    )
    fetcher = DirectS3PdfFetcher(
        cache_dir=tmp_path / "cache",
        client=client,
        max_pdf_bytes=exact_size,
        max_inflight_bytes=exact_size // 2,
    )
    try:
        res = await asyncio.wait_for(fetcher.fetch_and_read(_meta()), timeout=5.0)
        assert res.extraction_quality == "verified"
        assert res.content_sha256 == hashlib.sha256(pdf_bytes).hexdigest()
        assert fetcher._admission._states == {}
    finally:
        await fetcher.aclose()


def test_extract_pdf_file_uses_fpdf_load_document_and_avoids_read_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pdf_bytes = _sample_pdf("FileExtract")
    valid_path = tmp_path / "valid.pdf"
    valid_path.write_bytes(pdf_bytes)

    corrupt_path = tmp_path / "corrupt.pdf"
    corrupt_path.write_bytes(b"<html>not a pdf</html>")

    oversized_path = tmp_path / "oversized.pdf"
    oversized_path.write_bytes(b"%PDF-1.4\n" + b"0" * 100)

    def forbid_read_bytes(self: Path) -> bytes:
        raise AssertionError(f"Path.read_bytes() must not be called on {self}")

    load_doc_calls = 0
    load_mem_calls = 0
    orig_load_doc = pdfium.raw.FPDF_LoadDocument
    orig_load_mem = pdfium.raw.FPDF_LoadMemDocument64

    def spy_load_doc(*args: Any, **kwargs: Any) -> Any:
        nonlocal load_doc_calls
        load_doc_calls += 1
        return orig_load_doc(*args, **kwargs)

    def spy_load_mem(*args: Any, **kwargs: Any) -> Any:
        nonlocal load_mem_calls
        load_mem_calls += 1
        return orig_load_mem(*args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", forbid_read_bytes)
    monkeypatch.setattr(pdfium.raw, "FPDF_LoadDocument", spy_load_doc)
    monkeypatch.setattr(pdfium.raw, "FPDF_LoadMemDocument64", spy_load_mem)

    res = extract_pdf_file(valid_path)
    assert res.extraction_quality == "verified"
    assert "FileExtract" in res.full_text
    assert load_doc_calls == 1
    assert load_mem_calls == 0

    with pytest.raises(PdfExtractionError, match="%PDF-"):
        extract_pdf_file(corrupt_path)
    assert load_doc_calls == 1

    with pytest.raises(PdfExtractionError, match="50 bytes cap"):
        extract_pdf_file(oversized_path, max_bytes=50)
    assert load_doc_calls == 1
