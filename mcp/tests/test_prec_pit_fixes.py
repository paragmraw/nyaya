"""Targeted unit tests for H5, L9, M4, and L7 fixes."""

from __future__ import annotations

import asyncio
import importlib
from datetime import date as Date
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.server.fastmcp import FastMCP

from nyaya.exceptions import AmbiguousReference
from nyaya.models import (
    AmendmentRecord,
    CitationEdgeRecord,
    JudgmentCard,
    JudgmentMeta,
    PrecedentEdge,
    ProvisionRecord,
    SourceProvenance,
    StatutoryValidity,
)
from nyaya.storage.memory_backend import InMemoryCorpusBackend
from nyaya.tools._util import _STATUTE_STATUS_VALUES, apply_point_in_time

gpb_mod = importlib.import_module("nyaya.tools.get_provisions_batch")
trace_mod = importlib.import_module("nyaya.tools.trace_precedent")
vc_mod = importlib.import_module("nyaya.tools.verify_citations")

SEALED_DIRECTIVE = "Matter ordered to be kept in a sealed cover and not to be published."


def _prov() -> SourceProvenance:
    return SourceProvenance(
        source_id="test_src",
        source_name="Test Source",
        source_url="https://example.org/test",
        license_spdx="CC-BY-4.0",
        commercial_safe=True,
        terms_status="cleared",
        as_of=Date(2026, 1, 1),
        content_sha256="a" * 64,
    )


def _card(case_id: str, **overrides: Any) -> JudgmentCard:
    base: dict[str, Any] = {
        "case_id": case_id,
        "title": "Clean Case v. State",
        "court": "Supreme Court of India",
        "court_code": "SCI",
        "court_tier": "supreme_court",
        "provenance": _prov(),
    }
    base.update(overrides)
    return JudgmentCard(**base)


def _meta(case_id: str, **overrides: Any) -> JudgmentMeta:
    base: dict[str, Any] = {
        "case_id": case_id,
        "court_tier": "supreme_court",
        "court_code": "SCI",
        "court_name": "Supreme Court of India",
        "neutral_citation": "2024 INSC 101",
        "title": "Clean Case v. State",
        "decision_date": Date(2024, 5, 1),
        "year": 2024,
        "snippet": "Ordinary non-banned judgment snippet.",
        "provenance": _prov(),
    }
    base.update(overrides)
    return JudgmentMeta(**base)


# ---------------------------------------------------------------------------
# H5: trace_precedent safety guarantee (no heuristic NLP treatment)
# ---------------------------------------------------------------------------


def test_trace_precedent_never_emits_heuristic_treatment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _card("sc:2024:target")
    edge_with_heuristic = CitationEdgeRecord(
        from_id="sc:2024:citing",
        from_kind="judgment",
        to_id="sc:2024:target",
        to_kind="judgment",
        relation="cites",
        direction="cited_by",
        related_case=_card("sc:2024:citing"),
        bench_comparison="larger_bench",
        citing_para_num=12,
        quoting_excerpt="Ordinary citation excerpt.",
        treatment="overruled",
        provenance=_prov(),
    )

    class FakeBackend:
        def get_alias_map(self) -> dict[str, str]:
            return {}

        def resolve_judgment_id(self, *args: Any, **kwargs: Any) -> list[JudgmentMeta]:
            return [_meta("sc:2024:target")]

        def trace_precedent(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(
                target=target,
                edges=[edge_with_heuristic],
                total=1,
                verification_notice="Unverified automated citation graph; no heuristic Shepardizing.",
                cited_by_total=1,
                cites_total=0,
                cited_by_larger_bench_count=1,
            )

    monkeypatch.setattr(trace_mod, "get_backend", lambda: FakeBackend())
    resp = trace_mod.trace_precedent(identifier="2024 INSC 101")
    assert resp.precedent_status == "unverified_automated"
    assert len(resp.edges) == 1
    assert resp.edges[0].treatment is None

    # Registered tool description explicitly states the safety guarantee.
    mcp = FastMCP("test-h5")
    trace_mod.register(mcp)
    tools = asyncio.run(mcp.list_tools())
    tool = next(t for t in tools if t.name == "trace_precedent")
    assert tool.description is not None
    assert "unverified_automated" in tool.description
    assert "treatment=None" in tool.description


# ---------------------------------------------------------------------------
# L9: Complete record_ban field coverage in trace_precedent & verify_citations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("card_kwargs", "label"),
    [
        ({"case_type": SEALED_DIRECTIVE}, "case_type"),
        ({"disposal_nature": SEALED_DIRECTIVE}, "disposal_nature"),
        ({"court_code": SEALED_DIRECTIVE}, "court_code"),
        ({"coram": [SEALED_DIRECTIVE]}, "coram"),
        ({"case_id": SEALED_DIRECTIVE}, "case_id"),
    ],
)
def test_trace_precedent_edge_ban_scans_all_card_fields(
    monkeypatch: pytest.MonkeyPatch,
    card_kwargs: dict[str, Any],
    label: str,
) -> None:
    clean = PrecedentEdge(
        direction="cited_by",
        related_case=_card("sc:2024:clean"),
        provenance=_prov(),
    )
    banned = PrecedentEdge(
        direction="cited_by",
        related_case=_card(**({"case_id": f"sc:2024:banned-{label}"} | card_kwargs)),
        provenance=_prov(),
    )

    class FakeBackend:
        def get_alias_map(self) -> dict[str, str]:
            return {}

        def resolve_judgment_id(self, *args: Any, **kwargs: Any) -> list[JudgmentMeta]:
            return [_meta("sc:2024:target")]

        def trace_precedent(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(
                target=_card("sc:2024:target"),
                edges=[clean, banned],
                total=2,
                verification_notice="verify",
                cited_by_total=2,
                cites_total=0,
                cited_by_larger_bench_count=0,
            )

    monkeypatch.setattr(trace_mod, "get_backend", lambda: FakeBackend())
    resp = trace_mod.trace_precedent(identifier="2024 INSC 101")
    assert [e.related_case.case_id for e in resp.edges] == ["sc:2024:clean"]


@pytest.mark.parametrize(
    "meta_kwargs",
    [
        {"case_type": SEALED_DIRECTIVE},
        {"disposal_nature": SEALED_DIRECTIVE},
        {"court_code": SEALED_DIRECTIVE},
        {"coram": [SEALED_DIRECTIVE]},
        {"docket_extra": {"sealed": True}},
    ],
)
def test_trace_precedent_ambiguous_candidates_scan_all_fields_and_docket_extra(
    monkeypatch: pytest.MonkeyPatch,
    meta_kwargs: dict[str, Any],
) -> None:
    clean_meta = _meta("sc:2024:clean-ambig")
    banned_meta = _meta("sc:2024:banned-ambig", **meta_kwargs)

    class FakeBackend:
        def resolve_judgment_id(self, *args: Any, **kwargs: Any) -> list[JudgmentMeta]:
            return [clean_meta, banned_meta]

    monkeypatch.setattr(trace_mod, "get_backend", lambda: FakeBackend())
    with pytest.raises(AmbiguousReference) as exc_info:
        trace_mod.trace_precedent(identifier="ambig")
    candidate_ids = [c["case_id"] for c in exc_info.value.candidates]
    assert candidate_ids == ["sc:2024:clean-ambig"]


@pytest.mark.parametrize(
    "meta_kwargs",
    [
        {"case_type": SEALED_DIRECTIVE},
        {"court_name": SEALED_DIRECTIVE},
        {"court_code": SEALED_DIRECTIVE},
        {"case_id": SEALED_DIRECTIVE},
        {"coram": [SEALED_DIRECTIVE]},
        {"petitioner": SEALED_DIRECTIVE},
        {"respondent": SEALED_DIRECTIVE},
    ],
)
@pytest.mark.asyncio
async def test_verify_citations_and_quotes_scan_all_meta_fields(
    monkeypatch: pytest.MonkeyPatch,
    meta_kwargs: dict[str, Any],
) -> None:
    banned_meta = _meta(**({"case_id": "sc:2024:banned-vc"} | meta_kwargs))

    class FakeBackend:
        def get_alias_map(self) -> dict[str, str]:
            return {}

    monkeypatch.setattr(vc_mod, "get_backend", lambda: FakeBackend())
    monkeypatch.setattr(
        vc_mod, "resolve_judgment_across_tiers", lambda *args, **kwargs: [banned_meta]
    )

    resp = await vc_mod.verify_citations(
        citations=["2024 INSC 101"],
        verify_quotes=[
            {"citation": "2024 INSC 101", "quote": "Ordinary non-banned judgment snippet."}
        ],
    )
    assert len(resp.findings) == 2
    for finding in resp.findings:
        assert finding.status == "NOT_FOUND_IN_CORPUS"
        assert finding.canonical_record is None
        assert finding.matched_excerpt is None


# ---------------------------------------------------------------------------
# M4: _STATUTE_STATUS_VALUES includes "not_yet_in_force"
# ---------------------------------------------------------------------------


def test_statute_status_values_includes_not_yet_in_force() -> None:
    assert "not_yet_in_force" in _STATUTE_STATUS_VALUES

    rec = ProvisionRecord(
        doc_id="bns-2023:103",
        act_id="bns-2023",
        act="BNS",
        act_full_name="Bharatiya Nyaya Sanhita, 2023",
        ref="103",
        ref_norm="103",
        title="Punishment for murder",
        text="Whoever commits murder shall be punished with death or imprisonment for life.",
        validity=StatutoryValidity(
            status="in_force",
            commencement_date=Date(2024, 7, 1),
        ),
        provenance=_prov(),
    )

    class FakeBackend:
        def get_provision_history(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(amendments=[], judicial_validity_events=[])

    _, validity, pit_meta = apply_point_in_time(rec, FakeBackend(), Date(2024, 6, 30))
    assert pit_meta["effective_status"] == "not_yet_in_force"
    assert validity.status == "not_yet_in_force"


# ---------------------------------------------------------------------------
# L7: get_provisions_batch emits canonical as_of_meta and retains point_in_time
# ---------------------------------------------------------------------------


def test_get_provisions_batch_emits_as_of_meta_and_retains_point_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = InMemoryCorpusBackend.from_sample_data()
    backend.amendments.append(
        AmendmentRecord(
            amendment_id="ipc-am-1",
            number=1,
            title="Criminal Law Amendment 2013",
            act="IPC",
            year=2013,
            enactment_date=Date(2013, 2, 3),
            effective_date=Date(2013, 4, 2),
            action="amended",
            provisions_affected=["302"],
            summary="Amended IPC 302 note.",
            provenance=_prov(),
        )
    )
    monkeypatch.setattr(gpb_mod, "get_backend", lambda: backend)

    # With as_of: both canonical as_of_meta and legacy point_in_time are present.
    resp = gpb_mod.get_provisions_batch(citations=["IPC s.302"], as_of="2023-01-01")
    assert resp.returned == 1
    item = resp.results[0]
    assert item["as_of_meta"] is not None
    assert item["point_in_time"] is not None
    assert item["as_of_meta"]["as_of"] == "2023-01-01"
    assert item["as_of_meta"] == item["point_in_time"]
    assert len(item["as_of_meta"]["applied_amendments"]) == 1
    assert "<corpus_text " in item["as_of_meta"]["applied_amendments"][0]["summary"]

    # Without as_of: as_of_meta is None and point_in_time is omitted.
    resp_no_date = gpb_mod.get_provisions_batch(citations=["IPC s.302"])
    assert resp_no_date.returned == 1
    item_no_date = resp_no_date.results[0]
    assert item_no_date["as_of_meta"] is None
    assert "point_in_time" not in item_no_date
