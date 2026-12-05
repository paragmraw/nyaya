"""Tests for folded citation extras: dynamic aliases, amendments, and circulars."""

from __future__ import annotations

from nyaya.citations import (
    _build_aliases_for_payloads,
    extract_grounded_keys,
    verify_inline_markers,
)


def test_verify_inline_markers_grounds_dynamic_act_amendment_and_circular() -> None:
    payloads = [
        '{"act": "SEBI-LODR", "ref": "Circular SEBI/HO/CFD/2024"}',
        '{"act": "Constitution", "number": 42, "amendment_id": "am42", "year": 1976}',
    ]
    ans = (
        "Disclosure applies [[act: SEBI-LODR, ref: Circular SEBI/HO/CFD/2024]] "
        "and [[act: Constitution, ref: 42nd Amendment]]. "
        "Fake [[act: SEBI-LODR, ref: Circular 9999]]."
    )
    out = verify_inline_markers(ans, payloads, had_tool_calls=True)
    assert "[[act: SEBI-LODR, ref: Circular SEBI/HO/CFD/2024]]" in out
    assert "[[act: Constitution, ref: 42nd Amendment]]" in out
    assert "Circular 9999" not in out


def test_extract_grounded_keys_indexes_notifications_and_dynamic_aliases() -> None:
    payloads = [
        '{"short_name": "RBI-Master", "act": "RBI-Master", "ref": "Notification RBI/2024-25/10"}',
        '{"from_act": "CustomAct", "to_act": "NewCustomAct"}',
    ]
    aliases = _build_aliases_for_payloads(payloads)
    assert aliases["rbi-master"] == "RBI-Master"
    assert aliases["customact"] == "CustomAct"
    assert aliases["newcustomact"] == "NewCustomAct"

    keys = extract_grounded_keys(payloads)
    assert "notification::RBI-Master::RBI/2024-25/10" in keys
