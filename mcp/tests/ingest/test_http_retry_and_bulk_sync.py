"""Tests for SafeHttpFetcher exponential-backoff retries, HC S3 prefixes, and resilient bulk sync."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import socket
import ssl
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from nyaya.ingest.cli import _cmd_sync
from nyaya.ingest.fetchers.http import (
    ChecksumMismatchError,
    CircuitOpenError,
    SafeHttpFetcher,
    SecurityError,
)
from nyaya.ingest.lockfile import DEFAULT_LOCKFILE_PATH

_EMPTY_S3_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <IsTruncated>false</IsTruncated>
</ListBucketResult>
"""

_HC_CASE_DETAILS_S3_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <Name>indian-high-court-judgments</Name>
  <IsTruncated>false</IsTruncated>
  <Contents>
    <Key>metadata/parquet_case_details/year=2024/court=7_26/case_details.parquet</Key>
    <LastModified>2026-11-22T00:00:00.000Z</LastModified>
    <ETag>"hc-case-details-2024"</ETag>
    <Size>23</Size>
  </Contents>
</ListBucketResult>
"""


def test_http_fetcher_retries_remote_protocol_error_and_503_with_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("nyaya.ingest.fetchers.http.time.sleep", sleeps.append)

    payload = b"recovered-parquet-payload"
    sha = hashlib.sha256(payload).hexdigest()
    attempts = {"count": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise httpx.RemoteProtocolError(
                "Server disconnected without sending a response.",
                request=req,
            )
        if attempts["count"] == 2:
            return httpx.Response(503, text="Service Unavailable")
        if attempts["count"] == 3:
            raise httpx.ReadTimeout("read timed out", request=req)
        return httpx.Response(200, content=payload)

    fetcher = SafeHttpFetcher(
        allowed_domains=["indian-high-court-judgments.s3.ap-south-1.amazonaws.com"],
        max_retries=4,
        retry_backoff_s=1.0,
        retry_jitter=0.0,
        transport=httpx.MockTransport(handler),
    )

    got = fetcher.fetch_bytes(
        "https://indian-high-court-judgments.s3.ap-south-1.amazonaws.com/metadata/parquet/x.parquet",
        expected_sha256=sha,
    )
    assert got == payload
    assert attempts["count"] == 4
    assert sleeps == [1.0, 2.0, 4.0]


def test_http_fetcher_retries_persistent_failure_then_raises_and_never_retries_security_error(
    tmp_path: Path,
) -> None:
    # 1. Persistent 503 exhausts max_retries and raises HTTPStatusError
    fail_calls = {"count": 0}

    def always_503(_req: httpx.Request) -> httpx.Response:
        fail_calls["count"] += 1
        return httpx.Response(503)

    fetcher = SafeHttpFetcher(
        allowed_domains=["oss-data-in.vaquill.ai"],
        max_retries=2,
        retry_backoff_s=0.0,
        transport=httpx.MockTransport(always_503),
    )
    with pytest.raises(httpx.HTTPStatusError):
        fetcher.fetch_bytes("https://oss-data-in.vaquill.ai/v2026.08.1/SHA256SUMS.json")
    assert fail_calls["count"] == 3

    # 2. 404 is non-retryable -> called once
    calls_404 = {"count": 0}

    def always_404(_req: httpx.Request) -> httpx.Response:
        calls_404["count"] += 1
        return httpx.Response(404)

    fetcher_404 = SafeHttpFetcher(
        allowed_domains=["oss-data-in.vaquill.ai"],
        max_retries=4,
        retry_backoff_s=0.0,
        transport=httpx.MockTransport(always_404),
    )
    with pytest.raises(httpx.HTTPStatusError):
        fetcher_404.fetch_bytes("https://oss-data-in.vaquill.ai/missing.json")
    assert calls_404["count"] == 1

    # 3. SecurityError (cross-domain redirect & SHA mismatch & banned domain) never retries
    sec_calls = {"count": 0}

    def sec_handler(req: httpx.Request) -> httpx.Response:
        sec_calls["count"] += 1
        if req.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://indiankanoon.org/doc/1"})
        return httpx.Response(200, content=b"valid-bytes")

    fetcher_sec = SafeHttpFetcher(
        allowed_domains=["oss-data-in.vaquill.ai"],
        max_retries=4,
        retry_backoff_s=0.0,
        transport=httpx.MockTransport(sec_handler),
    )
    with pytest.raises(SecurityError, match="Cross-domain|Disallowed"):
        fetcher_sec.fetch_bytes("https://oss-data-in.vaquill.ai/redirect")
    assert sec_calls["count"] == 1

    dest_bad = tmp_path / "bad.parquet"
    with pytest.raises(ChecksumMismatchError, match="SHA-256"):
        fetcher_sec.download_to_file(
            "https://oss-data-in.vaquill.ai/ok",
            dest_bad,
            expected_sha256="0" * 64,
        )
    assert sec_calls["count"] == 2
    assert not dest_bad.exists()
    assert not dest_bad.with_suffix(".parquet.part").exists()


def test_http_fetcher_download_to_file_streams_and_retries_remote_protocol_error(
    tmp_path: Path,
) -> None:
    payload = b"streaming-chunk-" * 5000
    sha = hashlib.sha256(payload).hexdigest()
    attempts = {"count": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise httpx.RemoteProtocolError("Server disconnected", request=req)
        return httpx.Response(200, content=payload)

    fetcher = SafeHttpFetcher(
        allowed_domains=["oss-data-in.vaquill.ai"],
        max_retries=3,
        retry_backoff_s=0.0,
        transport=httpx.MockTransport(handler),
    )
    dest = tmp_path / "big.parquet"
    digest = fetcher.download_to_file(
        "https://oss-data-in.vaquill.ai/v2026.08.1/in_central_legislation.parquet",
        dest,
        expected_sha256=sha,
    )
    assert digest == sha
    assert attempts["count"] == 2
    assert dest.read_bytes() == payload
    assert not dest.with_suffix(".parquet.part").exists()


def test_cmd_sync_hc_uses_parquet_case_details_prefix_and_bulk_sync_warns_on_auxiliary_failures(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    lock_raw: dict[str, Any] = yaml.safe_load(DEFAULT_LOCKFILE_PATH.read_text(encoding="utf-8"))
    allowed = list(lock_raw["allowed_domains"])
    central_bytes = b"PAR1-central"
    central_sha = hashlib.sha256(central_bytes).hexdigest()
    seen_s3_prefixes: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        host = req.url.host
        if host == "oss-data-in.vaquill.ai":
            if req.url.path.endswith("SHA256SUMS.json"):
                return httpx.Response(
                    200,
                    content=json.dumps({"in_central_legislation.parquet": central_sha}).encode("utf-8"),
                )
            if req.url.path.endswith("in_central_legislation.parquet"):
                return httpx.Response(200, content=central_bytes)
            return httpx.Response(404)

        if host == "indian-supreme-court-judgments.s3.ap-south-1.amazonaws.com":
            return httpx.Response(200, text=_EMPTY_S3_XML)

        if host == "indian-high-court-judgments.s3.ap-south-1.amazonaws.com":
            if req.url.params.get("list-type") == "2":
                prefix = req.url.params.get("prefix", "")
                seen_s3_prefixes.append(prefix)
                if "metadata/parquet_case_details/" in prefix:
                    return httpx.Response(200, text=_HC_CASE_DETAILS_S3_XML)
                return httpx.Response(200, text=_EMPTY_S3_XML)
            return httpx.Response(200, content=b"HC-CASE-DETAILS-PARQUET")

        # Auxiliary portals fail with 404 or checksum mismatch (disabled broken sources skipped in bulk sync)
        if host == "cdnbbsr.s3waas.gov.in":
            return httpx.Response(200, content=b"wrong-constitution-bytes")
        if host == "digiscr.sci.gov.in":
            return httpx.Response(404)
        if host == "prsindia.org":
            return httpx.Response(200, text="<html><body>Not JSON</body></html>")
        return httpx.Response(404)

    http_fetcher = SafeHttpFetcher(
        allowed_domains=allowed,
        max_retries=1,
        retry_backoff_s=0.0,
        transport=httpx.MockTransport(handler),
    )

    caplog.set_level(logging.WARNING, logger="nyaya.ingest.cli")
    work_dir = tmp_path / "bulk_work"
    rc = _cmd_sync(
        lockfile=DEFAULT_LOCKFILE_PATH,
        work_dir=work_dir,
        tier="all",
        sources="all",
        hc_year_from=2024,
        hc_year_to=2024,
        http_fetcher=http_fetcher,
    )
    assert rc == 0

    # HC synced metadata/parquet/ and metadata/parquet_case_details/, never case_details-mobile/
    assert any("metadata/parquet/year=2024/" in p for p in seen_s3_prefixes)
    assert any("metadata/parquet_case_details/year=2024/" in p for p in seen_s3_prefixes)
    assert not any("case_details-mobile" in p for p in seen_s3_prefixes)
    assert (
        work_dir
        / "raw/indian-high-court-judgments/metadata/parquet_case_details/year=2024/court=7_26/case_details.parquet"
    ).read_bytes() == b"HC-CASE-DETAILS-PARQUET"
    assert (work_dir / "raw/vaquill/v2026.08.1/in_central_legislation.parquet").read_bytes() == central_bytes

    # Enabled auxiliary failure (legislative_constitution checksum mismatch) logged warning without crashing bulk sync
    assert "legislative_constitution" in caplog.text
    # Disabled broken sources were NOT attempted during bulk sources="all"
    assert not (work_dir / "raw/prs_2026_delta").exists()
    assert not (work_dir / "raw/escr_judgments").exists()

    # Explicit single-source failure must still propagate even for disabled sources
    with pytest.raises(httpx.HTTPStatusError):
        _cmd_sync(
            lockfile=DEFAULT_LOCKFILE_PATH,
            work_dir=tmp_path / "single_escr",
            tier="all",
            sources="escr_judgments",
            http_fetcher=http_fetcher,
        )

    with pytest.raises(ChecksumMismatchError):
        _cmd_sync(
            lockfile=DEFAULT_LOCKFILE_PATH,
            work_dir=tmp_path / "single_const",
            tier="all",
            sources="legislative_constitution",
            http_fetcher=http_fetcher,
        )

    # SecurityError (banned domain redirect) must STILL propagate even during sources="all"
    def evil_redirect_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "cdnbbsr.s3waas.gov.in":
            return httpx.Response(302, headers={"Location": "https://indiankanoon.org/doc/99"})
        return handler(req)

    evil_fetcher = SafeHttpFetcher(
        allowed_domains=allowed,
        max_retries=1,
        retry_backoff_s=0.0,
        transport=httpx.MockTransport(evil_redirect_handler),
    )
    with pytest.raises(SecurityError, match="Cross-domain|Disallowed"):
        _cmd_sync(
            lockfile=DEFAULT_LOCKFILE_PATH,
            work_dir=tmp_path / "evil_work",
            tier="all",
            sources="all",
            hc_year_from=2024,
            hc_year_to=2024,
            http_fetcher=evil_fetcher,
        )


def test_cmd_sync_auxiliary_non_banned_security_error_skipped_in_bulk_but_raised_for_single_source(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    lock_raw: dict[str, Any] = yaml.safe_load(DEFAULT_LOCKFILE_PATH.read_text(encoding="utf-8"))
    allowed = list(lock_raw["allowed_domains"])
    central_bytes = b"PAR1-central"
    central_sha = hashlib.sha256(central_bytes).hexdigest()

    def redirect_handler(req: httpx.Request) -> httpx.Response:
        host = req.url.host
        if host == "oss-data-in.vaquill.ai":
            if req.url.path.endswith("SHA256SUMS.json"):
                return httpx.Response(
                    200,
                    content=json.dumps({"in_central_legislation.parquet": central_sha}).encode("utf-8"),
                )
            if req.url.path.endswith("in_central_legislation.parquet"):
                return httpx.Response(200, content=central_bytes)
            return httpx.Response(404)
        if host in (
            "indian-supreme-court-judgments.s3.ap-south-1.amazonaws.com",
            "indian-high-court-judgments.s3.ap-south-1.amazonaws.com",
        ):
            return httpx.Response(200, text=_EMPTY_S3_XML)
        if host == "indiacode.nic.in":
            return httpx.Response(
                301,
                headers={"Location": "https://prsindia.org/handle/123456789/1362"},
            )
        if host == "cdnbbsr.s3waas.gov.in":
            return httpx.Response(
                302,
                headers={"Location": "https://cdn.example-govt.in/COI_2026.pdf"},
            )
        return httpx.Response(404)

    http_fetcher = SafeHttpFetcher(
        allowed_domains=allowed,
        max_retries=1,
        retry_backoff_s=0.0,
        transport=httpx.MockTransport(redirect_handler),
    )

    caplog.set_level(logging.WARNING, logger="nyaya.ingest.cli")
    rc = _cmd_sync(
        lockfile=DEFAULT_LOCKFILE_PATH,
        work_dir=tmp_path / "bulk_redirect_work",
        tier="all",
        sources="all",
        hc_year_from=2024,
        hc_year_to=2024,
        http_fetcher=http_fetcher,
    )
    assert rc == 0
    assert (
        "Skipping auxiliary source legislative_constitution during bulk sync (redirect/domain blocked)"
        in caplog.text
    )

    # Explicit single-source sync (even if disabled in lockfile) must STILL raise SecurityError
    with pytest.raises(SecurityError, match="Cross-domain"):
        _cmd_sync(
            lockfile=DEFAULT_LOCKFILE_PATH,
            work_dir=tmp_path / "single_indiacode",
            tier="all",
            sources="indiacode_central_acts",
            http_fetcher=http_fetcher,
        )

    # Banned host redirect on legislative_constitution must STILL raise SecurityError even in bulk sync
    def banned_redirect_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "cdnbbsr.s3waas.gov.in":
            return httpx.Response(302, headers={"Location": "https://indiankanoon.org/doc/42"})
        return redirect_handler(req)

    banned_fetcher = SafeHttpFetcher(
        allowed_domains=allowed,
        max_retries=1,
        retry_backoff_s=0.0,
        transport=httpx.MockTransport(banned_redirect_handler),
    )
    with pytest.raises(SecurityError, match="Disallowed"):
        _cmd_sync(
            lockfile=DEFAULT_LOCKFILE_PATH,
            work_dir=tmp_path / "bulk_banned_work",
            tier="all",
            sources="all",
            hc_year_from=2024,
            hc_year_to=2024,
            http_fetcher=banned_fetcher,
        )


def test_loader_matches_parquet_case_details_without_double_counting(tmp_path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    from nyaya.ingest.loader import load_staged_ingest_bundle

    work_dir = tmp_path / "loader_work"
    hc_case_details_dir = (
        work_dir
        / "raw"
        / "indian-high-court-judgments"
        / "metadata"
        / "parquet_case_details"
        / "year=2024"
        / "court=7_26"
    )
    hc_case_details_dir.mkdir(parents=True)
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "cnr": "DLHC010999992024",
                    "filing_date": "2024-02-01",
                    "disposal_nature": "Disposed",
                }
            ]
        ),
        hc_case_details_dir / "case_details.parquet",
    )

    bundle = load_staged_ingest_bundle(work_dir)
    assert len(bundle.hc_mobile_rows) == 1
    assert bundle.hc_mobile_rows[0]["cnr"] == "DLHC010999992024"
    assert bundle.hc_web_rows == []


def test_http_fetcher_allows_allowlisted_www_apex_redirects_and_blocks_cross_domain() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "legislative.gov.in" and req.url.path == "/to-www":
            return httpx.Response(302, headers={"Location": "https://www.legislative.gov.in/final"})
        if req.url.host == "www.legislative.gov.in" and req.url.path == "/to-apex":
            return httpx.Response(301, headers={"Location": "https://legislative.gov.in/final"})
        if req.url.host == "legislative.gov.in" and req.url.path == "/to-other-www":
            return httpx.Response(302, headers={"Location": "https://www.indiacode.nic.in/doc"})
        if req.url.host == "legislative.gov.in" and req.url.path == "/to-sub":
            return httpx.Response(302, headers={"Location": "https://api.legislative.gov.in/doc"})
        return httpx.Response(200, content=b"ok-payload")

    # Both apex and www. are allowlisted -> apex <-> www. redirects succeed
    fetcher = SafeHttpFetcher(
        allowed_domains=[
            "legislative.gov.in",
            "www.legislative.gov.in",
            "www.indiacode.nic.in",
            "api.legislative.gov.in",
        ],
        max_retries=1,
        retry_backoff_s=0.0,
        transport=httpx.MockTransport(handler),
    )
    assert fetcher.fetch_bytes("https://legislative.gov.in/to-www") == b"ok-payload"
    assert fetcher.fetch_bytes("https://www.legislative.gov.in/to-apex") == b"ok-payload"

    # Cross-domain or other-subdomain redirects remain strictly blocked even if allowlisted
    with pytest.raises(SecurityError, match="Cross-domain redirect blocked"):
        fetcher.fetch_bytes("https://legislative.gov.in/to-other-www")

    with pytest.raises(SecurityError, match="Cross-domain redirect blocked"):
        fetcher.fetch_bytes("https://legislative.gov.in/to-sub")

    # Redirect to www. is still blocked if www.host is NOT in allowed_domains
    strict_fetcher = SafeHttpFetcher(
        allowed_domains=["legislative.gov.in"],
        max_retries=1,
        retry_backoff_s=0.0,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(SecurityError, match="Disallowed domain"):
        strict_fetcher.fetch_bytes("https://legislative.gov.in/to-www")


def test_http_fetcher_preserves_existing_dest_path_on_error(tmp_path: Path) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"corrupt-new-bytes")

    fetcher = SafeHttpFetcher(
        allowed_domains=["oss-data-in.vaquill.ai"],
        max_retries=1,
        retry_backoff_s=0.0,
        transport=httpx.MockTransport(handler),
    )
    dest = tmp_path / "existing.parquet"
    dest.write_bytes(b"good-existing-bytes")

    with pytest.raises(ChecksumMismatchError):
        fetcher.download_to_file(
            "https://oss-data-in.vaquill.ai/v1/data.parquet",
            dest,
            expected_sha256="f" * 64,
        )
    assert dest.read_bytes() == b"good-existing-bytes"
    assert not dest.with_suffix(".parquet.part").exists()


def test_http_fetcher_fast_fails_permanent_dns_and_tls_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("nyaya.ingest.fetchers.http.time.sleep", sleeps.append)
    calls = {"dns": 0, "tls": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "dns-dead.example.com":
            calls["dns"] += 1
            err = httpx.ConnectError("DNS failed", request=req)
            err.__cause__ = socket.gaierror(-2, "Name or service not known")
            raise err
        calls["tls"] += 1
        err = httpx.ConnectError("TLS failed", request=req)
        err.__cause__ = ssl.SSLCertVerificationError("cert verify failed")
        raise err

    fetcher = SafeHttpFetcher(
        allowed_domains=["dns-dead.example.com", "tls-bad.example.com"],
        max_retries=4,
        retry_backoff_s=1.0,
        circuit_breaker_threshold=10,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(httpx.ConnectError):
        fetcher.fetch_bytes("https://dns-dead.example.com/a")
    with pytest.raises(httpx.ConnectError):
        fetcher.fetch_bytes("https://tls-bad.example.com/b")

    assert calls["dns"] == 1
    assert calls["tls"] == 1
    assert sleeps == []


def test_http_fetcher_retry_after_user_agent_and_circuit_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("nyaya.ingest.fetchers.http.time.sleep", sleeps.append)
    seen_ua: list[str] = []
    attempts = {"ok": 0, "fail": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        seen_ua.append(req.headers.get("User-Agent", ""))
        if req.url.host == "ratelimit.example.com":
            attempts["ok"] += 1
            if attempts["ok"] == 1:
                return httpx.Response(429, headers={"Retry-After": "2"})
            return httpx.Response(200, content=b"ok")
        if req.url.host == "slow.example.com":
            attempts["fail"] += 1
            raise httpx.ReadTimeout("timed out", request=req)
        return httpx.Response(200, content=b"healthy")

    with SafeHttpFetcher(
        allowed_domains=["ratelimit.example.com", "slow.example.com", "healthy.example.com"],
        max_retries=1,
        retry_backoff_s=0.1,
        circuit_breaker_threshold=3,
        transport=httpx.MockTransport(handler),
    ) as fetcher:
        assert fetcher.timeout.connect == 10.0
        assert fetcher.timeout.read == 30.0
        assert fetcher.fetch_bytes("https://ratelimit.example.com/data") == b"ok"
        assert any(s >= 2.0 for s in sleeps)
        assert seen_ua[0].startswith("NyayaMCP-Ingest/2.2")

        # 3 consecutive failing URLs trip circuit breaker on slow.example.com
        for idx in range(3):
            with pytest.raises(httpx.ReadTimeout):
                fetcher.fetch_bytes(f"https://slow.example.com/u{idx}")
        calls_before = attempts["fail"]
        with pytest.raises(CircuitOpenError):
            fetcher.fetch_bytes("https://slow.example.com/u4")
        assert attempts["fail"] == calls_before

        # Healthy host unaffected
        assert fetcher.fetch_bytes("https://healthy.example.com/ok") == b"healthy"


def test_http_fetcher_allows_cdn_redirects_while_blocking_banned_hosts() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "huggingface.co" and req.url.path == "/file":
            return httpx.Response(302, headers={"Location": "https://cdn-lfs-us-1.hf.co/blob/1"})
        if req.url.host == "www.dropbox.com" and req.url.path == "/dl":
            return httpx.Response(302, headers={"Location": "https://uc12.dl.dropboxusercontent.com/cd/file"})
        if req.url.host == "archive.org" and req.url.path == "/item":
            return httpx.Response(302, headers={"Location": "https://ia803108.us.archive.org/15/item.txt"})
        if req.url.host == "archive.org" and req.url.path == "/evil":
            return httpx.Response(302, headers={"Location": "https://indiankanoon.org/doc/1"})
        return httpx.Response(200, content=req.url.host.encode("utf-8"))

    fetcher = SafeHttpFetcher(
        allowed_domains=["huggingface.co", "www.dropbox.com", "archive.org"],
        max_retries=1,
        retry_backoff_s=0.0,
        transport=httpx.MockTransport(handler),
    )
    assert fetcher.fetch_bytes("https://huggingface.co/file") == b"cdn-lfs-us-1.hf.co"
    assert fetcher.fetch_bytes("https://www.dropbox.com/dl") == b"uc12.dl.dropboxusercontent.com"
    assert fetcher.fetch_bytes("https://archive.org/item") == b"ia803108.us.archive.org"
    with pytest.raises(SecurityError):
        fetcher.fetch_bytes("https://archive.org/evil")


def test_other_fetchers_hardening_regressions(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from nyaya.ingest.fetchers.cad_official import CadOfficialFetcher
    from nyaya.ingest.fetchers.cause_lists import (
        _ALLOWED_PORTAL_HOSTS,
        CauseListPortalFetcher,
        CauseListPortalSpec,
    )
    from nyaya.ingest.fetchers.official_statutes import (
        OfficialStatutesFetcher,
        _read_structured_files,
    )
    from nyaya.ingest.fetchers.research_packs import ResearchPacksFetcher
    from nyaya.ingest.fetchers.tribunal_backfill import TribunalBackfillFetcher
    from nyaya.ingest.fetchers.tribunals_regulators import _court_lookup

    # 1. official_statutes.py: reject HTML error page on .json and survive JSONDecodeError
    def html_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>Maintenance</body></html>", headers={"Content-Type": "text/html"})

    off_fetcher = OfficialStatutesFetcher(
        http_fetcher=SafeHttpFetcher(
            allowed_domains=["prsindia.org"],
            max_retries=0,
            transport=httpx.MockTransport(html_handler),
        )
    )
    dest_dir = tmp_path / "prs"
    dest_dir.mkdir()
    existing_json = dest_dir / "prs_2026_delta.json"
    existing_json.write_text('[{"act_id":"a","ref":"1","text":"ok"}]', encoding="utf-8")
    with pytest.raises(ValueError, match="HTML|JSON"):
        off_fetcher.fetch_source("prs_2026_delta", dest_dir=dest_dir, verify_sha256=False)
    assert json.loads(existing_json.read_text(encoding="utf-8"))[0]["act_id"] == "a"

    bad_json_dir = tmp_path / "bad_json"
    bad_json_dir.mkdir()
    (bad_json_dir / "broken.json").write_text("{not valid json", encoding="utf-8")
    assert _read_structured_files(bad_json_dir) == []

    # 2. research_packs.py: sync_ddl_archive deletes .zip archive after extraction
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("cases_2015.csv", "case_id,year\n1,2015\n")
    zip_bytes = zip_buf.getvalue()
    rp_fetcher = ResearchPacksFetcher(
        http_fetcher=SafeHttpFetcher(
            allowed_domains=["www.dropbox.com"],
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=zip_bytes)),
        )
    )
    rp_work = tmp_path / "rp"
    rp_fetcher.sync_ddl_archive(work_dir=rp_work, extract_zip=True)
    assert (rp_work / "raw/ddl_81m/cases_2015.csv").is_file()
    assert not (rp_work / "raw/ddl_81m/ddl_81m_bundle.zip").exists()

    # 3. cad_official.py: JSONL starting with '{' + preserve non-empty JSONL on total failure
    jsonl_payload = (
        b'{"volume":"I","sitting_date":"1946-12-09","speaker":"Mr. President","text":"Opening."}\n'
        b'{"volume":"I","sitting_date":"1946-12-10","speaker":"Dr. Sinha","text":"Draft Article 1."}\n'
    )

    def cad_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/metadata/item1":
            return httpx.Response(200, json={"files": [{"name": "debates.jsonl"}]})
        if req.url.path.endswith("/debates.jsonl"):
            return httpx.Response(200, content=jsonl_payload)
        return httpx.Response(500)

    cad_fetcher = CadOfficialFetcher(
        http_fetcher=SafeHttpFetcher(
            allowed_domains=["archive.org"],
            max_retries=0,
            transport=httpx.MockTransport(cad_handler),
        ),
        volume_items={"I": "item1"},
    )
    recs = cad_fetcher.fetch_volume_records("I", "item1")
    assert len(recs) == 2

    cad_fail_dir = tmp_path / "cad_fail"
    existing_cad = cad_fail_dir / "raw/cad_debates/cad_volumes_1_12.jsonl"
    existing_cad.parent.mkdir(parents=True)
    existing_cad.write_text('{"debate_id":"keep-me"}\n', encoding="utf-8")
    failing_cad = CadOfficialFetcher(
        http_fetcher=SafeHttpFetcher(
            allowed_domains=["archive.org"],
            max_retries=0,
            transport=httpx.MockTransport(lambda _r: httpx.Response(503)),
        ),
        volume_items={"I": "item1"},
    )
    failing_cad.sync_all_volumes(cad_fail_dir)
    assert "keep-me" in existing_cad.read_text(encoding="utf-8")

    # 4. tribunal_backfill.py: _audit_robots handles ssl.SSLError & streaming max_bytes enforced
    def tb_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            raise ssl.SSLError("robots TLS error")
        return httpx.Response(200, content=b"x" * 200)

    tb_fetcher = TribunalBackfillFetcher(
        transport=httpx.MockTransport(tb_handler),
        retry_backoff_s=0.0,
    )
    with tb_fetcher._client() as client:
        # A robots.txt fetch error fails closed for that host.
        assert tb_fetcher._audit_robots(client, "https://nclat.nic.in/daily-order") is False
        assert "error:SSLError" in tb_fetcher.robots_audited.get("nclat.nic.in", "")
        with pytest.raises(ValueError, match="max_bytes"):
            tb_fetcher._get_checked(client, "https://nclat.nic.in/daily-order", max_bytes=50)

    # 5. tribunals_regulators.py: _court_lookup is cached with lru_cache(maxsize=1)
    assert hasattr(_court_lookup, "cache_info")
    assert _court_lookup.cache_info().maxsize == 1

    # 6. cause_lists.py: efiling.nclat.gov.in allowed, legacy TLS warning, non-overwrite on total failure
    assert "efiling.nclat.gov.in" in _ALLOWED_PORTAL_HOSTS
    cl_work = tmp_path / "cl_work"
    cl_out = cl_work / "raw/cause_lists/cause_lists.jsonl"
    cl_out.parent.mkdir(parents=True)
    cl_out.write_text('{"court":"SC","case_number":"keep"}\n', encoding="utf-8")

    def cl_tls_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        raise ssl.SSLError("UNSAFE_LEGACY_RENEGOTIATION_DISABLED")

    cl_fetcher = CauseListPortalFetcher(
        transport=httpx.MockTransport(cl_tls_handler),
        max_retries=0,
        retry_backoff_s=0.0,
    )
    with caplog.at_level(logging.WARNING):
        cl_summary = cl_fetcher.sync_all(
            cl_work,
            portals=[CauseListPortalSpec(court="DHC", name="DHC", url="https://delhihighcourt.nic.in/web/cause-lists/cause-list")],
        )
    assert cl_summary.total_entries == 0
    assert "legacy TLS renegotiation" in caplog.text.lower() or "renegotiation" in caplog.text.lower()
    assert "keep" in cl_out.read_text(encoding="utf-8")
