"""Hermetic test configuration for Nyaya MCP v2.0 (zero DATABASE_URL)."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from datetime import date as Date
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

if TYPE_CHECKING:
    from nyaya.config import Settings
    from nyaya.storage.memory_backend import InMemoryCorpusBackend


@pytest.fixture(autouse=True)
def offline_settings(monkeypatch: pytest.MonkeyPatch):
    from nyaya import config, storage

    for fn in (config.get_settings, config.get_rate_limit_settings):
        try:
            fn.cache_clear()
        except AttributeError:
            pass

    monkeypatch.delenv("DATABASE_URL", raising=False)

    yield

    storage.close_all()
    for fn in (config.get_settings, config.get_rate_limit_settings):
        try:
            fn.cache_clear()
        except AttributeError:
            pass


@pytest.fixture(scope="session")
def mini_corpus_paths(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    from tests.fixtures.mini_corpus.builder import build_mini_corpus

    return build_mini_corpus(tmp_path_factory.mktemp("session_mini_corpus"))


@pytest.fixture
def make_settings(tmp_path: Path) -> Callable[..., Settings]:
    def _factory(
        data_dir: Path | None = None,
        *,
        cache_dir: Path | None = None,
        **overrides: Any,
    ) -> Settings:
        from nyaya.config import Settings

        base_dir = data_dir if data_dir is not None else tmp_path
        defaults: dict[str, Any] = {
            "data_dir": base_dir,
            "cache_dir": cache_dir if cache_dir is not None else tmp_path / "cache",
            "bucket_endpoint": None,
            "bucket_name": None,
            "bucket_access_key_id": None,
            "bucket_secret_access_key": None,
            "bucket_region": "auto",
            "bucket_url_style": "vhost",
            "manifest_url": None,
            "commercial_safe_only": False,
            "offline_only": True,
            "duckdb_ext_dir": None,
            "log_level": "INFO",
            "port": 8000,
            "redis_url": None,
            "trusted_proxy_hops": 1,
        }
        defaults.update(overrides)
        return Settings(**defaults)

    return _factory


def _build_rich_memory_backend() -> InMemoryCorpusBackend:
    from nyaya.models import (
        AmendmentRecord,
        CitationEdgeRecord,
        ConcordanceEntry,
        InvalidatingJudgment,
        JudgmentMeta,
        ProvisionRecord,
        ProvisionRef,
        SourceProvenance,
        StatutoryValidity,
    )
    from nyaya.storage.memory_backend import InMemoryCorpusBackend

    backend = InMemoryCorpusBackend.from_sample_data()
    prov_safe = next(iter(backend.acts.values())).provenance
    prov_nc = SourceProvenance(
        source_id="ildc_research",
        source_name="ILDC Research Corpus",
        source_url="https://example.invalid/ildc",
        license_spdx="CC-BY-NC-4.0",
        commercial_safe=False,
        terms_status="non_commercial_only",
        as_of=Date(2026, 11, 22),
    )

    # Add struck-down IT Act s.66A
    p_66a = ProvisionRecord(
        doc_id="it-2000:66A",
        act_id="it-2000",
        act="ITAct",
        act_full_name="The Information Technology Act, 2000",
        ref="66A",
        ref_norm="66A",
        title="Punishment for sending offensive messages",
        text="Any person who sends, by means of a computer resource, any information that is grossly offensive...",
        validity=StatutoryValidity(
            status="struck_down",
            invalidating_judgment=InvalidatingJudgment(
                citation="(2015) 5 SCC 1",
                neutral_citation="2015 INSC 248",
                case_id="sc:2015:shreya_singhal",
                case_name="Shreya Singhal v. Union of India",
                decision_date=Date(2015, 3, 24),
                coram_size=2,
                effect="struck_down",
                holding_summary="Section 66A struck down in its entirety as violative of Article 19(1)(a).",
            ),
        ),
        provenance=prov_safe,
    )
    backend.provisions[p_66a.doc_id] = p_66a

    # Add concordance entry IPC 302 -> BNS 103
    backend.concordance.append(
        ConcordanceEntry(
            old_doc_id="ipc-1860:302",
            old_ref=ProvisionRef(act="IPC", ref="302", title="Punishment for murder"),
            new_doc_id="bns-2023:103",
            new_ref=ProvisionRef(act="BNS", ref="103", title="Punishment for murder"),
            mapping_type="one_to_one",
            substantive_delta="Restructured into sub-section (1) for murder and sub-section (2) for mob lynching.",
            punishment_delta="Added mob lynching clause in 103(2).",
            procedural_delta="Cognizable, non-bailable, triable by Court of Session.",
            savings_note="BNSS s.531: offences prior to 2024-07-01 continue under IPC.",
            verified_by="PRS Legislative Research",
            provenance=prov_safe,
        )
    )

    # Add Constitutional Amendment 42
    backend.amendments.append(
        AmendmentRecord(
            amendment_id="const-amend-42",
            number=42,
            title="The Constitution (Forty-second Amendment) Act, 1976",
            act="Constitution",
            year=1976,
            enactment_date=Date(1976, 12, 18),
            effective_date=Date(1977, 1, 3),
            action="amended",
            provisions_affected=["Preamble", "31C", "368"],
            summary="Inserted Socialist, Secular, and Integrity into the Preamble and amended Article 368.",
            provenance=prov_safe,
        )
    )

    # Add cross-reference edge
    backend.edges.append(
        CitationEdgeRecord(
            from_id="ipc-1860:302",
            from_kind="provision",
            to_id="bns-2023:103",
            to_kind="provision",
            relation="replaced_by",
            quoting_excerpt="IPC s.302 is replaced by BNS s.103(1).",
            from_ref=ProvisionRef(act="IPC", ref="302", title="Punishment for murder"),
            to_ref=ProvisionRef(act="BNS", ref="103", title="Punishment for murder"),
            provenance=prov_safe,
        )
    )

    # Add non-commercial ILDC judgment
    jm_nc = JudgmentMeta(
        case_id="ildc:2021:sample",
        court_tier="supreme_court",
        court_code="SCI",
        court_name="Supreme Court of India",
        neutral_citation="2021 INSC 999",
        reporter_citations=["2021 INSC 999"],
        title="Sample NC Research Case v. Union of India",
        decision_date=Date(2021, 5, 10),
        year=2021,
        bench_strength=3,
        snippet="Research-only judgment excerpt under CC-BY-NC-4.0.",
        provenance=prov_nc,
    )
    backend.judgments[jm_nc.case_id] = jm_nc
    return backend


@pytest.fixture
def rich_memory_backend() -> InMemoryCorpusBackend:
    return _build_rich_memory_backend()
