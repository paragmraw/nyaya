"""Tests for automated CAPTCHA-free daily cause-list fetcher, bucket sync,
CauseListStore 15-min TTL bucket cache, get_cause_list wiring, and GitHub workflow.
"""

from __future__ import annotations

import json
import ssl
from datetime import date as Date
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from nyaya.config import Settings
from nyaya.ingest.publish import InMemoryUploadClient
from nyaya.models import CauseListEntry, CauseListResponse
from nyaya.storage import set_backend
from nyaya.storage.memory_backend import InMemoryCorpusBackend


def _make_minimal_pdf(lines: list[str]) -> bytes:
    """Build a valid single-page PDF containing the given text lines (extractable by pypdfium2)."""
    escaped = [
        line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        for line in lines
    ]
    stream_ops = ["BT", "/F1 10 Tf", "50 760 Td", "14 TL"]
    for idx, text_line in enumerate(escaped):
        if idx == 0:
            stream_ops.append(f"({text_line}) Tj")
        else:
            stream_ops.append(f"T* ({text_line}) Tj")
    stream_ops.append("ET")
    stream_bytes = "\n".join(stream_ops).encode("latin-1")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream\nendobj\n"
        ),
    ]

    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(buf)


def _make_settings(
    tmp_path: Path,
    *,
    has_bucket: bool = True,
    offline_only: bool = False,
) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        cache_dir=tmp_path / "cache",
        bucket_endpoint="https://t3.storage.dev" if has_bucket else None,
        bucket_name="nyaya-test-bucket" if has_bucket else None,
        bucket_access_key_id="test-key" if has_bucket else None,
        bucket_secret_access_key="test-secret" if has_bucket else None,
        bucket_region="auto",
        bucket_url_style="vhost",
        manifest_url=None,
        commercial_safe_only=False,
        offline_only=offline_only,
        duckdb_ext_dir=None,
        log_level="WARNING",
        port=8000,
        redis_url=None,
        trusted_proxy_hops=1,
    )


def test_portal_registry_covers_seven_official_portals() -> None:
    from nyaya.ingest.fetchers.cause_lists import CAUSE_LIST_PORTALS

    by_court = {p.court: p for p in CAUSE_LIST_PORTALS}
    assert {"SC", "KAR", "DHC", "BHC", "NCLAT", "NCLT", "NGT"} == set(by_court)
    assert by_court["SC"].url == "https://www.sci.gov.in/cause-list/"
    assert by_court["KAR"].url == "https://judiciary.karnataka.gov.in/entire_causelist.php"
    assert by_court["DHC"].url == "https://delhihighcourt.nic.in/web/cause-lists/cause-list"
    assert by_court["BHC"].url == "https://bombayhighcourt.gov.in/causelist.php"
    assert by_court["NCLAT"].url == "https://nclat.nic.in/cause-list"
    assert by_court["NCLT"].url == "https://nclt.gov.in/all-cause-list"
    assert by_court["NGT"].url == "https://www.greentribunal.gov.in/"


def test_fetcher_audits_robots_and_isolates_portal_faults(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from nyaya.ingest.fetchers.cause_lists import CauseListPortalFetcher

    kar_pdf = _make_minimal_pdf(
        [
            "HIGH COURT OF KARNATAKA - BENGALURU BENCH",
            "CAUSE LIST DATED 2026-11-28",
            "COURT HALL NO. 1",
            "BEFORE: HON'BLE THE CHIEF JUSTICE",
            "1  W.P. 1024/2026  Infosys Ltd v. State of Karnataka  Adv. S. Naganand  For Admission",
            "2  CRL.P. 889/2026  Ramesh Babu v. State  Adv. K. Diwakar  Final Hearing",
        ]
    )
    nclat_pdf = _make_minimal_pdf(
        [
            "NATIONAL COMPANY LAW APPELLATE TRIBUNAL",
            "PRINCIPAL BENCH, NEW DELHI",
            "Date: 28-11-2026",
            "CORAM: JUSTICE ASHOK BHUSHAN, CHAIRPERSON",
            "1  Comp. App. (AT) (Ins) No. 412/2026  Alpha Lenders v. Beta Infra Pvt Ltd  Adv. N. Kohil  For Orders",
        ]
    )

    robots_calls: dict[str, int] = {}
    fetched_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = request.url.host or ""
        path = request.url.path

        if path == "/robots.txt":
            robots_calls[host] = robots_calls.get(host, 0) + 1
            if host == "nclt.gov.in":
                return httpx.Response(200, text="User-agent: *\nDisallow: /all-cause-list\n")
            if host == "bombayhighcourt.gov.in":
                return httpx.Response(404, text="Not Found")
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")

        fetched_urls.append(url)

        # SC: HTML table
        if host == "www.sci.gov.in":
            return httpx.Response(
                200,
                text="""
                <html><body>
                  <table>
                    <tr><th>Item No</th><th>Case Number</th><th>Parties</th><th>Advocates</th><th>Purpose</th></tr>
                    <tr>
                      <td>1</td>
                      <td>W.P.(C) 777/2026</td>
                      <td>Union of India v. Telecom Assoc</td>
                      <td>SG Tushar Mehta; Adv. A. Singhvi</td>
                      <td>Final Disposal</td>
                    </tr>
                  </table>
                </body></html>
                """,
            )

        # KAR: consolidated PDF links
        if host == "judiciary.karnataka.gov.in":
            if path == "/entire_causelist.php":
                return httpx.Response(
                    200,
                    text=(
                        '<html><body>'
                        '<a href="/consolidatedCauselist/blrconsolidation.pdf">Bengaluru</a>'
                        '<a href="/consolidatedCauselist/dwdconsolidation.pdf">Dharwad</a>'
                        '</body></html>'
                    ),
                )
            if path == "/consolidatedCauselist/blrconsolidation.pdf":
                return httpx.Response(
                    200,
                    content=kar_pdf,
                    headers={"content-type": "application/pdf"},
                )
            if path == "/consolidatedCauselist/dwdconsolidation.pdf":
                return httpx.Response(404, text="No sitting")

        # NCLAT: direct daily PDF links
        if host == "nclat.nic.in":
            if path == "/cause-list":
                return httpx.Response(
                    200,
                    text='<html><body><a href="/sites/default/files/2026-11/daily_2026_11_28.pdf">Daily</a></body></html>',
                )
            if path == "/sites/default/files/2026-11/daily_2026_11_28.pdf":
                return httpx.Response(
                    200,
                    content=nclat_pdf,
                    headers={"content-type": "application/pdf"},
                )

        # Fault scenarios on other portals: 403, timeout, TLS error
        if host == "bombayhighcourt.gov.in":
            return httpx.Response(403, text="Forbidden")
        if host == "delhihighcourt.nic.in":
            raise httpx.ReadTimeout("Timed out reading DHC", request=request)
        if host == "www.greentribunal.gov.in":
            raise ssl.SSLError("TLS handshake failed")

        return httpx.Response(404, text="Not Found")

    fetcher = CauseListPortalFetcher(
        transport=httpx.MockTransport(handler),
        target_date=Date(2026, 11, 28),
    )
    with caplog.at_level("WARNING"):
        summary = fetcher.sync_all(tmp_path)

    # robots.txt audited once per host even when KAR/NCLAT also downloaded PDFs
    assert robots_calls["www.sci.gov.in"] == 1
    assert robots_calls["judiciary.karnataka.gov.in"] == 1
    assert robots_calls["nclat.nic.in"] == 1
    assert robots_calls["nclt.gov.in"] == 1
    # Disallowed by robots.txt -> never fetched NCLT cause-list page
    assert "https://nclt.gov.in/all-cause-list" not in fetched_urls

    # Healthy portals succeeded despite 403, ReadTimeout, SSL error, and robots Disallow
    assert summary.by_forum.get("SC", 0) == 1
    assert summary.by_forum.get("KAR", 0) == 2
    assert summary.by_forum.get("NCLAT", 0) == 1
    assert summary.total_entries == 4

    assert "BHC" in summary.errors
    assert "DHC" in summary.errors
    assert "NGT" in summary.errors
    assert "NCLT" in summary.errors
    assert any("BHC" in rec.message or "403" in rec.message for rec in caplog.records)

    assert summary.output_path == tmp_path / "raw" / "cause_lists" / "cause_lists.jsonl"
    assert summary.output_path.is_file()
    lines = [
        json.loads(ln)
        for ln in summary.output_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(lines) == 4
    kar_entries = [row for row in lines if row["court"] == "KAR"]
    assert kar_entries[0]["case_number"] == "W.P. 1024/2026"
    assert "Infosys Ltd" in kar_entries[0]["parties"]
    assert kar_entries[0]["cause_list_date"] == "2026-11-28"
    assert kar_entries[0]["source_url"].endswith("/consolidatedCauselist/blrconsolidation.pdf")
    nclat_entry = next(row for row in lines if row["court"] == "NCLAT")
    assert "412/2026" in (nclat_entry["case_number"] or "")
    assert nclat_entry["cause_list_date"] == "2026-11-28"


def test_fixture_mode_and_publish_bucket_guard(tmp_path: Path) -> None:
    from nyaya.ingest.fetchers.cause_lists import (
        CauseListPortalFetcher,
        publish_cause_lists_to_bucket,
    )

    summary = CauseListPortalFetcher().sync_all(tmp_path, fixture=True)
    assert summary.total_entries >= 4
    assert {"SC", "DHC", "KAR", "NCLAT"}.issubset(summary.by_forum.keys())
    assert summary.errors == {}
    assert summary.output_path.is_file()

    # Empty JSONL must refuse to overwrite current/cause_lists.jsonl
    empty_jsonl = tmp_path / "empty_cause_lists.jsonl"
    empty_jsonl.write_text("", encoding="utf-8")
    empty_client = InMemoryUploadClient()
    empty_res = publish_cause_lists_to_bucket(
        empty_jsonl,
        bucket_client=empty_client,
        snapshot_date=Date(2026, 11, 29),
    )
    assert empty_res.published is False
    assert empty_res.total_entries == 0
    assert "current/cause_lists.jsonl" not in empty_client.uploads
    assert empty_client.uploads == {}

    # Non-empty JSONL uploads dated snapshot AND current/cause_lists.jsonl
    client = InMemoryUploadClient()
    res = publish_cause_lists_to_bucket(
        summary.output_path,
        bucket_client=client,
        snapshot_date=Date(2026, 11, 28),
    )
    assert res.published is True
    assert res.total_entries == summary.total_entries
    assert "releases/cause-lists/2026-11-28.jsonl" in client.uploads
    assert "current/cause_lists.jsonl" in client.uploads
    assert client.upload_order == [
        "releases/cause-lists/2026-11-28.jsonl",
        "current/cause_lists.jsonl",
    ]


def test_cause_list_store_bucket_ttl_cache_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nyaya.storage.cause_list_store import CauseListStore, clear_cause_list_bucket_cache

    clear_cause_list_bucket_cache()
    settings = _make_settings(tmp_path, has_bucket=True, offline_only=False)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    local_jsonl = settings.data_dir / "cause_lists.jsonl"
    local_jsonl.write_text(
        json.dumps(
            {
                "court": "DHC",
                "cause_list_date": "2026-11-25",
                "case_number": "W.P.(C) 10/2026",
                "parties": "Local Party v. GNCTD",
                "source_url": "https://delhihighcourt.nic.in/web/cause-lists/cause-list",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    now = [1000.0]
    monkeypatch.setattr("nyaya.storage.cause_list_store.time.monotonic", lambda: now[0])
    monkeypatch.setattr("nyaya.storage.cause_list_store.time.time", lambda: now[0])

    fetch_count = 0

    def fake_bucket_fetch() -> str:
        nonlocal fetch_count
        fetch_count += 1
        return "\n".join(
            [
                json.dumps(
                    {
                        "court": "SC",
                        "cause_list_date": "2026-11-28",
                        "case_number": f"SLP(C) {fetch_count}/2026",
                        "parties": "Bucket Petitioner v. Union of India",
                        "advocates": ["Adv. Bucket Counsel"],
                        "source_url": "https://www.sci.gov.in/cause-list/",
                    }
                ),
                json.dumps(
                    {
                        "court": "KAR",
                        "cause_list_date": "2026-11-27",
                        "case_number": "W.P. 901/2026",
                        "parties": "Kaveri Co v. State of Karnataka",
                        "source_url": "https://judiciary.karnataka.gov.in/entire_causelist.php",
                    }
                ),
            ]
        )

    store = CauseListStore(
        data_dir=settings.data_dir,
        settings=settings,
        bucket_fetcher=fake_bucket_fetch,
    )

    hits1 = store.search_cause_lists(court="SC")
    assert len(hits1) == 1
    assert hits1[0].case_number == "SLP(C) 1/2026"
    assert fetch_count == 1
    assert store.covered_forums() == ["DHC", "KAR", "SC"]
    assert store.latest_date() == "2026-11-28"

    # Within 15-minute TTL (900s): cached, no second fetch
    now[0] += 300.0
    hits2 = store.search_cause_lists(court="SC")
    assert hits2[0].case_number == "SLP(C) 1/2026"
    assert fetch_count == 1

    # Past 15-minute TTL: refreshes from bucket
    now[0] += 700.0
    hits3 = store.search_cause_lists(court="SC")
    assert hits3[0].case_number == "SLP(C) 2/2026"
    assert fetch_count == 2

    # Failing bucket fetch falls back cleanly to local cause_lists.jsonl without crashing
    clear_cause_list_bucket_cache()

    def failing_fetch() -> str:
        raise RuntimeError("S3 bucket unreachable")

    fallback_store = CauseListStore(
        data_dir=settings.data_dir,
        settings=settings,
        bucket_fetcher=failing_fetch,
    )
    local_hits = fallback_store.search_cause_lists(court="DHC")
    assert len(local_hits) == 1
    assert local_hits[0].case_number == "W.P.(C) 10/2026"
    assert fallback_store.covered_forums() == ["DHC"]
    assert fallback_store.latest_date() == "2026-11-25"


def test_get_cause_list_wires_bucket_fallback_and_newer_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nyaya.storage.cause_list_store import clear_cause_list_bucket_cache
    from nyaya.tools.get_cause_list import get_cause_list, set_cause_list_store

    clear_cause_list_bucket_cache()
    set_cause_list_store(None)

    settings = _make_settings(tmp_path, has_bucket=True, offline_only=False)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    bucket_jsonl = "\n".join(
        [
            json.dumps(
                {
                    "court": "SC",
                    "cause_list_date": "2026-11-28",
                    "case_number": "W.P.(C) 888/2026",
                    "parties": "Live Bucket v. Respondent",
                    "advocates": ["Adv. S. Rao"],
                    "purpose": "Admission",
                    "source_url": "https://www.sci.gov.in/cause-list/",
                }
            ),
            json.dumps(
                {
                    "court": "NCLAT",
                    "cause_list_date": "2026-11-28",
                    "case_number": "Comp. App. 50/2026",
                    "parties": "Creditor v. Debtor",
                    "source_url": "https://nclat.nic.in/cause-list",
                }
            ),
        ]
    )

    def fake_fetch(_settings: Any) -> str:
        return bucket_jsonl

    import importlib

    gcl_mod = importlib.import_module("nyaya.tools.get_cause_list")
    monkeypatch.setattr(gcl_mod, "get_settings", lambda: settings)
    monkeypatch.setattr("nyaya.storage.cause_list_store.fetch_bucket_cause_lists_text", fake_fetch)

    # Backend has stale 2026-11-26 entry -> bucket 2026-11-28 is newer!
    stale_backend = InMemoryCorpusBackend(
        cause_lists=[
            CauseListEntry(
                court="SC",
                cause_list_date="2026-11-26",
                case_number="W.P.(C) 1/2026",
                parties="Stale Local v. State",
                source_url="https://www.sci.gov.in/cause-list/",
            )
        ]
    )
    set_backend(stale_backend)
    try:
        resp = get_cause_list(court="SC")
        assert resp.source == "local"
        assert resp.returned == 1
        assert resp.entries[0].case_number == "W.P.(C) 888/2026"
        assert resp.entries[0].cause_list_date == "2026-11-28"
        if "covered_forums" in CauseListResponse.model_fields:
            assert getattr(resp, "covered_forums") == ["NCLAT", "SC"]
            assert getattr(resp, "latest_date") == "2026-11-28"
    finally:
        set_backend(None)
        set_cause_list_store(None)
        clear_cause_list_bucket_cache()


def test_cause_list_refresh_workflow_valid() -> None:
    wf_path = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "cause-list-refresh.yml"
    assert wf_path.is_file()
    data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    # PyYAML parses `on:` as boolean True if unquoted, or "on"
    on_block = data.get("on") or data.get(True)
    assert isinstance(on_block, dict)
    assert "workflow_dispatch" in on_block
    assert on_block["schedule"] == [{"cron": "30 0 * * 1-6"}]
    raw_text = wf_path.read_text(encoding="utf-8")
    assert "nyaya-ingest sync-cause-lists" in raw_text
    assert "--publish-bucket" in raw_text
    assert "NYAYA_BUCKET_" in raw_text


def test_fetch_bucket_cause_lists_text_httpx_and_offline_guard(tmp_path: Path) -> None:
    from nyaya.storage.cause_list_store import fetch_bucket_cause_lists_text

    offline_settings = _make_settings(tmp_path, has_bucket=True, offline_only=True)
    assert fetch_bucket_cause_lists_text(offline_settings) is None

    online_settings = _make_settings(tmp_path, has_bucket=True, offline_only=False)
    seen_urls: list[str] = []

    def handler_ok(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        return httpx.Response(200, text='{"court":"SC","cause_list_date":"2026-11-28"}\n')

    text = fetch_bucket_cause_lists_text(
        online_settings, transport=httpx.MockTransport(handler_ok)
    )
    assert text is not None
    assert "2026-11-28" in text
    assert seen_urls == ["https://nyaya-test-bucket.t3.storage.dev/current/cause_lists.jsonl"]

    def handler_404(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="NoSuchKey")

    assert (
        fetch_bucket_cause_lists_text(
            online_settings, transport=httpx.MockTransport(handler_404)
        )
        is None
    )


def test_parse_cause_list_pdf_text_multiline_and_dmy_date() -> None:
    from nyaya.ingest.fetchers.cause_lists import parse_cause_list_pdf_text

    sample = """
    HIGH COURT OF KARNATAKA
    CAUSE LIST FOR 28.11.2026
    COURT HALL NO. 3
    CORAM: HON'BLE JUSTICE M. NAGAPRASANNA
    7. W.P. 2201/2026
       TechNova Pvt Ltd v. State of Karnataka
       Adv. A. Kulkarni; Adv. R. Hegde
       For Hearing
    """
    entries = parse_cause_list_pdf_text(
        sample,
        court="KAR",
        source_url="https://judiciary.karnataka.gov.in/consolidatedCauselist/dwdconsolidation.pdf",
    )
    assert len(entries) == 1
    e = entries[0]
    assert e.cause_list_date == "2026-11-28"
    assert e.bench == "COURT HALL NO. 3"
    assert "M. NAGAPRASANNA" in (e.judge or "")
    assert e.item_number == "7"
    assert e.case_number == "W.P. 2201/2026"
    assert e.parties == "TechNova Pvt Ltd v. State of Karnataka"
    assert e.advocates == ["Adv. A. Kulkarni", "Adv. R. Hegde"]
    assert e.purpose == "For Hearing"


def test_get_cause_list_empty_backend_falls_back_to_bucket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    from nyaya.storage.cause_list_store import clear_cause_list_bucket_cache
    from nyaya.tools.get_cause_list import get_cause_list, set_cause_list_store

    clear_cause_list_bucket_cache()
    set_cause_list_store(None)
    settings = _make_settings(tmp_path, has_bucket=True, offline_only=False)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    gcl_mod = importlib.import_module("nyaya.tools.get_cause_list")
    monkeypatch.setattr(gcl_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(
        "nyaya.storage.cause_list_store.fetch_bucket_cause_lists_text",
        lambda _s: json.dumps(
            {
                "court": "KAR",
                "cause_list_date": "2026-11-28",
                "case_number": "W.P. 55/2026",
                "parties": "Empty Backend Fallback v. State",
                "source_url": "https://judiciary.karnataka.gov.in/entire_causelist.php",
            }
        )
        + "\n",
    )
    set_backend(InMemoryCorpusBackend(cause_lists=[]))
    try:
        resp = get_cause_list(court="KAR")
        assert resp.returned == 1
        assert resp.entries[0].case_number == "W.P. 55/2026"
    finally:
        set_backend(None)
        set_cause_list_store(None)
        clear_cause_list_bucket_cache()


def test_fetcher_identity_encoding_bad_gzip_raw_deflate_404_and_robots_policy(
    tmp_path: Path,
) -> None:
    import gzip
    import zlib

    from nyaya.ingest.fetchers.cause_lists import CauseListPortalFetcher

    nclat_pdf = _make_minimal_pdf(
        [
            "NATIONAL COMPANY LAW APPELLATE TRIBUNAL",
            "Date: 2026-12-20",
            "1  Comp. App. (AT) (Ins) No. 99/2026  Acme v. Zenith  Adv. R. Verma  For Orders",
        ]
    )
    ngt_pdf = _make_minimal_pdf(
        [
            "NATIONAL GREEN TRIBUNAL",
            "Date: 2026-12-20",
            "1  O.A. 55/2026  Green Trust v. State Board  Adv. M. Sen  For Hearing",
        ]
    )
    seen_accept_encodings: list[str | None] = []
    fetched_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_accept_encodings.append(request.headers.get("accept-encoding"))
        host = request.url.host or ""
        path = request.url.path
        if path == "/robots.txt":
            if host == "www.sci.gov.in":
                return httpx.Response(200, text="User-agent: *\nDisallow: /cause-list/\n")
            if host == "judiciary.karnataka.gov.in":
                return httpx.Response(403, text="Forbidden")
            if host == "nclt.gov.in":
                return httpx.Response(200, text="User-agent: *\nDisallow: /all-cause-list\n")
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")

        fetched_paths.append(f"{host}{path}")

        # NCLAT: lying Content-Encoding: gzip on uncompressed HTML AND PDF
        # Use stream=httpx.ByteStream(...) to simulate raw wire bytes before httpx decodes.
        if host == "nclat.nic.in":
            if path == "/cause-list":
                raw_html = (
                    b'<html><body><a href="/sites/default/files/2026-12/daily.pdf">Daily</a></body></html>'
                )
                return httpx.Response(
                    200,
                    stream=httpx.ByteStream(raw_html),
                    headers={"content-type": "text/html", "content-encoding": "gzip"},
                )
            if path == "/sites/default/files/2026-12/daily.pdf":
                return httpx.Response(
                    200,
                    stream=httpx.ByteStream(nclat_pdf),
                    headers={"content-type": "application/pdf", "content-encoding": "gzip"},
                )

        # NGT: raw deflate (no zlib header) HTML + valid gzip PDF
        if host == "www.greentribunal.gov.in":
            if path == "/":
                raw_html = (
                    b'<html><body><a href="/sites/default/files/ngt_daily.pdf">NGT Daily</a></body></html>'
                )
                comp = zlib.compressobj(wbits=-zlib.MAX_WBITS)
                raw_deflate = comp.compress(raw_html) + comp.flush()
                return httpx.Response(
                    200,
                    stream=httpx.ByteStream(raw_deflate),
                    headers={"content-type": "text/html", "content-encoding": "deflate"},
                )
            if path == "/sites/default/files/ngt_daily.pdf":
                return httpx.Response(
                    200,
                    stream=httpx.ByteStream(gzip.compress(ngt_pdf)),
                    headers={"content-type": "application/pdf", "content-encoding": "gzip"},
                )

        # BHC: 404 Not Found
        if host == "bombayhighcourt.gov.in":
            return httpx.Response(404, text="Not Found")

        # DHC: empty HTML ok
        if host == "delhihighcourt.nic.in":
            return httpx.Response(200, text="<html><body></body></html>")

        return httpx.Response(404, text="Not Found")

    fetcher = CauseListPortalFetcher(
        transport=httpx.MockTransport(handler),
        target_date=Date(2026, 12, 20),
    )
    summary = fetcher.sync_all(tmp_path)

    # Every request (including robots.txt) asks for identity encoding.
    assert seen_accept_encodings
    assert all(enc == "identity" for enc in seen_accept_encodings)

    # NCLAT & NGT parsed cleanly despite lying gzip / raw deflate / valid gzip.
    assert summary.by_forum.get("NCLAT", 0) == 1
    assert summary.by_forum.get("NGT", 0) == 1
    assert "NCLAT" not in summary.errors
    assert "NGT" not in summary.errors

    # BHC 404 reported clearly without swallowing or guessing.
    assert "BHC" in summary.errors
    assert "404 Not Found" in summary.errors["BHC"]
    assert "moved" in summary.errors["BHC"]

    # robots.txt strictly honored for SC, KAR, NCLT with clear policy status.
    assert "www.sci.gov.in/cause-list/" not in fetched_paths
    assert "judiciary.karnataka.gov.in/entire_causelist.php" not in fetched_paths
    assert "nclt.gov.in/all-cause-list" not in fetched_paths
    assert "policy=200" in summary.errors["SC"]
    assert "policy=403" in summary.errors["KAR"]
    assert "policy=200" in summary.errors["NCLT"]


def test_decode_response_bytes_rejects_gzip_bomb_and_handles_bad_deflate() -> None:
    import gzip

    from nyaya.ingest.fetchers.cause_lists import _decode_response_bytes

    bomb = gzip.compress(b"A" * 4096)
    with pytest.raises(ValueError, match="max_bytes"):
        _decode_response_bytes(
            bomb,
            "gzip",
            max_bytes=1024,
            url="https://nclat.nic.in/bomb",
        )

    plain = b"<html><body>plain html</body></html>"
    assert (
        _decode_response_bytes(
            plain,
            "deflate",
            max_bytes=1024,
            url="https://www.greentribunal.gov.in/",
        )
        == plain
    )

