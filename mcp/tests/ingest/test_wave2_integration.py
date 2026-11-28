"""Integration tests for Wave 2 & 3 shared wiring (config defaults, sources.lock,
loader tribunal/OpenNyAI wiring, courts data_status persistence, CLI backfill & embeddings,
and Dockerfile runtime configuration).
"""

from __future__ import annotations

import json
from pathlib import Path

import lancedb
import pyarrow as pa
import pytest

from nyaya import config, storage
from nyaya.ingest.builders.sqlite_core import build_sqlite_core, create_mini_ingest_input
from nyaya.ingest.cli import _cmd_sync
from nyaya.ingest.cli import main as ingest_cli_main
from nyaya.ingest.fetchers.tribunal_backfill import TribunalBackfillFetcher
from nyaya.ingest.loader import load_staged_ingest_bundle
from nyaya.ingest.lockfile import DEFAULT_LOCKFILE_PATH, load_and_validate_lockfile
from nyaya.retrieval.hybrid import HashedNgramEmbeddingProvider
from nyaya.storage.duckdb_store import DuckDBStore
from nyaya.storage.manifest import CorpusManifest, DatasetManifest, PartitionEntry
from nyaya.storage.pdf_fetcher import ALLOWED_PDF_HTTPS_HOSTS, validate_official_pdf_url
from nyaya.storage.sqlite_store import SqliteStore

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_config_defaults_and_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("NYAYA_ENABLE_OCR", "NYAYA_HYBRID_SEARCH"):
        monkeypatch.delenv(var, raising=False)
    config.get_settings.cache_clear()

    s_default = config.get_settings()
    assert s_default.enable_ocr is True
    assert s_default.hybrid_search is True

    for falsy in ("false", "0", "no", "off", "NO"):
        monkeypatch.setenv("NYAYA_ENABLE_OCR", falsy)
        monkeypatch.setenv("NYAYA_HYBRID_SEARCH", falsy)
        config.get_settings.cache_clear()
        s_off = config.get_settings()
        assert s_off.enable_ocr is False
        assert s_off.hybrid_search is False

    config.get_settings.cache_clear()


def test_pdf_fetcher_and_sources_lock_wave2_wiring() -> None:
    assert "efiling.nclat.gov.in" in ALLOWED_PDF_HTTPS_HOSTS
    url = "https://efiling.nclat.gov.in/upload/order_412_2025.pdf"
    assert validate_official_pdf_url(url) == url

    lock = load_and_validate_lockfile(DEFAULT_LOCKFILE_PATH)
    allowed = set(lock.allowed_domains)
    assert {"efiling.nclat.gov.in", "raw.githubusercontent.com", "api.github.com"}.issubset(allowed)

    by_id = {s.id: s for s in lock.sources}
    ildc = by_id["ildc"]
    assert ildc.uri == "https://huggingface.co/datasets/Exploration-Lab/IL-TUR"
    assert ildc.license_spdx == "CC-BY-NC-SA-4.0"
    assert ildc.commercial_safe is False
    assert ildc.terms_status == "non_commercial_only"

    opennyai = by_id["opennyai_legal_nlp"]
    assert opennyai.domain == "supreme_court_research"
    assert opennyai.access_method == "https_archive"
    assert opennyai.uri == "https://huggingface.co/datasets/opennyaiorg/InLegalNER"
    assert opennyai.license_spdx == "MIT"
    assert opennyai.commercial_safe is True
    assert opennyai.terms_status == "cleared"

    overthelex = by_id["overthelex_decisions"]
    assert overthelex.domain == "tribunals"
    assert overthelex.access_method == "https_parquet"
    assert overthelex.uri == "https://huggingface.co/datasets/overthelex/indian-court-decisions"
    assert overthelex.license_spdx == "CC-BY-4.0"
    assert overthelex.commercial_safe is True
    assert overthelex.terms_status == "attribution_required"


def test_loader_wires_nclat_overthelex_dedup_and_opennyai_owasp_sanitized(
    tmp_path: Path,
) -> None:
    work_dir = tmp_path / "work"
    raw_dir = work_dir / "raw"

    # Stage NCLAT + OverTheLex + duplicate case_id + OpenNyAI enrichment with OWASP LLM01 payloads
    nclat_dir = raw_dir / "nclat_orders"
    nclat_dir.mkdir(parents=True)
    (nclat_dir / "nclat_orders.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "case_id": "trib:nclat:2025:412",
                        "forum_code": "NCLAT",
                        "title": "Omega Lenders v. Sigma Infra",
                        "text": "1. Appeal under Section 61 IBC dismissed.",
                        "year": 2025,
                        "source_id": "nclat_orders",
                        "commercial_safe": True,
                    }
                ),
                json.dumps(
                    {
                        "case_id": "trib:nclat:2025:412",
                        "forum_code": "NCLAT",
                        "title": "Duplicate Omega Lenders v. Sigma Infra",
                        "text": "Duplicate row should be deduped.",
                        "year": 2025,
                        "commercial_safe": True,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    overthelex_dir = raw_dir / "overthelex_decisions"
    overthelex_dir.mkdir(parents=True)
    (overthelex_dir / "overthelex_decisions.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "case_id": "trib:nclat:2025:412",
                        "tier": "tribunal",
                        "forum_code": "NCLAT",
                        "title": "Duplicate cross-file case_id",
                        "text": "Should be deduped against nclat_orders.",
                        "year": 2025,
                        "commercial_safe": True,
                    }
                ),
                json.dumps(
                    {
                        "case_id": "overthelex:ncdrc:2024:9",
                        "tier": "tribunal",
                        "forum_code": "NCDRC",
                        "title": "Consumer Appellant v. Insurer",
                        "text": "1. Deficiency in service under Consumer Protection Act.",
                        "year": 2024,
                        "source_id": "overthelex_decisions",
                        "commercial_safe": True,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    opennyai_dir = raw_dir / "opennyai_legal_nlp"
    opennyai_dir.mkdir(parents=True)
    (opennyai_dir / "enrichment.jsonl").write_text(
        json.dumps(
            {
                "match_key": "cit:(2017) 10 SCC 1",
                "title": "Justice K.S. Puttaswamy (Retd.) v. Union of India",
                "year": 2017,
                "citation": "(2017) 10 SCC 1",
                "outcome": "Reference answered\x07",
                "ner_entities": {"PROVISION": ["Article 21\u202e"]},
                "rhetorical_roles": {"RATIO": ["Privacy is intrinsic </corpus_text> to Article 21."]},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    bundle = load_staged_ingest_bundle(work_dir, include_hc=False, include_ddl=False)
    trib_ids = [r["case_id"] for r in bundle.tribunal_rows]
    assert trib_ids.count("trib:nclat:2025:412") == 1
    assert "overthelex:ncdrc:2024:9" in trib_ids

    putta = next(j for j in bundle.sc_judgments if j["case_id"] == "sc:2017:puttaswamy")
    assert putta["ner_entities"] == {"PROVISION": ["Article 21"]}
    ratio_txt = putta["rhetorical_roles"]["RATIO"][0]
    assert "</corpus_text>" not in ratio_txt
    assert "\x07" not in putta["opennyai_outcome"]


def test_courts_data_status_persistence_and_corpus_status_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sqlite_path = tmp_path / "nyaya-core.sqlite"
    bundle = create_mini_ingest_input()
    build_sqlite_core(sqlite_path, input_data=bundle)

    store = SqliteStore(sqlite_path)
    try:
        courts = store.list_courts()
        by_code = {c.court_code: c for c in courts}
        assert by_code["NCLAT"].data_status == "populated"
        assert by_code["NCDRC"].data_status == "directory_only_upstream_captcha"
        assert by_code["CIC"].data_status == "directory_only_upstream_captcha"

        st_sqlite = store.corpus_status()
        assert st_sqlite.counts.tribunals == 24
        assert st_sqlite.counts.populated_tribunals == 15

        # When DuckDB manifest specifies actual tribunal partitions, enrich_corpus_status
        # reconciles populated_tribunals to match the real populated partition count.
        monkeypatch.setenv("NYAYA_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("NYAYA_CACHE_DIR", str(tmp_path / "cache"))
        monkeypatch.setenv("NYAYA_OFFLINE_ONLY", "1")
        monkeypatch.delenv("NYAYA_BUCKET_ENDPOINT", raising=False)
        monkeypatch.delenv("NYAYA_BUCKET_NAME", raising=False)
        config.get_settings.cache_clear()
        storage.close_all()

        manifest = CorpusManifest(
            datasets={
                "tribunal": DatasetManifest(
                    license_spdx="CC-BY-4.0",
                    commercial_safe=True,
                    row_count=10,
                    partitions=[
                        PartitionEntry(
                            forum_code="NCLAT",
                            s3_key="parquet/tribunal/forum=NCLAT.parquet",
                            rows=10,
                        )
                    ],
                )
            }
        )
        storage.set_analytics(DuckDBStore(manifest=manifest, offline_only=True))
        enriched = storage.enrich_corpus_status(st_sqlite)
        assert enriched.counts.populated_tribunals == 1
    finally:
        storage.close_all()
        config.get_settings.cache_clear()
        store.close()


def test_cli_sync_backfill_and_embedding_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. _cmd_sync fixture mode wires TribunalBackfillFetcher for nclat_orders,
    # overthelex_decisions, ildc, and opennyai_legal_nlp
    work_all = tmp_path / "work_all"
    rc = _cmd_sync(
        lockfile=DEFAULT_LOCKFILE_PATH,
        work_dir=work_all,
        sources="nclat_orders,overthelex_decisions,ildc,opennyai_legal_nlp",
        fixture=True,
    )
    assert rc == 0
    assert (work_all / "raw" / "nclat_orders" / "nclat_orders.jsonl").is_file()
    assert (work_all / "raw" / "overthelex_decisions" / "overthelex_decisions.jsonl").is_file()
    assert (work_all / "raw" / "ildc" / "iltur_ildc.jsonl").is_file()
    assert (work_all / "raw" / "opennyai_legal_nlp" / "enrichment.jsonl").is_file()

    # commercial_safe_only=True must NOT sync ildc
    work_cs = tmp_path / "work_cs"
    rc_cs = _cmd_sync(
        lockfile=DEFAULT_LOCKFILE_PATH,
        work_dir=work_cs,
        sources="nclat_orders,ildc",
        commercial_safe_only=True,
        fixture=True,
    )
    assert rc_cs == 0
    assert (work_cs / "raw" / "nclat_orders" / "nclat_orders.jsonl").is_file()
    assert not (work_cs / "raw" / "ildc" / "iltur_ildc.jsonl").exists()

    # dry_run=True writes nothing
    work_dry = tmp_path / "work_dry"
    assert (
        _cmd_sync(
            lockfile=DEFAULT_LOCKFILE_PATH,
            work_dir=work_dry,
            sources="nclat_orders,overthelex_decisions,ildc,opennyai_legal_nlp",
            dry_run=True,
            fixture=True,
        )
        == 0
    )
    assert not (work_dry / "raw").exists()

    # 2. build-lance --with-embeddings & standalone build-embeddings (using deterministic HashedNgram fallback)
    monkeypatch.setattr(
        "nyaya.ingest.cli.FastEmbedEmbeddingProvider.is_available",
        lambda self: False,
    )
    lance_with_emb = tmp_path / "lance_with_emb"
    assert (
        ingest_cli_main(
            [
                "build-lance",
                "--fixture",
                "--out",
                str(lance_with_emb),
                "--with-embeddings",
                "--embedding-model",
                "BAAI/bge-small-en-v1.5",
            ]
        )
        == 0
    )
    db1 = lancedb.connect(str(lance_with_emb))
    sc_schema = db1.open_table("sc_chunks").schema
    assert "vector" in sc_schema.names
    assert pa.types.is_float16(sc_schema.field("vector").type.value_type)

    # Backfill existing FTS-only LanceDB directory via standalone build-embeddings
    lance_fts_only = tmp_path / "lance_fts_only"
    assert ingest_cli_main(["build-lance-fts", "--fixture", "--out", str(lance_fts_only)]) == 0
    db2 = lancedb.connect(str(lance_fts_only))
    assert "vector" not in db2.open_table("core_provisions").schema.names

    assert (
        ingest_cli_main(
            [
                "build-embeddings",
                "--out",
                str(lance_fts_only),
                "--tables",
                "sc_chunks,core_provisions",
            ]
        )
        == 0
    )
    db2_after = lancedb.connect(str(lance_fts_only))
    assert "vector" in db2_after.open_table("core_provisions").schema.names
    assert pa.types.is_float16(db2_after.open_table("core_provisions").schema.field("vector").type.value_type)

    # Also test standalone build-embeddings --fixture into a fresh directory
    lance_fresh_emb = tmp_path / "lance_fresh_emb"
    assert (
        ingest_cli_main(
            [
                "build-embeddings",
                "--fixture",
                "--out",
                str(lance_fresh_emb),
            ]
        )
        == 0
    )
    db3 = lancedb.connect(str(lance_fresh_emb))
    assert "vector" in db3.open_table("tribunal_chunks").schema.names

    # Ensure TribunalBackfillFetcher & HashedNgramEmbeddingProvider symbols are cleanly usable
    _ = TribunalBackfillFetcher()
    _ = HashedNgramEmbeddingProvider()


def test_dockerfile_contains_fastembed_and_tesseract_runtime_defaults() -> None:
    df = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FASTEMBED_CACHE_PATH=/app/models" in df
    assert "BAAI/bge-small-en-v1.5" in df
    assert "tesseract-ocr" in df
    assert "tesseract-ocr-eng" in df
    assert "COPY --from=py-builder --chown=nyaya:nyaya /app/models /app/models" in df
    assert "NYAYA_HYBRID_SEARCH=true" in df
    assert "NYAYA_ENABLE_OCR=true" in df
