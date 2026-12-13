"""Regression tests for alias-set bounds in the citation parser (F2/F7/F8/F20).

The parser must not compile every corpus act alias on every parse, must keep
short common aliases even when the map exceeds the old 25,000-key cap, and must
stay near-linear on the 50,000-character draft bound.
"""

from __future__ import annotations

import time

from nyaya import citations
from nyaya.citations import parse_citations

# A map larger than the old 25,000-alternative cut. Every generated key is
# longer than the short statutory aliases deliberately added below.
_LONG_MAP: dict[str, str] = {
    f"schedule act number {i}": f"Act{i}" for i in range(30_000)
}
_LONG_MAP.update(
    {
        "ipc": "IPC",
        "bns": "BNS",
        "crpc": "CrPC",
        "cpc": "CPC",
    }
)

# A map whose every key shares one first token, to exercise the bounded lookup
# budget rather than an index miss.
_SHARED_PREFIX_MAP: dict[str, str] = {
    f"q act number {i}": f"Act{i}" for i in range(30_000)
}


def _keys(text: str, alias_map: dict[str, str] | None = None) -> list[str]:
    return [c.canonical_key for c in parse_citations(text, alias_map=alias_map)]


def test_short_aliases_parse_with_oversized_map() -> None:
    assert _keys("IPC s.302", _LONG_MAP) == ["statute::IPC::302"]
    assert _keys("BNS s.103", _LONG_MAP) == ["statute::BNS::103"]
    assert _keys("CrPC s.438", _LONG_MAP) == ["statute::CrPC::438"]
    assert _keys("CPC O.7 R.11", _LONG_MAP) == ["statute::CPC::O7-R11"]
    assert _keys("Art. 21", _LONG_MAP) == ["statute::Constitution::21"]


def test_short_alias_is_not_truncated_by_length_cut() -> None:
    """F20: the old longest-first cut dropped short common act names."""
    assert _keys("The accused was charged under IPC s. 9999.", _LONG_MAP) == [
        "statute::IPC::9999"
    ]


def test_only_aliases_present_in_text_are_compiled() -> None:
    text = "IPC s.302 and BNS s.103"
    matched = citations._matched_aliases(text, citations._alias_context(_LONG_MAP))
    assert matched == ["ipc", "bns"]


def test_matching_alias_is_found_in_shared_prefix_map() -> None:
    """The bounded lookup must still return a matched alias inside a huge bucket."""
    assert _keys("q act number 500 s.10", _SHARED_PREFIX_MAP) == ["statute::Act500::10"]


def test_50k_input_without_citations_is_fast() -> None:
    """F8: a 50,000-char, citation-free payload must not fan out over the map."""
    text = ("q " * 25_000)[:50_000]
    started = time.monotonic()
    assert _keys(text, _SHARED_PREFIX_MAP) == []
    elapsed = time.monotonic() - started
    assert elapsed < 2.0, f"parsing took {elapsed:.3f}s"


def test_50k_input_with_trailing_citation_parses() -> None:
    text = ("q " * 24_990)[:49_980] + " IPC s.302"
    assert len(text) <= 50_000
    started = time.monotonic()
    assert _keys(text, _LONG_MAP) == ["statute::IPC::302"]
    elapsed = time.monotonic() - started
    assert elapsed < 2.0, f"parsing took {elapsed:.3f}s"


def test_repeated_parse_reuses_context_and_patterns() -> None:
    alias_map = {"ipc": "IPC", "bns": "BNS"}
    context = citations._alias_context(alias_map)
    before = len(citations._ALIAS_CONTEXT_CACHE)
    for _ in range(20):
        parse_citations("IPC s.302 and BNS s.103", alias_map=alias_map)
        assert citations._alias_context(alias_map) is context
    assert len(citations._ALIAS_CONTEXT_CACHE) <= before + 1
