"""Live-docket URL hygiene / response caps and cause-list store limits."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx
import pytest

import nyaya.storage.live_docket as live_docket
from nyaya.exceptions import InvalidFilter, StorageUnavailable
from nyaya.limits import MAX_FILTER_LENGTH, validate_text_length
from nyaya.storage.cause_list_store import CauseListStore
from nyaya.storage.live_docket import (
    MAX_LIVE_DOCKET_BYTES,
    MAX_LIVE_DOCKET_ENTRIES,
    ByoLiveDocketAdapter,
    _truncate_feed_entries,
    _UpstreamBudget,
)


def test_rejects_userinfo_and_credential_query_params() -> None:
    for bad in (
        "https://user:token@provider.example/api",
        "https://provider.example/api?api_key=secret",
        "https://provider.example/api?token=abc",
    ):
        with pytest.raises(ValueError):
            ByoLiveDocketAdapter(api_url=bad, api_key="key")


def test_upstream_error_never_leaks_url_or_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="upstream exploded")

    adapter = ByoLiveDocketAdapter(
        api_url="https://provider.example/v1/cause-lists?tenant=private",
        api_key="super-secret-key",
        transport=httpx.MockTransport(handler),
    )
    # Query strings are rejected at init when credential-like; a benign tenant
    # query is allowed, but must be redacted from the error message.
    with pytest.raises(StorageUnavailable) as exc_info:
        adapter.search_cause_lists(court="SC")
    message = exc_info.value.message
    assert "tenant=private" not in message
    assert "super-secret-key" not in message
    assert "provider.example" in message


def test_rejects_oversized_content_length_before_reading() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-length": str(MAX_LIVE_DOCKET_BYTES + 1)},
            content=b"{}",
        )

    adapter = ByoLiveDocketAdapter(
        api_url="https://provider.example/api",
        api_key="key",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(StorageUnavailable) as exc_info:
        adapter.search_cause_lists()
    assert "safety cap" in exc_info.value.message


def test_rejects_oversized_stream() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (MAX_LIVE_DOCKET_BYTES + 1))

    adapter = ByoLiveDocketAdapter(
        api_url="https://provider.example/api",
        api_key="key",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(StorageUnavailable) as exc_info:
        adapter.search_cause_lists()
    assert "safety cap" in exc_info.value.message


def test_entries_are_capped_before_parsing() -> None:
    payload = {"entries": [{"court": "SC", "parties": "A v. B"}] * (MAX_LIVE_DOCKET_ENTRIES + 100)}
    bounded = _truncate_feed_entries(payload, MAX_LIVE_DOCKET_ENTRIES)
    assert len(bounded["entries"]) == MAX_LIVE_DOCKET_ENTRIES
    assert len(_truncate_feed_entries(list(range(60)), 5)) == 5


def test_server_wide_upstream_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"entries": []})

    monkeypatch.setattr(live_docket, "_upstream_budget", _UpstreamBudget(max_calls=1))
    adapter = ByoLiveDocketAdapter(
        api_url="https://provider.example/api",
        api_key="key",
        transport=httpx.MockTransport(handler),
    )
    assert adapter.search_cause_lists() == []
    with pytest.raises(StorageUnavailable) as exc_info:
        adapter.search_cause_lists()
    assert "budget" in exc_info.value.message


def test_one_megabyte_filter_is_rejected() -> None:
    with pytest.raises(InvalidFilter):
        validate_text_length("x" * 1_000_000, MAX_FILTER_LENGTH, field="party")
    # The storage boundary enforces the same cap even when called directly.
    store = CauseListStore()
    with pytest.raises(InvalidFilter):
        store.search_cause_lists(party="x" * 1_000_000)


def _make_cause_lists_db(path: Path, rows: int) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute(
            "CREATE TABLE cause_lists (court TEXT, cause_list_date TEXT, bench TEXT, "
            "judge TEXT, item_number TEXT, case_number TEXT, cnr TEXT, parties TEXT, "
            "advocates TEXT, purpose TEXT, source_url TEXT)"
        )
        for i in range(rows):
            party = "Acme" if i % 40 == 0 else f"Party{i}"
            con.execute(
                "INSERT INTO cause_lists VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("BOMBAY", "2026-12-13", "DB", "Justice X", str(i), f"WP/{i}", None,
                 f"{party} v. State", "Adv A", "Hearing", ""),
            )
        con.commit()
    finally:
        con.close()


def test_sql_filter_pushdown_with_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "cause_lists.sqlite"
    _make_cause_lists_db(db, 200)
    store = CauseListStore(db_path=db)

    def _boom(*args: object, **kwargs: object) -> list[object]:
        raise AssertionError("full-table loader must not run for a filtered search")

    monkeypatch.setattr(store, "_load_sqlite_entries", _boom)
    results = store.search_cause_lists(party="Acme", limit=10)
    assert len(results) == 5
    assert all("Acme v. State" == r.parties for r in results)


def test_store_snapshot_is_reused_within_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jsonl = tmp_path / "cause_lists.jsonl"
    jsonl.write_text(
        '{"court":"SC","cause_list_date":"2026-12-13","parties":"A v. B"}\n',
        encoding="utf-8",
    )
    store = CauseListStore(jsonl_paths=[jsonl])
    calls = {"n": 0}
    original = store._load_jsonl_entries

    def _counted(path: Path):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        return original(path)

    monkeypatch.setattr(store, "_load_jsonl_entries", _counted)
    store.search_cause_lists(court="SC", limit=5)
    store.latest_date()
    store.covered_forums()
    # All three calls are served by one snapshot load.
    assert calls["n"] == 1
