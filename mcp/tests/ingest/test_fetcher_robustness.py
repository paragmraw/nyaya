"""Regression tests for ingest fetcher robustness and supply-chain pinning.

Covers W14 hardening (F39, F63, F65, F66, F79, F82, F83, F86):
- non-scalar ``year`` rows are skipped instead of aborting a sync;
- lone surrogates in a JSON cause-list feed cannot abort the JSONL write;
- a malformed port/link is isolated to its portal;
- zip bombs are rejected by ratio / per-member / total / member-count caps;
- an endless robots.txt body is bounded;
- an attacker Retry-After is capped and later portals still run;
- a swapped Vaquill pack fails against the lockfile pin;
- an enabled pin-managed source without a pin fails the CI pin check.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import subprocess
import sys
import zipfile
from datetime import date as Date
from pathlib import Path

import httpx
import pytest
import yaml

from nyaya.ingest.fetchers.cause_lists import (
    MAX_ROBOTS_BYTES,
    CauseListPortalFetcher,
    CauseListPortalSpec,
    _validate_portal_url,
)
from nyaya.ingest.fetchers.http import SafeHttpFetcher, SecurityError
from nyaya.ingest.fetchers.research_packs import ResearchPacksFetcher
from nyaya.ingest.fetchers.tribunal_backfill import (
    TribunalBackfillFetcher,
    _validate_url,
)
from nyaya.ingest.fetchers.vaquill import VaquillFetcher
from nyaya.ingest.lockfile import (
    DEFAULT_LOCKFILE_PATH,
    Lockfile,
    SourceEntry,
    load_and_validate_lockfile,
)
from nyaya.ingest.state import IngestState

MCP_ROOT = Path(__file__).resolve().parents[2]
VERIFY_PINS_SCRIPT = MCP_ROOT / "scripts" / "verify_source_pins.py"


# ---------------------------------------------------------------------------
# F39: non-scalar year must not raise TypeError / abort the sync
# ---------------------------------------------------------------------------
def test_non_scalar_year_is_skipped_not_raised() -> None:
    from nyaya.ingest.fetchers.tribunal_backfill import (
        TribunalBackfillFetcher as Fetcher,
    )

    row = {"id": "x", "title": "Sample v. State", "text": "body", "year": [2024]}
    nyaya = Fetcher._normalize_nyayaanumana_row(row, dataset_id="ds", idx=1)
    assert nyaya["year"] is None

    iltur = Fetcher._normalize_iltur_row(row, split_path="bail/x.parquet", idx=1)
    assert iltur["year"] is None

    overthelex = Fetcher._normalize_overthelex_row(
        row, split_path="fixture", trib_aliases={}
    )
    assert overthelex["year"] is None

    dict_year = Fetcher._normalize_nyayaanumana_row(
        {"id": "y", "text": "t", "year": {"bad": 1}}, dataset_id="ds", idx=2
    )
    assert dict_year["year"] is None


def test_non_scalar_year_row_does_not_abort_iltur_sync(tmp_path: Path) -> None:
    import io

    import pyarrow as pa
    import pyarrow.parquet as pq

    from nyaya.ingest.fetchers.tribunal_backfill import TribunalBackfillFetcher

    def parquet(rows: list[dict[str, object]]) -> bytes:
        buf = io.BytesIO()
        pq.write_table(pa.Table.from_pylist(rows), buf)
        return buf.getvalue()

    bad = parquet([{"id": "bad", "title": "Bad v. State", "text": "t", "year": [2024]}])
    good = parquet([{"id": "good", "title": "Good v. State", "text": "t", "year": 2019}])

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/datasets/Exploration-Lab/IL-TUR":
            return httpx.Response(
                200,
                json={
                    "siblings": [
                        {"rfilename": "bail/bad.parquet"},
                        {"rfilename": "lsi/good.parquet"},
                    ]
                },
            )
        if path.startswith("/api/datasets/L-NLProc/"):
            return httpx.Response(200, json={"siblings": []})
        if path.endswith("bail/bad.parquet"):
            return httpx.Response(200, content=bad)
        if path.endswith("lsi/good.parquet"):
            return httpx.Response(200, content=good)
        return httpx.Response(404)

    fetcher = TribunalBackfillFetcher(transport=httpx.MockTransport(handler))
    result = fetcher.sync_iltur_and_nyayaanumana(tmp_path)

    assert result.record_count == 2
    assert result.errors == {}
    years = [
        json.loads(line)["year"]
        for line in result.output_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(years) == 2
    assert 2019 in years
    assert None in years


# ---------------------------------------------------------------------------
# F65: lone surrogate in a JSON portal feed must not abort the JSONL write
# ---------------------------------------------------------------------------
def test_lone_surrogate_feed_does_not_abort_refresh(tmp_path: Path) -> None:
    portal = CauseListPortalSpec(
        court="SC",
        name="Supreme Court of India",
        url="https://www.sci.gov.in/cause-list/",
    )
    # Escaped lone surrogate survives json.loads as a Python surrogate.
    feed = '[{"court":"SC","cause_list_date":"2026-11-28","parties":"\\ud800","case_number":"1/2026"}]'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404, text="nope")
        return httpx.Response(200, text=feed, headers={"content-type": "application/json"})

    fetcher = CauseListPortalFetcher(
        transport=httpx.MockTransport(handler),
        target_date=Date(2026, 11, 28),
    )
    summary = fetcher.sync_all(tmp_path, portals=[portal])

    assert summary.total_entries == 1
    assert summary.output_path.is_file()
    text = summary.output_path.read_text(encoding="utf-8")
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert len(rows) == 1
    # The lone surrogate was replaced, never left in the UTF-8 payload.
    assert "\ud800" not in rows[0]["parties"]
    assert "\ufffd" in rows[0]["parties"]


# ---------------------------------------------------------------------------
# F66: malformed port / link is isolated to its portal
# ---------------------------------------------------------------------------
def test_bad_port_url_is_isolated_to_one_portal(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _validate_portal_url("https://www.sci.gov.in:abc/cause-list/")
    with pytest.raises(ValueError):
        _validate_portal_url("https://www.sci.gov.in:99999/cause-list/")
    with pytest.raises(ValueError):
        _validate_url("https://nclat.nic.in:abc/x.pdf")

    bad = CauseListPortalSpec(
        court="SC", name="Bad", url="https://www.sci.gov.in:abc/cause-list/"
    )
    good = CauseListPortalSpec(
        court="DHC",
        name="Good",
        url="https://delhihighcourt.nic.in/web/cause-lists/cause-list",
    )
    feed = '[{"court":"DHC","cause_list_date":"2026-11-28","case_number":"2/2026"}]'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404, text="")
        return httpx.Response(200, text=feed, headers={"content-type": "application/json"})

    fetcher = CauseListPortalFetcher(
        transport=httpx.MockTransport(handler),
        target_date=Date(2026, 11, 28),
    )
    summary = fetcher.sync_all(tmp_path, portals=[bad, good])

    assert "SC" in summary.errors
    assert summary.by_forum.get("DHC") == 1
    assert summary.total_entries == 1


# ---------------------------------------------------------------------------
# F82: zip decompression caps
# ---------------------------------------------------------------------------
def _zip(path: Path, members: list[tuple[str, bytes]]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members:
            zf.writestr(name, data)
    return path


def test_zip_ratio_cap_rejects_bomb(tmp_path: Path) -> None:
    archive = _zip(tmp_path / "bomb.zip", [("data.json", b"a" * (2 * 1024 * 1024))])
    with pytest.raises(ValueError, match="compression ratio"):
        ResearchPacksFetcher._safe_extract_zip(
            archive,
            tmp_path / "out",
            max_member_bytes=8 * 1024 * 1024,
            max_total_bytes=16 * 1024 * 1024,
            max_ratio=2.0,
        )


def test_zip_member_and_total_caps(tmp_path: Path) -> None:
    archive = _zip(
        tmp_path / "many.zip",
        [("a.json", b"{}"), ("b.json", b"{}"), ("c.json", b"{}")],
    )
    with pytest.raises(ValueError, match="too many members"):
        ResearchPacksFetcher._safe_extract_zip(archive, tmp_path / "out1", max_members=2)

    big = _zip(tmp_path / "big.zip", [("big.json", b"x" * 4096)])
    with pytest.raises(ValueError, match="per-member|declares"):
        ResearchPacksFetcher._safe_extract_zip(
            big,
            tmp_path / "out2",
            max_member_bytes=1024,
            max_total_bytes=10_000,
        )

    import os

    total = _zip(
        tmp_path / "total.zip",
        [("a.json", os.urandom(900)), ("b.json", os.urandom(900))],
    )
    with pytest.raises(ValueError, match="total uncompressed"):
        ResearchPacksFetcher._safe_extract_zip(
            total,
            tmp_path / "out3",
            max_member_bytes=10_000,
            max_total_bytes=1200,
            max_ratio=10_000.0,
        )


def test_zip_benign_archive_extracts(tmp_path: Path) -> None:
    archive = _zip(tmp_path / "ok.zip", [("data.json", b'[{"a": 1}]')])
    extracted = ResearchPacksFetcher._safe_extract_zip(archive, tmp_path / "out")
    assert [p.name for p in extracted] == ["data.json"]
    assert extracted[0].read_bytes() == b'[{"a": 1}]'


# ---------------------------------------------------------------------------
# F83: robots.txt is bounded (plain and compressed)
# ---------------------------------------------------------------------------
def _robots_client(payload: bytes, *, gzipped: bool = False) -> httpx.Client:
    headers = {"content-encoding": "gzip"} if gzipped else {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, content=payload, headers=headers)
        return httpx.Response(200, text="[]", headers={"content-type": "application/json"})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_endless_robots_body_is_capped() -> None:
    fetcher = CauseListPortalFetcher()
    client = _robots_client(b"a" * (MAX_ROBOTS_BYTES + 4096))
    with client:
        # An oversized robots.txt is treated as disallow (fail closed).
        assert fetcher._audit_robots(client, "https://www.sci.gov.in/cause-list/") is False
    assert fetcher.robots_audited["www.sci.gov.in"].startswith("error:")


def test_gzip_expanding_robots_body_is_capped() -> None:
    fetcher = CauseListPortalFetcher()
    payload = gzip.compress(b"a" * (MAX_ROBOTS_BYTES * 2))
    client = _robots_client(payload, gzipped=True)
    with client:
        fetcher._audit_robots(client, "https://www.sci.gov.in/cause-list/")
    assert fetcher.robots_audited["www.sci.gov.in"].startswith("error:")


# ---------------------------------------------------------------------------
# F86: Retry-After is capped and later portals still run
# ---------------------------------------------------------------------------
def test_retry_after_capped_and_later_portals_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nyaya.ingest.fetchers.cause_lists as cl

    sleeps: list[float] = []
    monkeypatch.setattr(cl.time, "sleep", lambda seconds: sleeps.append(seconds))

    bad = CauseListPortalSpec(court="SC", name="Hostile", url="https://www.sci.gov.in/cause-list/")
    good = CauseListPortalSpec(
        court="DHC",
        name="Good",
        url="https://delhihighcourt.nic.in/web/cause-lists/cause-list",
    )
    feed = '[{"court":"DHC","cause_list_date":"2026-11-28","case_number":"3/2026"}]'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404, text="")
        if request.url.host == "www.sci.gov.in":
            return httpx.Response(429, headers={"Retry-After": "60"}, text="slow down")
        return httpx.Response(200, text=feed, headers={"content-type": "application/json"})

    fetcher = CauseListPortalFetcher(
        transport=httpx.MockTransport(handler),
        target_date=Date(2026, 11, 28),
        max_retries=1,
        retry_backoff_s=0.0,
    )
    summary = fetcher.sync_all(tmp_path, portals=[bad, good])

    assert sleeps, "expected retry sleeps"
    assert max(sleeps) <= 10.0
    assert "SC" in summary.errors
    assert summary.by_forum.get("DHC") == 1


# ---------------------------------------------------------------------------
# F63: Vaquill pack is verified against the lockfile pin, not SHA256SUMS.json
# ---------------------------------------------------------------------------
def _lockfile_with_vaquill_pins(pins: dict[str, str]) -> Lockfile:
    entry = SourceEntry(
        id="vaquill_open_india_law",
        name="Vaquill",
        domain="legislation",
        access_method="https_parquet",
        uri="https://oss-data-in.vaquill.ai/v2026.08.1/SHA256SUMS.json",
        checksum_manifest="https://oss-data-in.vaquill.ai/v2026.08.1/SHA256SUMS.json",
        release_tag="v2026.08.1",
        file_sha256=pins,
        license_spdx="CC-BY-4.0",
        terms_status="cleared",
        copyright_basis="Copyright Act 1957 s.52(1)(q)",
        attribution="Vaquill (CC-BY-4.0)",
        target_store="sqlite_core",
    )
    return Lockfile(
        updated_at="2026-01-01",
        allowed_domains=["oss-data-in.vaquill.ai"],
        sources=[entry],
    )


def test_swapped_vaquill_pack_fails_lockfile_pin(tmp_path: Path) -> None:
    good = b"GOOD-PACK-BYTES"
    swapped = b"SWAPPED-PACK-BYTES"
    pins = {"pack.parquet": hashlib.sha256(good).hexdigest()}
    lock = _lockfile_with_vaquill_pins(pins)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("SHA256SUMS.json"):
            # Same-origin manifest advertises the swapped digest; it is transport-only.
            return httpx.Response(
                200,
                content=json.dumps(
                    {"files": {"pack.parquet": {"sha256": hashlib.sha256(swapped).hexdigest()}}}
                ).encode(),
            )
        if request.url.path.endswith("pack.parquet"):
            return httpx.Response(200, content=swapped)
        return httpx.Response(404)

    state = IngestState(tmp_path / "state.sqlite")
    try:
        fetcher = VaquillFetcher(
            state=state,
            http_fetcher=SafeHttpFetcher(
                allowed_domains=["oss-data-in.vaquill.ai"],
                transport=httpx.MockTransport(handler),
            ),
            lockfile=lock,
        )
        with pytest.raises(SecurityError, match="SHA-256"):
            fetcher.sync_packs(tmp_path, files=["pack.parquet"])
        assert not (tmp_path / "raw" / "vaquill" / "v2026.08.1" / "pack.parquet").exists()
    finally:
        state.close()


def test_vaquill_unpinned_pack_fails_closed(tmp_path: Path) -> None:
    lock = _lockfile_with_vaquill_pins({})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("SHA256SUMS.json"):
            return httpx.Response(
                200,
                content=json.dumps(
                    {"files": {"pack.parquet": {"sha256": "a" * 64}}}
                ).encode(),
            )
        return httpx.Response(200, content=b"anything")

    state = IngestState(tmp_path / "state.sqlite")
    try:
        fetcher = VaquillFetcher(
            state=state,
            http_fetcher=SafeHttpFetcher(
                allowed_domains=["oss-data-in.vaquill.ai"],
                transport=httpx.MockTransport(handler),
            ),
            lockfile=lock,
        )
        with pytest.raises(SecurityError, match="pin"):
            fetcher.sync_packs(tmp_path, files=["pack.parquet"])
    finally:
        state.close()


# ---------------------------------------------------------------------------
# W16: CI pin check fails for an enabled unpinned source
# ---------------------------------------------------------------------------
def test_verify_source_pins_passes_real_lockfile() -> None:
    result = subprocess.run(
        [sys.executable, str(VERIFY_PINS_SCRIPT)],
        cwd=str(MCP_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "pinned" in result.stdout


def test_verify_source_pins_fails_unpinned_enabled_source(tmp_path: Path) -> None:
    raw = yaml.safe_load(DEFAULT_LOCKFILE_PATH.read_text(encoding="utf-8"))
    for source in raw["sources"]:
        if source["id"] == "ildc":
            source.pop("revision", None)
            source.pop("dataset_revisions", None)
            source.pop("file_sha256", None)
    temp_lock = tmp_path / "sources.lock.yaml"
    temp_lock.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(VERIFY_PINS_SCRIPT), "--lockfile", str(temp_lock)],
        cwd=str(MCP_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "ildc" in result.stderr


# ---------------------------------------------------------------------------
# F79: HF downloads must resolve an immutable revision, not ``main``
# ---------------------------------------------------------------------------
def test_overthelex_fetch_uses_pinned_revision(tmp_path: Path) -> None:
    import io

    import pyarrow as pa
    import pyarrow.parquet as pq

    buf = io.BytesIO()
    pq.write_table(
        pa.Table.from_pylist(
            [{"id": "1", "title": "A v. B", "text": "body", "year": 2024}]
        ),
        buf,
    )
    parquet_bytes = buf.getvalue()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/api/datasets/overthelex/indian-court-decisions":
            return httpx.Response(
                200,
                json={"siblings": [{"rfilename": "supreme_court/robustness_test.parquet"}]},
            )
        if request.url.path.endswith("/supreme_court/robustness_test.parquet"):
            return httpx.Response(200, content=parquet_bytes)
        return httpx.Response(404)

    lock = load_and_validate_lockfile(DEFAULT_LOCKFILE_PATH)
    fetcher = TribunalBackfillFetcher(
        transport=httpx.MockTransport(handler), lockfile=lock
    )
    result = fetcher.sync_overthelex_decisions(tmp_path)
    assert result.record_count == 1
    content_urls = [u for u in seen if "robustness_test.parquet" in u]
    assert content_urls and all("/resolve/main/" not in u for u in content_urls)
    assert any("/resolve/30e604222ae94c9881dd42626b2cd07294cf1e56/" in u for u in content_urls)


def test_hf_content_sha_mismatch_fails_closed(tmp_path: Path) -> None:
    import io

    import pyarrow as pa
    import pyarrow.parquet as pq

    buf = io.BytesIO()
    pq.write_table(
        pa.Table.from_pylist(
            [{"id": "1", "title": "A v. B", "text": "body", "year": 2024}]
        ),
        buf,
    )
    parquet_bytes = buf.getvalue()

    entry = SourceEntry(
        id="overthelex_decisions",
        name="OverTheLex",
        domain="tribunals",
        access_method="https_parquet",
        uri="https://huggingface.co/datasets/overthelex/indian-court-decisions",
        revision="30e604222ae94c9881dd42626b2cd07294cf1e56",
        file_sha256={"supreme_court/pinned.parquet": "0" * 64},
        license_spdx="CC-BY-4.0",
        terms_status="attribution_required",
        copyright_basis="CC-BY-4.0",
        attribution="overthelex (CC-BY-4.0)",
        target_store="lance_fts",
    )
    lock = Lockfile(
        updated_at="2026-01-01",
        allowed_domains=["huggingface.co"],
        sources=[entry],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/datasets/overthelex/indian-court-decisions":
            return httpx.Response(
                200, json={"siblings": [{"rfilename": "supreme_court/pinned.parquet"}]}
            )
        if request.url.path.endswith("supreme_court/pinned.parquet"):
            return httpx.Response(200, content=parquet_bytes)
        return httpx.Response(404)

    fetcher = TribunalBackfillFetcher(
        transport=httpx.MockTransport(handler), lockfile=lock
    )
    result = fetcher.sync_overthelex_decisions(tmp_path)
    assert result.record_count == 0
    assert any("SHA-256" in err for err in result.errors.values())
