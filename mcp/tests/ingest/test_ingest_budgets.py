"""Regression tests for ingest resource budgets, feed bounds and source pins.

Covers:
- F11: cause-list portal/run wall-clock budgets checked while streaming/parsing.
- F16: bounded HTML/JSON cause-list bodies, entry counts and field lengths.
- F26: pinned DDL 81M archive digest (verify / fail closed / explicit update).
- F27: pinned Archive.org CAD transcript digests (verify / fail closed / update).
- F37: SafeHttpFetcher request deadline, retry budget and Retry-After cap.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from nyaya.ingest.fetchers.cad_official import CadOfficialFetcher
from nyaya.ingest.fetchers.cause_lists import (
    CauseListPortalFetcher,
    CauseListPortalSpec,
    _bound_feed_payload,
    _PortalBudgetExceeded,
)
from nyaya.ingest.fetchers.http import (
    ChecksumMismatchError,
    RequestBudgetExceeded,
    SafeHttpFetcher,
    SecurityError,
)
from nyaya.ingest.fetchers.research_packs import ResearchPacksFetcher
from nyaya.ingest.lockfile import DEFAULT_LOCKFILE_PATH, load_and_validate_lockfile
from nyaya.ingest.state import IngestState


def _load_raw_lockfile() -> dict[str, Any]:
    raw = yaml.safe_load(DEFAULT_LOCKFILE_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def _source(raw: dict[str, Any], source_id: str) -> dict[str, Any]:
    for item in raw["sources"]:
        if item.get("id") == source_id:
            return item
    raise AssertionError(f"source {source_id!r} missing from lockfile")


def _write_lockfile(tmp_path: Path, raw: dict[str, Any]) -> Path:
    path = tmp_path / "sources.lock.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# F37 - SafeHttpFetcher deadline / retry budget / Retry-After cap
# --------------------------------------------------------------------------- #


def test_safe_http_fetcher_caps_retry_after_and_total_retry_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("nyaya.ingest.fetchers.http.time.sleep", sleeps.append)
    calls = {"count": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        # A hostile upstream asks for an hour on every attempt.
        return httpx.Response(503, headers={"Retry-After": "3600"})

    fetcher = SafeHttpFetcher(
        allowed_domains=["oss-data-in.vaquill.ai"],
        max_retries=10,
        retry_backoff_s=1.0,
        retry_jitter=0.0,
        request_deadline_s=None,
        retry_budget_s=5.0,
        max_retry_sleep_s=2.0,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(RequestBudgetExceeded):
        fetcher.fetch_bytes("https://oss-data-in.vaquill.ai/v2026.08.1/pack.parquet")

    assert calls["count"] < 11  # retry budget stopped the loop early
    assert max(sleeps) <= 2.0  # Retry-After was capped
    assert sum(sleeps) <= 5.0  # total retry sleep budget was respected


def test_safe_http_fetcher_request_deadline_aborts_slow_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        clock["t"] += 0.25
        return clock["t"]

    monkeypatch.setattr("nyaya.ingest.fetchers.http.time.monotonic", fake_monotonic)

    class _TrickleStream(httpx.SyncByteStream):
        def __init__(self) -> None:
            self.emitted = 0

        def __iter__(self) -> Any:
            for _ in range(50):
                self.emitted += 1
                yield b"x" * 64

    stream = _TrickleStream()
    calls = {"count": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(200, stream=stream)

    fetcher = SafeHttpFetcher(
        allowed_domains=["oss-data-in.vaquill.ai"],
        max_retries=5,
        retry_backoff_s=0.0,
        request_deadline_s=0.6,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(RequestBudgetExceeded):
        fetcher.fetch_bytes("https://oss-data-in.vaquill.ai/big.bin")

    # The deadline fired mid-stream and was not retried.
    assert calls["count"] == 1
    assert stream.emitted >= 1


# --------------------------------------------------------------------------- #
# F11 - cause-list portal budget checks while streaming and parsing
# --------------------------------------------------------------------------- #


def test_cause_list_stream_budget_is_checked_per_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"t": 100.0}

    def fake_monotonic() -> float:
        clock["t"] += 0.2
        return clock["t"]

    monkeypatch.setattr("nyaya.ingest.fetchers.cause_lists.time.monotonic", fake_monotonic)

    class _TrickleStream(httpx.SyncByteStream):
        def __iter__(self) -> Any:
            for _ in range(100):
                yield b"<tr><td>x</td></tr>"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if req.url.host == "www.sci.gov.in":
            return httpx.Response(200, stream=_TrickleStream())
        return httpx.Response(404)

    fetcher = CauseListPortalFetcher(
        transport=httpx.MockTransport(handler),
        portal_budget_s=1.0,
        run_budget_s=1000.0,
    )
    # A short, explicit deadline makes the trickle cross the budget mid-body.
    fetcher._deadline = 100.6

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        with pytest.raises(_PortalBudgetExceeded):
            fetcher._stream_checked_once(
                client,
                "https://www.sci.gov.in/cause-list/",
                initial_host="www.sci.gov.in",
                max_bytes=1024 * 1024,
            )


def test_cause_list_sync_records_budget_failure_and_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nyaya.models import CauseListEntry

    fetcher = CauseListPortalFetcher(
        transport=httpx.MockTransport(lambda _req: httpx.Response(404)),
    )
    seen: list[str] = []

    def fake_fetch_portal(_client: httpx.Client, portal: CauseListPortalSpec) -> list[CauseListEntry]:
        seen.append(portal.court)
        if portal.court == "SC":
            raise _PortalBudgetExceeded("portal wall-clock budget exceeded")
        return [
            CauseListEntry(
                court=portal.court,
                cause_list_date="2026-01-01",
                case_number="W.P. 1/2026",
            )
        ]

    monkeypatch.setattr(fetcher, "_fetch_portal", fake_fetch_portal)
    portals = (
        CauseListPortalSpec(
            court="SC", name="Supreme Court", url="https://www.sci.gov.in/cause-list/"
        ),
        CauseListPortalSpec(
            court="DHC",
            name="Delhi High Court",
            url="https://delhihighcourt.nic.in/web/cause-lists/cause-list",
        ),
    )

    summary = fetcher.sync_all(tmp_path, portals=portals)

    assert seen == ["SC", "DHC"]  # the slow portal did not stop the run
    assert "SC" in summary.errors
    assert summary.by_forum.get("DHC") == 1
    assert summary.total_entries == 1


# --------------------------------------------------------------------------- #
# F16 - bounded HTML/JSON feed parsing
# --------------------------------------------------------------------------- #


def test_cause_list_json_feed_is_bounded_in_entries_and_fields() -> None:
    rows = [
        {
            "case_number": "W.P. " + "9" * 500,
            "parties": "A v. B",
            "advocates": ["x" * 1000] * 100,
        }
        for _ in range(40)
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, json=rows)

    fetcher = CauseListPortalFetcher(
        transport=httpx.MockTransport(handler),
        max_feed_entries=3,
    )
    portal = CauseListPortalSpec(
        court="SC", name="Supreme Court", url="https://www.sci.gov.in/cause-list/"
    )
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        entries = fetcher._fetch_portal(client, portal)

    assert len(entries) == 3
    assert len(entries[0].case_number or "") <= 128
    assert len(entries[0].advocates) <= 32
    assert all(len(a) <= 256 for a in entries[0].advocates)


def test_cause_list_oversized_feed_is_rejected_before_parse() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, text="<html><body>" + "x" * 4096 + "</body></html>")

    fetcher = CauseListPortalFetcher(
        transport=httpx.MockTransport(handler),
        max_feed_bytes=1024,
    )
    portal = CauseListPortalSpec(
        court="SC", name="Supreme Court", url="https://www.sci.gov.in/cause-list/"
    )
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        with pytest.raises(ValueError, match="exceeded"):
            fetcher._fetch_portal(client, portal)


def test_bound_feed_payload_truncates_html_rows_and_jsonl() -> None:
    html = "<table><tr><th>Case</th></tr>" + "<tr><td>W.P. 1/2026</td></tr>" * 50
    bounded_html = _bound_feed_payload(html, max_entries=5, max_bytes=10**6)
    assert isinstance(bounded_html, str)
    assert bounded_html.count("<tr") <= 6

    jsonl = "\n".join(json.dumps({"case_number": f"W.P. {i}/2026"}) for i in range(50))
    bounded_jsonl = _bound_feed_payload(jsonl, max_entries=4, max_bytes=10**6)
    assert isinstance(bounded_jsonl, str)
    assert len([line for line in bounded_jsonl.splitlines() if line.strip()]) == 4


# --------------------------------------------------------------------------- #
# F26 - DDL 81M archive digest pin
# --------------------------------------------------------------------------- #


def _ddl_zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("cases.csv", "case_id,cnr\n1,MHAU020000012015\n")
    return buf.getvalue()


def _ddl_lockfile(tmp_path: Path, *, digest: str | None) -> Path:
    raw = _load_raw_lockfile()
    entry = _source(raw, "ddl_81m")
    if digest is None:
        entry.pop("archive_sha256", None)
    else:
        entry["archive_sha256"] = digest
    return _write_lockfile(tmp_path, raw)


def _ddl_fetcher(
    lock_path: Path,
    payload: bytes,
    *,
    calls: list[str] | None = None,
    state: IngestState | None = None,
) -> ResearchPacksFetcher:
    def handler(req: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(str(req.url))
        return httpx.Response(200, content=payload)

    http = SafeHttpFetcher(
        allowed_domains=["www.dropbox.com"],
        request_deadline_s=None,
        transport=httpx.MockTransport(handler),
    )
    return ResearchPacksFetcher(http_fetcher=http, lockfile=lock_path, state=state)


_DDL_URL = "https://www.dropbox.com/sh/hkcde3z2l1h9mq1/ddl_81m_bundle.zip?dl=1"


def test_ddl_archive_verifies_configured_digest(tmp_path: Path) -> None:
    payload = _ddl_zip_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    lock_path = _ddl_lockfile(tmp_path, digest=digest)
    fetcher = _ddl_fetcher(lock_path, payload)

    result = fetcher.sync_ddl_archive(work_dir=tmp_path / "work", url=_DDL_URL)

    assert result.sha256 == digest
    extracted = tmp_path / "work" / "raw" / "ddl_81m" / "cases.csv"
    assert extracted.is_file()
    assert not (tmp_path / "work" / "raw" / "ddl_81m" / "ddl_81m_bundle.zip").exists()


def test_ddl_archive_digest_mismatch_fails_closed(tmp_path: Path) -> None:
    payload = _ddl_zip_bytes()
    lock_path = _ddl_lockfile(tmp_path, digest="0" * 64)
    fetcher = _ddl_fetcher(lock_path, payload)

    with pytest.raises(ChecksumMismatchError):
        fetcher.sync_ddl_archive(work_dir=tmp_path / "work", url=_DDL_URL)


def test_ddl_archive_pin_required_rejects_unpinned_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NYAYA_REQUIRE_SOURCE_PINS", "1")
    monkeypatch.delenv("NYAYA_UPDATE_SOURCE_PINS", raising=False)
    lock_path = _ddl_lockfile(tmp_path, digest=None)
    calls: list[str] = []
    fetcher = _ddl_fetcher(lock_path, _ddl_zip_bytes(), calls=calls)

    with pytest.raises(SecurityError, match="archive_sha256"):
        fetcher.sync_ddl_archive(work_dir=tmp_path / "work", url=_DDL_URL)
    assert calls == []  # failed closed before any network access


def test_ddl_archive_update_pins_records_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NYAYA_UPDATE_SOURCE_PINS", "1")
    monkeypatch.delenv("NYAYA_REQUIRE_SOURCE_PINS", raising=False)
    payload = _ddl_zip_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    lock_path = _ddl_lockfile(tmp_path, digest=None)
    state = IngestState(tmp_path / "state.sqlite")
    try:
        fetcher = _ddl_fetcher(lock_path, payload, state=state)
        result = fetcher.sync_ddl_archive(
            work_dir=tmp_path / "work", url=_DDL_URL, update_pins=True
        )
        assert result.sha256 == digest
        assert state.has_artifact_changed("ddl_81m", "ddl_81m_bundle.zip", sha256=digest) is False
    finally:
        state.close()

    reloaded = load_and_validate_lockfile(lock_path)
    assert reloaded.get_source("ddl_81m").archive_sha256 == digest


# --------------------------------------------------------------------------- #
# F27 - CAD Archive.org transcript digest pins
# --------------------------------------------------------------------------- #

_CAD_ITEM = "eparlib.nic.in.760449"
_CAD_FNAME = "cad_vol_01_djvu.txt"
_CAD_TRANSCRIPT = (
    b"Monday, 9th December, 1946\n"
    b"Dr. Sachchidananda Sinha: I welcome all members to the Constituent Assembly.\n"
)


def _cad_lockfile(tmp_path: Path, *, digest: str | None) -> Path:
    raw = _load_raw_lockfile()
    entry = _source(raw, "cad_debates")
    if digest is None:
        entry["file_sha256"] = {}
    else:
        entry["file_sha256"] = {f"{_CAD_ITEM}/{_CAD_FNAME}": digest}
    return _write_lockfile(tmp_path, raw)


def _cad_fetcher(
    lock_path: Path,
    *,
    transcript: bytes = _CAD_TRANSCRIPT,
    calls: list[str] | None = None,
    state: IngestState | None = None,
) -> CadOfficialFetcher:
    def handler(req: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(str(req.url))
        if req.url.host == "archive.org" and req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if req.url.host == "archive.org" and req.url.path == f"/metadata/{_CAD_ITEM}":
            return httpx.Response(
                200,
                json={
                    "server": "ia803108.us.archive.org",
                    "dir": f"/15/items/{_CAD_ITEM}",
                    "files": [{"name": _CAD_FNAME, "format": "DjVuTXT"}],
                },
            )
        if req.url.host == "ia803108.us.archive.org":
            if req.url.path == "/robots.txt":
                return httpx.Response(404)
            if req.url.path.endswith(_CAD_FNAME):
                return httpx.Response(200, content=transcript)
        return httpx.Response(404)

    http = SafeHttpFetcher(
        allowed_domains=["archive.org"],
        request_deadline_s=None,
        transport=httpx.MockTransport(handler),
    )
    return CadOfficialFetcher(
        http_fetcher=http,
        volume_items={"I": _CAD_ITEM},
        lockfile=lock_path,
        state=state,
    )


def test_cad_transcript_verifies_configured_digest(tmp_path: Path) -> None:
    digest = hashlib.sha256(_CAD_TRANSCRIPT).hexdigest()
    lock_path = _cad_lockfile(tmp_path, digest=digest)
    calls: list[str] = []
    fetcher = _cad_fetcher(lock_path, calls=calls)

    result = fetcher.sync_all_volumes(tmp_path / "work")

    assert result.record_count > 0
    assert result.volumes == ["I"]
    assert any(_CAD_FNAME in url for url in calls)


def test_cad_transcript_digest_mismatch_fails_closed(tmp_path: Path) -> None:
    lock_path = _cad_lockfile(tmp_path, digest="0" * 64)
    fetcher = _cad_fetcher(lock_path)

    with pytest.raises(ChecksumMismatchError):
        fetcher.sync_all_volumes(tmp_path / "work")


def test_cad_transcript_pin_required_rejects_unpinned_item(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NYAYA_REQUIRE_SOURCE_PINS", "1")
    monkeypatch.delenv("NYAYA_UPDATE_SOURCE_PINS", raising=False)
    lock_path = _cad_lockfile(tmp_path, digest=None)
    calls: list[str] = []
    fetcher = _cad_fetcher(lock_path, calls=calls)

    with pytest.raises(SecurityError, match="sha256 pin"):
        fetcher.sync_all_volumes(tmp_path / "work")
    assert not any(_CAD_FNAME in url for url in calls)  # no transcript download


def test_cad_transcript_update_pins_records_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NYAYA_UPDATE_SOURCE_PINS", "1")
    monkeypatch.delenv("NYAYA_REQUIRE_SOURCE_PINS", raising=False)
    digest = hashlib.sha256(_CAD_TRANSCRIPT).hexdigest()
    lock_path = _cad_lockfile(tmp_path, digest=None)
    state = IngestState(tmp_path / "cad_state.sqlite")
    try:
        fetcher = _cad_fetcher(lock_path, state=state)
        result = fetcher.sync_all_volumes(tmp_path / "work", update_pins=True)
        assert result.record_count > 0
        assert (
            state.has_artifact_changed(
                "cad_debates", f"{_CAD_ITEM}/{_CAD_FNAME}", sha256=digest
            )
            is False
        )
    finally:
        state.close()

    reloaded = load_and_validate_lockfile(lock_path)
    assert (
        reloaded.get_source("cad_debates").file_sha256[f"{_CAD_ITEM}/{_CAD_FNAME}"]
        == digest
    )
