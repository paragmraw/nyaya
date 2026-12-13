"""TDD performance & query-plan tests for SqliteStore, verify_citations, and get_judgment."""

from __future__ import annotations

import asyncio
import importlib
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from nyaya import storage
from nyaya.models import JudgmentContent, JudgmentExcerpt, JudgmentMeta
from nyaya.storage.sqlite_store import SqliteStore
from nyaya.tools.get_judgment import resolve_judgment_across_tiers
from tests.fixtures.mini_corpus.builder import MINI_SQLITE_DDL

pytestmark = pytest.mark.slow

vc_mod = importlib.import_module("nyaya.tools.verify_citations")


@pytest.fixture
def sqlite_store(mini_corpus_paths: dict[str, Path]):
    store = SqliteStore(mini_corpus_paths["sqlite"])
    try:
        yield store
    finally:
        store.close()


def _trace_queries(store: SqliteStore) -> list[str]:
    queries: list[str] = []
    con = store._conn()
    con.set_trace_callback(queries.append)
    return queries


def test_sqlite_store_immutable_caches_and_close(sqlite_store: SqliteStore) -> None:
    # Cache attributes exist from __init__
    assert sqlite_store._alias_map_cache is None
    assert sqlite_store._act_lookup_cache is None
    assert sqlite_store._act_lookup_any_juris is None
    assert sqlite_store._table_cols_cache == {}

    queries = _trace_queries(sqlite_store)
    try:
        # 1. get_alias_map() populates once and returns a shallow copy
        m1 = sqlite_store.get_alias_map()
        assert m1["ipc"] == "IPC"
        count_after_first = len(queries)
        assert count_after_first > 0
        m1["__mutated__"] = "SHOULD_NOT_STICK"

        m2 = sqlite_store.get_alias_map()
        assert "__mutated__" not in m2
        assert len(queries) == count_after_first

        # 2. _resolve_act_id() populates once and resolves in O(1)
        queries.clear()
        assert sqlite_store._resolve_act_id("IPC") == sqlite_store._resolve_act_id("ipc")
        assert sqlite_store._resolve_act_id("MH-MOFA", jurisdiction="Maharashtra") is not None
        assert len(queries) > 0

        queries.clear()
        assert sqlite_store._resolve_act_id("IPC") is not None
        assert sqlite_store._resolve_act_id("MH-MOFA", jurisdiction="Maharashtra") is not None
        assert sqlite_store._resolve_act_id("unknown-act-xyz") is None
        assert queries == []

        # 3. _table_columns() caches per table
        con = sqlite_store._conn()
        queries.clear()
        cols1 = sqlite_store._table_columns(con, "citation_edges")
        assert "from_id" in cols1
        assert len(queries) == 1
        cols2 = sqlite_store._table_columns(con, "citation_edges")
        assert cols2 == cols1
        assert len(queries) == 1
    finally:
        sqlite_store._conn().set_trace_callback(None)

    sqlite_store.close()
    assert sqlite_store._alias_map_cache is None
    assert sqlite_store._act_lookup_cache is None
    assert sqlite_store._act_lookup_any_juris is None
    assert sqlite_store._table_cols_cache == {}


def test_resolve_act_id_priority_acts_before_aliases(tmp_path: Path) -> None:
    db_path = tmp_path / "act_priority.sqlite"
    con = sqlite3.connect(db_path)
    try:
        con.executescript(MINI_SQLITE_DDL)
        con.execute(
            "INSERT INTO sources VALUES ('s1','Src','https://example.invalid','CC-BY-4.0',1,'cleared','v1','2026-01-01',?,'10',NULL)",
            ("a" * 64,),
        )
        con.executemany(
            "INSERT INTO acts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("act-a", "ALPHA", "Alpha Act", 2000, None, "Central", "central_act", "in_force", None, None, None, "sqlite_core", "s1", 1, "2026-01-01"),
                ("act-b", "BETA", "Beta Act", 2001, None, "Central", "central_act", "in_force", None, None, None, "sqlite_core", "s1", 1, "2026-01-01"),
            ],
        )
        # Alias collides with short_name of act-a; acts.short_name must win
        con.execute("INSERT INTO act_aliases VALUES ('alpha', 'act-b')")
        con.execute("INSERT INTO act_aliases VALUES ('beta-alias', 'act-b')")
        con.commit()
    finally:
        con.close()

    store = SqliteStore(db_path)
    try:
        assert store._resolve_act_id("alpha") == "act-a"
        assert store._resolve_act_id("alpha", jurisdiction="Central") == "act-a"
        assert store._resolve_act_id("beta-alias") == "act-b"
        assert store._resolve_act_id("beta-alias", jurisdiction="MH") is None
    finally:
        store.close()


def test_resolve_judgment_id_index_friendly_and_no_title_like_for_structured(
    sqlite_store: SqliteStore,
) -> None:
    queries = _trace_queries(sqlite_store)
    try:
        # 1. Exact case_id -> single PK seek
        queries.clear()
        res = sqlite_store.resolve_judgment_id("sc:1973:kesavananda")
        assert len(res) == 1
        assert len(queries) == 1
        assert "jm.case_id =" in queries[0]

        # 2. Parsed missing citations must NOT fall through to LIKE or multi-OR scan
        for cit in ("2099 INSC 99999", "2099:DHC:99999", "AIR 2099 SC 99999", "(2099) 1 SCC 999"):
            queries.clear()
            assert sqlite_store.resolve_judgment_id(cit) == []
            assert not any("LIKE" in q.upper() for q in queries), f"Unexpected LIKE for {cit}: {queries}"
            assert not any(" OR " in q for q in queries), f"Unexpected OR scan for {cit}: {queries}"

        # 3. Structured prefixes hc:, trib:, reg: (case-insensitive) must NOT run LIKE
        for prefix in ("hc:7_26:2024:missing", "HC:missing", "trib:nclat:missing", "REG:sebi:missing"):
            queries.clear()
            assert sqlite_store.resolve_judgment_id(prefix) == []
            assert not any("LIKE" in q.upper() for q in queries), f"Unexpected LIKE for {prefix}: {queries}"

        # 4. Lowercase CNR matches indexed jm.cnr without upper(jm.cnr) fallback
        hc = sqlite_store.resolve_judgment_id("2024:DHC:1234")[0]
        assert hc.cnr is not None
        queries.clear()
        found_cnr = sqlite_store.resolve_judgment_id(hc.cnr.lower())
        assert len(found_cnr) == 1 and found_cnr[0].case_id == hc.case_id
        assert not any("upper(jm.cnr)" in q for q in queries)

        # 5. Plain title fallback still works
        assert len(sqlite_store.resolve_judgment_id("Kesavananda")) >= 1
    finally:
        sqlite_store._conn().set_trace_callback(None)


def test_resolve_judgment_ids_batch_chunking_and_cs_filter(tmp_path: Path) -> None:
    db_path = tmp_path / "batch_judgments.sqlite"
    con = sqlite3.connect(db_path)
    try:
        con.executescript(MINI_SQLITE_DDL)
        con.executemany(
            "INSERT INTO sources VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("s_cs", "CS", "https://example.invalid", "CC-BY-4.0", 1, "cleared", "v1", "2026-01-01", "a" * 64, 550, None),
                ("s_nc", "NC", "https://example.invalid", "CC-BY-NC-4.0", 0, "non_commercial_only", "v1", "2026-01-01", "b" * 64, 1, None),
            ],
        )
        rows = [
            (
                f"sc:2020:{i}", "sc", "SC", "Supreme Court", None, None, f"2020 INSC {i}",
                None, None, None, f"Case {i}", None, None, "2020-01-01", 2020,
                None, None, 2, None, None, "[]", 1, None, None,
                "https://example.invalid", f"h{i}", 0, 0, "s_cs", 1,
            )
            for i in range(550)
        ]
        rows.append(
            (
                "sc:2020:nc", "sc", "SC", "Supreme Court", None, None, "2020 INSC 9999",
                None, None, None, "NC Case", None, None, "2020-01-01", 2020,
                None, None, 2, None, None, "[]", 1, None, None,
                "https://example.invalid", "hnc", 0, 0, "s_nc", 0,
            )
        )
        con.executemany(
            "INSERT INTO judgments_meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        con.commit()
    finally:
        con.close()

    store = SqliteStore(db_path)
    queries = _trace_queries(store)
    try:
        ids = [f"sc:2020:{i}" for i in range(550)] + ["sc:2020:0", "", "  ", "sc:2020:nc", "missing"]
        res_all = store.resolve_judgment_ids_batch(ids, commercial_safe_only=False)
        assert len(res_all) == 551
        assert "sc:2020:nc" in res_all
        assert len(queries) == 2  # 552 unique non-empty IDs -> 2 chunks of <= 500

        res_cs = store.resolve_judgment_ids_batch(ids, commercial_safe_only=True)
        assert len(res_cs) == 550
        assert "sc:2020:nc" not in res_cs
        assert store.resolve_judgment_ids_batch([]) == {}
    finally:
        store._conn().set_trace_callback(None)
        store.close()


def test_count_larger_bench_citations_and_trace_precedent_no_n_plus_1(tmp_path: Path) -> None:
    db_path = tmp_path / "trace_batch.sqlite"
    con = sqlite3.connect(db_path)
    try:
        con.executescript(MINI_SQLITE_DDL)
        con.execute(
            "INSERT INTO sources VALUES ('s1','Src','https://example.invalid','CC-BY-4.0',1,'cleared','v1','2026-01-01',?,20,NULL)",
            ("a" * 64,),
        )
        jrows = [
            (
                "sc:target", "sc", "SC", "Supreme Court", None, None, "1973 INSC 1",
                None, None, None, "Target Case", None, None, "1973-04-24", 1973,
                None, None, 3, None, None, "[]", 1, None, None,
                "https://example.invalid", "ht", 0, 12, "s1", 1,
            )
        ]
        edges = []
        for i in range(12):
            cid = f"sc:citer:{i}"
            bstr = 5 if i < 4 else 2
            jrows.append(
                (
                    cid, "sc", "SC", "Supreme Court", None, None, f"2020 INSC {i + 1}",
                    None, None, None, f"Citer {i}", None, None, "2020-01-01", 2020,
                    None, None, bstr, None, None, "[]", 1, None, None,
                    "https://example.invalid", f"h{i}", 0, 0, "s1", 1,
                )
            )
            edges.append((i + 1, cid, "judgment", "sc:target", "judgment", "cites", None, None, 2020, bstr, "unverified_automated"))
        con.executemany(
            "INSERT INTO judgments_meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            jrows,
        )
        con.executemany(
            "INSERT INTO citation_edges VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            edges,
        )
        con.commit()
    finally:
        con.close()

    store = SqliteStore(db_path)
    queries = _trace_queries(store)
    try:
        assert store.count_larger_bench_citations("sc:target", 3) == 4
        assert store.count_larger_bench_citations("sc:target") == 4

        queries.clear()
        trace = store.trace_precedent("sc:target", direction="cited_by", limit=25)
        assert trace.total == 12
        assert trace.cited_by_larger_bench_count == 4
        # Must batch-resolve citers in 1 IN (...) query rather than 12 separate resolve_judgment_id calls
        jm_selects = [q for q in queries if "FROM judgments_meta" in q]
        assert len(jm_selects) <= 2, f"Expected batched judgments_meta query, got {len(jm_selects)}: {jm_selects}"
    finally:
        store._conn().set_trace_callback(None)
        store.close()


def test_get_cross_refs_union_all_and_batched_provision_refs(tmp_path: Path) -> None:
    db_path = tmp_path / "cross_refs.sqlite"
    con = sqlite3.connect(db_path)
    try:
        con.executescript(MINI_SQLITE_DDL)
        con.execute(
            "INSERT INTO sources VALUES ('s1','Src','https://example.invalid','CC-BY-4.0',1,'cleared','v1','2026-01-01',?,10,NULL)",
            ("a" * 64,),
        )
        con.execute(
            "INSERT INTO acts VALUES ('ipc','IPC','Indian Penal Code',1860,NULL,'Central','central_act','in_force',NULL,NULL,NULL,'sqlite_core','s1',1,'2026-01-01')"
        )
        provs = [
            (f"ipc:{i}", "ipc", "IPC", "section", str(i), str(i), i, None, None, None, f"Sec {i}", f"Text {i}", "in_force", None, None, "{}", "s1", "https://example.invalid", f"h{i}", 1)
            for i in range(1, 9)
        ]
        con.executemany("INSERT INTO provisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", provs)
        edges = [
            (1, "ipc:1", "provision", "ipc:2", "provision", "references", None, None, 2020, None, "unverified_automated"),
            (2, "ipc:1", "provision", "ipc:3", "provision", "references", None, None, 2021, None, "unverified_automated"),
            (3, "ipc:4", "provision", "ipc:1", "provision", "cites", None, None, 2022, None, "unverified_automated"),
            (4, "ipc:5", "provision", "ipc:1", "provision", "amends", None, None, 2023, None, "unverified_automated"),
            # Self-loop must not be double-counted in direction='both'
            (5, "ipc:1", "provision", "ipc:1", "provision", "interprets", None, None, 2024, None, "unverified_automated"),
        ]
        con.executemany("INSERT INTO citation_edges VALUES (?,?,?,?,?,?,?,?,?,?,?)", edges)
        con.commit()
    finally:
        con.close()

    store = SqliteStore(db_path)
    queries = _trace_queries(store)
    try:
        recs, total = store.get_cross_refs("ipc:1", direction="both")
        assert total == 5
        assert len(recs) == 5
        assert all(r.from_ref is not None and r.to_ref is not None for r in recs)

        assert not any(" OR to_id =" in q for q in queries)
        assert any("UNION ALL" in q for q in queries)
        prov_queries = [q for q in queries if "FROM provisions p" in q]
        assert len(prov_queries) == 1
        assert "WHERE p.doc_id IN (" in prov_queries[0]
    finally:
        store._conn().set_trace_callback(None)
        store.close()


def test_verify_citations_uses_count_helper_and_caches_within_call(
    mini_corpus_paths: dict[str, Path],
) -> None:
    store = SqliteStore(mini_corpus_paths["sqlite"])
    storage.set_backend(store)
    try:
        calls: list[str] = []
        orig_count = store.count_larger_bench_citations

        def _spy_count(case_id: str, target_bench_strength: int | None = None) -> int:
            calls.append(case_id)
            return orig_count(case_id, target_bench_strength)

        with (
            patch.object(store, "count_larger_bench_citations", side_effect=_spy_count),
            patch.object(store, "trace_precedent", side_effect=AssertionError("trace_precedent must not be called")),
        ):
            resp, _ = vc_mod._run_verify_citations(
                text="See AIR 1973 SC 1461 and again AIR 1973 SC 1461. Also IPC s.302 and s. 302 of IPC.",
                citations=["AIR 1973 SC 1461", "IPC s. 302"],
            )
        # AIR 1973 SC 1461 appeared 3 times, IPC 302 appeared 3 times -> audited once each
        assert len(calls) == 1
        sc_findings = [f for f in resp.findings if "1973" in f.raw_citation]
        # Repeated mentions of the same citation are deduplicated to one
        # finding per unique citation key (the text occurrence and the explicit
        # citations[] entry produce at most two distinct keys).
        assert 1 <= len(sc_findings) <= 2
        if len(sc_findings) == 2:
            assert sc_findings[0] is not sc_findings[1]
        assert sc_findings[0].cited_by_larger_bench_count == 0
        assert store.count_larger_bench_citations("sc:1973:kesavananda", 5) == 1
    finally:
        storage.close_all()


@pytest.mark.asyncio
async def test_verify_citations_pdf_candidates_concurrent(
    mini_corpus_paths: dict[str, Path],
) -> None:
    store = SqliteStore(mini_corpus_paths["sqlite"])
    storage.set_backend(store)

    in_flight = 0
    max_in_flight = 0

    class _ConcurrentFetcher:
        async def fetch_document_text(self, jm: JudgmentMeta) -> str:
            return "Basic structure doctrine cannot be amended."

        async def fetch_and_read(self, jm: JudgmentMeta, **_kwargs: Any) -> JudgmentContent:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                await asyncio.sleep(0.03)
                return JudgmentContent(
                    case_id=jm.case_id,
                    mode="search_within",
                    extraction_quality="verified",
                    extraction_method="pypdfium2_s3_pdf",
                    excerpts=[
                        JudgmentExcerpt(
                            para_num=7,
                            text=f"Verified quote for {jm.case_id}: basic structure doctrine cannot be amended.",
                        )
                    ],
                    total_pages=10,
                )
            finally:
                in_flight -= 1

    storage.set_pdf_fetcher(_ConcurrentFetcher())  # type: ignore[arg-type]
    # Ensure pdf_s3_bucket/key exist on Kesavananda meta returned by resolve_judgment_across_tiers
    hc_meta = store.resolve_judgment_id("AIR 1973 SC 1461")[0].model_copy(
        update={"pdf_s3_bucket": "nyaya-bucket", "pdf_s3_key": "sc/1973/kes.pdf"}
    )
    quotes = [
        {"citation": "AIR 1973 SC 1461", "quote": "basic structure doctrine cannot be amended"}
        for _ in range(6)
    ]

    class _Settings:
        offline_only = False

    try:
        with (
            patch.object(vc_mod, "get_settings", return_value=_Settings()),
            patch.object(vc_mod, "resolve_judgment_across_tiers", return_value=[hc_meta]),
        ):
            resp = await vc_mod.verify_citations(verify_quotes=quotes)
        assert max_in_flight > 1
        # PDF audits are deliberately capped per request (F47).
        assert max_in_flight <= 3
        assert len(resp.findings) == 6
        verified = [f for f in resp.findings if f.status == "QUOTE_VERIFIED"]
        assert len(verified) == 3
        assert all(f.matched_para_num == 7 for f in verified)
        assert resp.summary.get("QUOTE_VERIFIED") == 3
    finally:
        storage.close_all()


def test_resolve_judgment_across_tiers_short_circuits_sc_citations(
    mini_corpus_paths: dict[str, Path],
) -> None:
    store = SqliteStore(mini_corpus_paths["sqlite"])
    storage.set_backend(store)

    lance_calls: list[str] = []
    duck_calls: list[str] = []

    class _SpyLance:
        def lookup_judgment_by_id(self, ident: str, **_kwargs: Any):
            lance_calls.append(ident)
            return None, []

    class _SpyAnalytics:
        def lookup_judgment_by_id(self, ident: str, **_kwargs: Any):
            duck_calls.append(ident)
            return None, None

    class _SpyRetrieval:
        lance = _SpyLance()

    storage.set_retrieval(_SpyRetrieval())  # type: ignore[arg-type]
    storage.set_analytics(_SpyAnalytics())  # type: ignore[arg-type]
    try:
        for sc_cit in ("2099 INSC 999", "(2099) 1 SCC 999", "[2099] 1 SCR 999", "AIR 2099 SC 999"):
            assert resolve_judgment_across_tiers(sc_cit, commercial_safe_only=False) == []
        assert lance_calls == []
        assert duck_calls == []

        # Non-SC citations still fall through to LanceDB / DuckDB
        assert resolve_judgment_across_tiers("AIR 2099 Bom 999", commercial_safe_only=False) == []
        assert len(lance_calls) == 1
        assert len(duck_calls) == 1
    finally:
        storage.close_all()


def test_resolve_judgment_id_title_with_embedded_statute_citation(tmp_path: Path) -> None:
    db_path = tmp_path / "title_statute.sqlite"
    con = sqlite3.connect(db_path)
    try:
        con.executescript(MINI_SQLITE_DDL)
        con.execute(
            "INSERT INTO sources VALUES ('s1','Src','https://example.invalid','CC-BY-4.0',1,'cleared','v1','2026-01-01',?,'1',NULL)",
            ("a" * 64,),
        )
        con.execute(
            "INSERT INTO judgments_meta (case_id,tier,court_code,court_name,title,source_url,text_sha256,source_id,commercial_safe) "
            "VALUES ('sc:1993:art143','sc','SCI','Supreme Court of India','In re Article 143 Reference','https://example.invalid',?,'s1',1)",
            ("b" * 64,),
        )
        con.commit()
    finally:
        con.close()

    store = SqliteStore(db_path)
    try:
        metas = store.resolve_judgment_id("In re Article 143")
        assert len(metas) == 1
        assert metas[0].case_id == "sc:1993:art143"
    finally:
        store.close()


async def test_verify_citations_cache_hit_updates_parsed_dict(
    mini_corpus_paths: dict[str, Path],
) -> None:
    store = SqliteStore(mini_corpus_paths["sqlite"])
    storage.set_backend(store)
    try:
        resp = await vc_mod.verify_citations(
            text="Under IPC s. 302 and IPC s. 302(1), murder is punishable.",
            compact=False,
        )
        assert len(resp.findings) == 2
        assert resp.findings[0].parsed is not None
        assert resp.findings[1].parsed is not None
        assert resp.findings[0].parsed["raw_text"] != resp.findings[1].parsed["raw_text"]
        assert resp.findings[0].parsed["span"] != resp.findings[1].parsed["span"]
        assert resp.findings[0].parsed["sub_ref"] is None
        assert resp.findings[1].parsed["sub_ref"] == "(1)"
    finally:
        storage.close_all()


def test_sqlite_store_closed_guard_prevents_conn_leak(
    mini_corpus_paths: dict[str, Path],
) -> None:
    from nyaya.exceptions import StorageUnavailable

    store = SqliteStore(mini_corpus_paths["sqlite"])
    store.close()
    with pytest.raises(StorageUnavailable):
        store._conn()
    assert store._conns == set()
