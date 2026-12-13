"""Cause-list storage bounds: bucket object/entry caps and metadata sanitization."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from nyaya.config import Settings
from nyaya.models import CauseListEntry
from nyaya.storage import cause_list_store as store_mod
from nyaya.storage.cause_list_store import (
    CauseListStore,
    _normalize_entry,
    fetch_bucket_cause_lists_text,
)


def _bucket_settings(tmp_path: Path, **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "data_dir": tmp_path / "data",
        "cache_dir": tmp_path / "cache",
        "bucket_endpoint": "https://t3.storage.dev",
        "bucket_name": "nyaya-test-bucket",
        "bucket_access_key_id": None,
        "bucket_secret_access_key": None,
        "bucket_region": "auto",
        "bucket_url_style": "vhost",
        "manifest_url": None,
        "commercial_safe_only": False,
        "offline_only": False,
        "duckdb_ext_dir": None,
        "log_level": "WARNING",
        "port": 8000,
        "redis_url": None,
        "trusted_proxy_hops": 1,
    }
    base.update(overrides)
    return Settings(**base)


# ---------------------------------------------------------------------------
# F33: bound the bucket object before parsing it.
# ---------------------------------------------------------------------------


def test_bucket_fetch_rejects_oversized_content_length(tmp_path: Path) -> None:
    settings = _bucket_settings(tmp_path)

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-length": str(store_mod.MAX_BUCKET_CAUSE_LIST_BYTES + 1)},
            content=b'{"court":"SC"}',
        )

    assert (
        fetch_bucket_cause_lists_text(
            settings, transport=httpx.MockTransport(handler)
        )
        is None
    )


def test_bucket_fetch_rejects_streamed_body_over_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_mod, "MAX_BUCKET_CAUSE_LIST_BYTES", 32)
    settings = _bucket_settings(tmp_path)

    def handler(_req: httpx.Request) -> httpx.Response:
        # An iterator body carries no Content-Length, so the streamed cap runs.
        return httpx.Response(200, content=iter([b"x" * 64]))

    assert (
        fetch_bucket_cause_lists_text(
            settings, transport=httpx.MockTransport(handler)
        )
        is None
    )


def test_bucket_boto3_content_length_precheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_mod, "MAX_BUCKET_CAUSE_LIST_BYTES", 16)

    class _FakeConfig:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class _FakeBody:
        def read(self, *_args: Any) -> bytes:
            raise AssertionError("must not read an oversized object")

    class _FakeS3:
        def get_object(self, **_kwargs: Any) -> dict[str, Any]:
            return {"ContentLength": 1_000, "Body": _FakeBody()}

    monkeypatch.setitem(
        sys.modules,
        "boto3",
        SimpleNamespace(client=lambda service, **kwargs: _FakeS3()),
    )
    monkeypatch.setitem(sys.modules, "botocore", SimpleNamespace())
    monkeypatch.setitem(
        sys.modules,
        "botocore.config",
        SimpleNamespace(Config=_FakeConfig),
    )

    settings = _bucket_settings(
        tmp_path,
        bucket_access_key_id="key",
        bucket_secret_access_key="secret",
    )
    assert fetch_bucket_cause_lists_text(settings) is None


def test_jsonl_entry_cap_stops_before_building_more_objects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store_mod, "MAX_CAUSE_LIST_ENTRIES", 5)
    payload = "\n".join(
        json.dumps({"court": "SC", "cause_list_date": "2026-11-28"})
        for _ in range(25)
    )
    entries = CauseListStore._parse_jsonl_payload(payload)
    assert len(entries) == 5


def test_jsonl_byte_cap_rejects_oversized_payload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(store_mod, "MAX_BUCKET_CAUSE_LIST_BYTES", 128)
    payload = json.dumps(
        {"court": "SC", "cause_list_date": "2026-11-28", "parties": "x" * 256}
    )
    assert CauseListStore._parse_jsonl_payload(payload) == []

    jsonl = tmp_path / "cause_lists.jsonl"
    jsonl.write_text(payload, encoding="utf-8")
    store = CauseListStore()
    assert store._load_jsonl_entries(jsonl) == []


# ---------------------------------------------------------------------------
# F34: date and other emitted metadata are sanitized at the storage boundary.
# ---------------------------------------------------------------------------

_BIDI = "‮"
_TAG = "\U000E0041"
_NUL = "\x00"


def test_normalize_entry_strips_control_bidi_and_tag_chars() -> None:
    entry = _normalize_entry(
        {
            "court": f"SC{_BIDI}",
            "cause_list_date": f"2026-1{_BIDI}1-28",
            "bench": f"Bench{_NUL}",
            "judge": f"J{_BIDI}udge",
            "case_number": f"W.P.{_BIDI} 1/2026",
            "cnr": f"DLHC01{_BIDI}01112022",
            "parties": f"A{_BIDI} v. B",
            "purpose": f"P{_TAG}",
            "advocates": [f"Adv.{_BIDI} Rao"],
            "source_url": f"https://example.test/{_BIDI}list",
        }
    )
    values = [
        entry.court,
        entry.cause_list_date,
        entry.bench or "",
        entry.judge or "",
        entry.case_number or "",
        entry.cnr or "",
        entry.parties or "",
        entry.purpose or "",
        entry.source_url,
        *entry.advocates,
    ]
    for value in values:
        assert _BIDI not in value
        assert _TAG not in value
        assert _NUL not in value
    assert entry.cause_list_date == "2026-11-28"


def test_normalize_entry_sanitizes_prebuilt_entries() -> None:
    raw = CauseListEntry(
        court=f"SC{_BIDI}",
        cause_list_date=f"2026-11-28{_BIDI}",
        parties=f"A{_BIDI} v. B",
    )
    entry = _normalize_entry(raw)
    assert entry.court == "SC"
    assert entry.cause_list_date == "2026-11-28"
    assert _BIDI not in (entry.parties or "")


def test_jsonl_parse_emits_sanitized_date() -> None:
    payload = json.dumps(
        {
            "court": "SC",
            "cause_list_date": f"2026-11-28{_BIDI}{_TAG}",
            "case_number": f"W.P.{_BIDI} 9/2026",
        }
    )
    entries = CauseListStore._parse_jsonl_payload(payload)
    assert len(entries) == 1
    assert entries[0].cause_list_date == "2026-11-28"
    assert _BIDI not in entries[0].case_number


def test_empty_first_feed_key_does_not_bypass_bounding() -> None:
    """Scan F1: a later huge list key must still be truncated."""
    from nyaya.ingest.fetchers.cause_lists import _bound_feed_payload

    payload = json.dumps(
        {
            "entries": [],
            "results": [{"case_number": str(i)} for i in range(100)],
        }
    )
    bounded = _bound_feed_payload(payload, max_entries=5, max_bytes=1_000_000)
    assert isinstance(bounded, dict)
    assert len(bounded["results"]) == 5


def test_parser_caps_entries_from_mapping() -> None:
    from nyaya.storage.cause_list_store import parse_cause_list_feed

    entries = parse_cause_list_feed(
        {"results": [{"case_number": str(i), "court": "SC"} for i in range(100)]},
        court="SC",
        max_entries=7,
    )
    assert len(entries) == 7
