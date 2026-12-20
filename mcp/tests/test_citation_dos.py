"""Regression tests for citation-parser DoS hardening (F2/F4/F5/F6/F8/F10/F12/F22/F54/F85/F106)."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import pytest

from nyaya import citations
from nyaya.citations import (
    extract_grounded_keys,
    parse_citations,
    parse_single_citation,
    verify_inline_markers,
)
from nyaya.limits import MAX_PARSED_CITATIONS

# Generous wall-clock ceiling: the hardened parser is near-linear, so even a
# 1 MiB pathological payload finishes in a few seconds. This only catches a
# return to quadratic/backtracking behaviour.
_PATHOLOGICAL_BUDGET_SECONDS = 20.0


def test_normal_citations_still_parse() -> None:
    chained = parse_citations("IPC ss. 302, 307 r/w 34 and 2024 INSC 123.")
    keys = [c.canonical_key for c in chained]
    assert "statute::IPC::302" in keys
    assert "statute::IPC::307" in keys
    assert "statute::IPC::34" in keys
    assert "judgment::INSC::2024:123" in keys

    cpc = parse_citations("Under Order 7 Rules 11 and 14 of CPC")
    assert [c.canonical_key for c in cpc] == ["statute::CPC::O7-R11", "statute::CPC::O7-R14"]

    scr = parse_citations("[1973] Supp SCR 1")
    assert [c.canonical_key for c in scr] == ["judgment::SCR::1973:SUPP:1"]


def test_parsed_citation_count_is_capped() -> None:
    payload = " ".join(f"IPC s.{i}" for i in range(1, 1001))
    parsed = parse_citations(payload)
    assert len(parsed) <= MAX_PARSED_CITATIONS


@pytest.mark.parametrize(
    "payload",
    [
        "Art1," * 200_000,
        "R1," * 200_000,
        "s1," * 200_000,
        "[2020]" + " " * 500_000 + "x",
    ],
)
def test_pathological_citation_payloads_are_fast(payload: str) -> None:
    started = time.monotonic()
    parse_citations(payload)
    elapsed = time.monotonic() - started
    assert elapsed < _PATHOLOGICAL_BUDGET_SECONDS, f"parsing took {elapsed:.1f}s"


def test_marker_scan_with_long_unclosed_prefix_is_fast() -> None:
    answer = "[[act:" + " " * 500_000
    started = time.monotonic()
    out = verify_inline_markers(answer, [])
    elapsed = time.monotonic() - started
    assert elapsed < _PATHOLOGICAL_BUDGET_SECONDS
    assert len(out) <= citations._MAX_MARKER_ANSWER_CHARS + 200


def test_compound_marker_requires_every_candidate_grounded() -> None:
    payload = json.dumps(
        {
            "provision": {"act": "IPC", "ref": "302"},
            "card": {"neutral_citation": "AIR 1973 SC 1461"},
        }
    )
    answer = (
        "grounded pair [[act: IPC, ref: 302, AIR 1973 SC 1461]] "
        "and fabricated [[act: IPC, ref: 302, AIR 1973 SC 9999]]."
    )
    out = verify_inline_markers(answer, [payload], had_tool_calls=True)
    assert "[[act: IPC, ref: 302, AIR 1973 SC 1461]]" in out
    assert "AIR 1973 SC 9999" not in out


def test_fabricated_subsection_is_not_grounded() -> None:
    payload_with_sub = json.dumps(
        {
            "provision": {
                "act": "IPC",
                "ref": "302",
                "requested_sub_ref": "(1)",
                "sub_ref_found": True,
            }
        }
    )
    answer = (
        "grounded [[act: IPC, ref: 302(1)]] "
        "fabricated [[act: IPC, ref: 302(999)]]."
    )
    out = verify_inline_markers(answer, [payload_with_sub], had_tool_calls=True)
    assert "[[act: IPC, ref: 302(1)]]" in out
    assert "302(999)" not in out

    payload_sub_missing = json.dumps(
        {
            "provision": {
                "act": "IPC",
                "ref": "302",
                "requested_sub_ref": "(1)",
                "sub_ref_found": False,
            }
        }
    )
    out2 = verify_inline_markers(
        "fabricated [[act: IPC, ref: 302(1)]].",
        [payload_sub_missing],
        had_tool_calls=True,
    )
    assert "302(1)" not in out2


def test_grounded_keys_include_only_confirmed_subsections() -> None:
    payload = json.dumps(
        {
            "provision": {
                "act": "IPC",
                "ref": "302",
                "requested_sub_ref": "(1)",
                "sub_ref_found": True,
            }
        }
    )
    keys = extract_grounded_keys([payload])
    assert "statute::IPC::302" in keys
    assert "statute::IPC::302::(1)" in keys

    payload_missing = payload.replace('"sub_ref_found": true', '"sub_ref_found": false')
    keys_missing = extract_grounded_keys([payload_missing])
    assert "statute::IPC::302::(1)" not in keys_missing


def test_grounded_keys_and_markers_preserve_stored_subsection_ref() -> None:
    payload = json.dumps(
        {
            "doc_id": "bns-2023:318(4)",
            "act": "BNS",
            "ref": "318(4)",
            "title": "Cheating and dishonestly inducing delivery of property",
        }
    )
    keys = extract_grounded_keys([payload])
    assert "statute::BNS::318" in keys
    assert "statute::BNS::318::(4)" in keys
    assert "statute::BNS::318::(999)" not in keys

    answer = (
        "grounded [[act: BNS, ref: 318(4)]] "
        "fabricated [[act: BNS, ref: 318(999)]]."
    )
    out = verify_inline_markers(answer, [payload], had_tool_calls=True)
    assert "[[act: BNS, ref: 318(4)]]" in out
    assert "318(999)" not in out


def test_verify_citations_rejects_fabricated_subsection(
    mini_corpus_paths: dict[str, Path],
) -> None:
    from datetime import date

    from nyaya.storage.sqlite_store import SqliteStore
    from nyaya.tools.verify_citations import _audit_parsed_citation

    sqlite = SqliteStore(mini_corpus_paths["sqlite"])
    try:
        base = _audit_parsed_citation(
            parse_single_citation("IPC s.302"),
            backend=sqlite,
            check_date=date(2024, 7, 2),
            cs_only=False,
        )
        fabricated = _audit_parsed_citation(
            parse_single_citation("IPC s.302(999)"),
            backend=sqlite,
            check_date=date(2024, 7, 2),
            cs_only=False,
        )
    finally:
        sqlite.close()

    assert base.status != "NOT_FOUND_IN_CORPUS"
    assert fabricated.status == "NOT_FOUND_IN_CORPUS"
    assert "302" in fabricated.canonical_record.get("ref", "")  # parent record still identified


def test_ungrounded_marker_log_is_sanitized(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="nyaya.citations")
    answer = "[[act: x\nFORGED LOG LINE, ref: y]]"
    out = verify_inline_markers(answer, [], had_tool_calls=False)
    assert "[[act:" not in out
    for record in caplog.records:
        assert "\n" not in record.getMessage()


def test_alias_patterns_are_cached_across_calls() -> None:
    aliases = {"ipc": "IPC", "bns": "BNS"}
    first = citations._alias_context(aliases)
    for _ in range(5):
        assert parse_citations("IPC s.302 and BNS s.103", alias_map=aliases)
        assert citations._alias_context(aliases) is first
    # The normalized map is built once per alias-map identity, not once per parse (F7).
    assert len(citations._ALIAS_CONTEXT_CACHE) <= citations._MAX_ALIAS_CONTEXTS


def test_repeated_parse_with_same_map_normalizes_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    original = citations._normalize_alias_map

    def counting(alias_map):
        calls.append(1)
        return original(alias_map)

    monkeypatch.setattr(citations, "_normalize_alias_map", counting)
    alias_map = {"ipc": "IPC", "bns": "BNS", "custom act": "CustomAct"}
    for _ in range(50):
        parse_citations("IPC s.302 and BNS s.103 and Custom Act s.5", alias_map=alias_map)
    assert len(calls) == 1


def test_act_before_section_with_long_whitespace_run_is_fast() -> None:
    """F2: 'IPC' + 49,997 spaces previously backtracked quadratically (~35 s)."""
    payload = "IPC" + " " * 49_997
    assert len(payload) == 50_000
    started = time.monotonic()
    assert parse_citations(payload) == []
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, f"parsing took {elapsed:.3f}s"


def test_fabricated_ref_riding_on_grounded_act_is_stripped() -> None:
    """F24: unparsed text in the marker payload must not ride on a grounded span."""
    payload = json.dumps({"provision": {"act": "IPC", "ref": "302"}})
    answer = (
        "grounded [[act: IPC, ref: 302]] "
        "fabricated [[act: IPC s.302, ref: 999]] "
        "suffixed [[act: IPC, ref: 302 AIR 1973 SC 9999]]"
    )
    out = verify_inline_markers(answer, [payload], had_tool_calls=True)
    assert "[[act: IPC, ref: 302]]" in out
    assert "999" not in out
    assert "9999" not in out


def test_fabricated_compound_ref_is_stripped() -> None:
    """F24: the reported compound marker must not survive on the grounded portion."""
    payload = json.dumps({"provision": {"act": "IPC", "ref": "302"}})
    answer = "bad [[act: IPC, ref: 302, AIR 1973 SC 9999]]"
    out = verify_inline_markers(answer, [payload], had_tool_calls=True)
    assert "9999" not in out
    assert "[[act:" not in out


def test_valid_single_citation_marker_is_kept() -> None:
    payload = json.dumps({"provision": {"act": "IPC", "ref": "302"}})
    answer = "Murder is punishable under [[act: IPC, ref: 302]]."
    out = verify_inline_markers(answer, [payload], had_tool_calls=True)
    assert "[[act: IPC, ref: 302]]" in out


def test_supported_marker_ref_forms_still_ground() -> None:
    payload = json.dumps(
        {
            "provision": {"act": "IPC", "ref": "302"},
            "judgment": {
                "neutral_citation": "2017 INSC 801",
                "air_citation": "AIR 1973 SC 1461",
            },
        }
    )
    answer = (
        "a [[act: IPC, ref: s. 302]] "
        "b [[act: SC, ref: 2017 INSC 801]] "
        "c [[act: judgment, ref: AIR 1973 SC 1461]]"
    )
    out = verify_inline_markers(answer, [payload], had_tool_calls=True)
    assert "[[act: IPC, ref: s. 302]]" in out
    assert "[[act: SC, ref: 2017 INSC 801]]" in out
    assert "[[act: judgment, ref: AIR 1973 SC 1461]]" in out
