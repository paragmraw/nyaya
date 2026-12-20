"""Tests for CLI wiring, Approach A flags, streaming embeddings, and fetch-baseline."""

from __future__ import annotations

import json
import re
from pathlib import Path

import lancedb
import pyarrow as pa
import pytest

from nyaya import __version__
from nyaya.ingest.builders.lance_fts import build_lance_fts_tables
from nyaya.ingest.builders.sqlite_core import create_mini_ingest_input
from nyaya.ingest.cli import _build_parser, _resolve_publish_clients
from nyaya.ingest.cli import main as ingest_cli_main
from nyaya.storage.manifest import CorpusManifest, DatasetManifest, PartitionEntry


def test_cli_fetch_baseline_handles_missing_and_valid_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = tmp_path / "baseline-manifest.json"
    # Missing env vars -> exits 0 cleanly without creating file
    for key in (
        "NYAYA_BUCKET_ENDPOINT",
        "NYAYA_BUCKET_NAME",
        "NYAYA_BUCKET_ACCESS_KEY_ID",
        "NYAYA_BUCKET_SECRET_ACCESS_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    assert ingest_cli_main(["fetch-baseline", "--out", str(out)]) == 0
    assert not out.exists()

    # Configured env vars + missing remote manifest -> exits 0 without file
    monkeypatch.setenv("NYAYA_BUCKET_ENDPOINT", "https://t3.storage.dev")
    monkeypatch.setenv("NYAYA_BUCKET_NAME", "nyaya-test")
    monkeypatch.setenv("NYAYA_BUCKET_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("NYAYA_BUCKET_SECRET_ACCESS_KEY", "sk")

    class _FakeBucket:
        payload: bytes | None = None

        def __init__(self, **_kwargs: object) -> None:
            pass

        def download_bytes(self, remote_key: str) -> bytes | None:
            assert remote_key == "current/manifest.json"
            return self.payload

    monkeypatch.setattr("nyaya.ingest.cli.Boto3BucketUploadClient", _FakeBucket)
    assert ingest_cli_main(["fetch-baseline", "--out", str(out)]) == 0
    assert not out.exists()

    # Valid remote manifest -> written atomically to --out
    sample = CorpusManifest(
        release_tag="corpus-v2026.12.01-1",
        lancedb_prefix="releases/corpus-v2026.12.01-1/lancedb",
        datasets={
            "supreme_court": DatasetManifest(
                license_spdx="CC-BY-4.0",
                row_count=10,
                partitions=[
                    PartitionEntry(
                        s3_key="releases/corpus-v2026.12.01-1/parquet/sc.parquet",
                        rows=10,
                        bytes=100,
                        sha256="a" * 64,
                    )
                ],
            )
        },
    )
    _FakeBucket.payload = json.dumps(sample.model_dump()).encode("utf-8")
    assert ingest_cli_main(["fetch-baseline", "--out", str(out)]) == 0
    assert out.is_file()
    loaded = CorpusManifest.model_validate_json(out.read_text(encoding="utf-8"))
    assert loaded.release_tag == "corpus-v2026.12.01-1"


def test_cli_sync_writes_summary_out_in_fixture_mode(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    summary_path = tmp_path / "sync-summary.json"
    rc = ingest_cli_main(
        [
            "sync",
            "--fixture",
            "--tier",
            "daily",
            "--work-dir",
            str(work_dir),
            "--summary-out",
            str(summary_path),
        ]
    )
    assert rc == 0
    assert summary_path.is_file()
    data = json.loads(summary_path.read_text(encoding="utf-8"))
    assert data["tier"] == "daily"
    assert "dattam_sc_judgments" in data["sources"]


def test_cli_build_lance_subset_and_gate_delta_and_publish_merge(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    build_dir = tmp_path / "build"
    work_dir.mkdir(parents=True, exist_ok=True)
    build_dir.mkdir(parents=True, exist_ok=True)

    # Create baseline manifest
    baseline_path = work_dir / "baseline-manifest.json"
    baseline = CorpusManifest(
        release_tag="corpus-v2026.12.01-1",
        core_sqlite={
            "s3_key": "releases/corpus-v2026.12.01-1/nyaya-core.sqlite.zst",
            "sha256": "c" * 64,
        },
        lancedb_prefix="releases/corpus-v2026.12.01-1/lancedb",
        lancedb_tables={
            "sc_chunks": "releases/corpus-v2026.12.01-1/lancedb",
            "hc_hot_chunks": "releases/corpus-v2026.12.01-1/lancedb",
            "core_provisions": "releases/corpus-v2026.12.01-1/lancedb",
        },
        datasets={
            "district_court": DatasetManifest(
                license_spdx="CC-BY-NC-SA-4.0",
                commercial_safe=False,
                terms_status="non_commercial_only",
                row_count=5,
                partitions=[
                    PartitionEntry(
                        state_code="dl",
                        year_min=2020,
                        year_max=2020,
                        rows=5,
                        s3_key="releases/corpus-v2026.12.01-1/parquet/district_court/state=dl/year=2020.parquet",
                        bytes=100,
                        sha256="b" * 64,
                    )
                ],
            )
        },
    )
    baseline_path.write_text(json.dumps(baseline.model_dump()), encoding="utf-8")

    # Build subset LanceDB + Parquets via CLI
    assert (
        ingest_cli_main(
            [
                "build-lance",
                "--fixture",
                "--work-dir",
                str(work_dir),
                "--out",
                str(build_dir / "lancedb"),
                "--duckdb-memory-limit",
                "64MB",
                "--duckdb-threads",
                "1",
                "--lance-tables",
                "sc_chunks,hc_hot_chunks",
            ]
        )
        == 0
    )
    db = lancedb.connect(str(build_dir / "lancedb"))
    tbls = set(db.list_tables().tables)
    assert tbls == {"sc_chunks", "hc_hot_chunks"}

    assert (
        ingest_cli_main(
            [
                "build-parquet",
                "--fixture",
                "--work-dir",
                str(work_dir),
                "--out",
                str(build_dir / "parquet"),
                "--duckdb-memory-limit",
                "64MB",
                "--zstd-level",
                "6",
                "--datasets",
                "supreme_court,high_court",
            ]
        )
        == 0
    )
    manifest_data = json.loads((build_dir / "manifest.json").read_text(encoding="utf-8"))
    assert set(manifest_data["datasets"].keys()) == {"supreme_court", "high_court"}

    report_path = build_dir / "gate-report.json"
    assert (
        ingest_cli_main(
            [
                "gate",
                "--build-dir",
                str(build_dir),
                "--report",
                str(report_path),
                "--delta-mode",
                "--baseline-manifest",
                str(baseline_path),
                "--lance-tables",
                "sc_chunks,hc_hot_chunks",
                "--allow-regression",
            ]
        )
        == 0
    )
    assert (build_dir / "gate-pass.json").is_file()
    assert report_path.is_file()

    assert (
        ingest_cli_main(
            [
                "publish",
                "--build-dir",
                str(build_dir),
                "--target",
                "all",
                "--tag",
                "corpus-v2026.12.07-99",
                "--merge-baseline",
                "--baseline-manifest",
                str(baseline_path),
                "--delta-mode",
                "--dry-run",
            ]
        )
        == 0
    )


def test_cli_build_embeddings_streams_without_full_table_to_arrow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nyaya.retrieval.hybrid import FastEmbedEmbeddingProvider

    monkeypatch.setattr(FastEmbedEmbeddingProvider, "is_available", lambda self: False)

    lance_dir = tmp_path / "lancedb"
    bundle = create_mini_ingest_input()
    build_lance_fts_tables(lance_dir, input_data=bundle, tables={"sc_chunks"})

    # Guard against calling full-table to_arrow() on LanceTable during build-embeddings
    from lancedb.table import LanceTable

    def _forbid_to_arrow(*_args: object, **_kwargs: object) -> pa.Table:
        raise AssertionError("build-embeddings must stream via to_batches(), not tbl.to_arrow()")

    monkeypatch.setattr(LanceTable, "to_arrow", _forbid_to_arrow)

    rc = ingest_cli_main(
        [
            "build-embeddings",
            "--work-dir",
            str(tmp_path / "work"),
            "--out",
            str(lance_dir),
            "--tables",
            "sc_chunks",
            "--batch-size",
            "1",
        ]
    )
    assert rc == 0
    db = lancedb.connect(str(lance_dir))
    tbl = db.open_table("sc_chunks")
    assert "vector" in tbl.schema.names
    assert tbl.count_rows() > 1
    assert not (lance_dir / "sc_chunks__emb_staging.lance").exists()


def test_resolve_publish_clients_passes_url_style_and_fails_when_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "NYAYA_BUCKET_ENDPOINT",
        "NYAYA_BUCKET_NAME",
        "NYAYA_BUCKET_ACCESS_KEY_ID",
        "NYAYA_BUCKET_SECRET_ACCESS_KEY",
        "GITHUB_TOKEN",
        "GH_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("nyaya.ingest.cli.shutil.which", lambda _name: None)

    with pytest.raises(RuntimeError, match="No publish upload clients configured"):
        _resolve_publish_clients(target="all", tag="t1", dry_run=False)

    captured: dict[str, object] = {}

    class _FakeBoto:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr("nyaya.ingest.cli.Boto3BucketUploadClient", _FakeBoto)
    monkeypatch.setenv("NYAYA_BUCKET_ENDPOINT", "t3.storage.dev")
    monkeypatch.setenv("NYAYA_BUCKET_NAME", "nyaya")
    monkeypatch.setenv("NYAYA_BUCKET_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("NYAYA_BUCKET_SECRET_ACCESS_KEY", "sk")
    monkeypatch.setenv("NYAYA_BUCKET_URL_STYLE", "path")

    bucket, public = _resolve_publish_clients(target="railway-bucket", tag="t1", dry_run=False)
    assert bucket is not None
    assert public is None
    assert captured["url_style"] == "path"


def test_cli_build_parquet_forwards_baseline_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def _fake_build_compacted_parquets(out_root: Path, **kwargs: object) -> Path:
        captured["out_root"] = out_root
        captured.update(kwargs)
        return out_root / "manifest.json"

    monkeypatch.setattr("nyaya.ingest.cli.build_compacted_parquets", _fake_build_compacted_parquets)

    bm = tmp_path / "baseline-manifest.json"
    bm.write_text("{}", encoding="utf-8")

    rc = ingest_cli_main(
        [
            "build-parquet",
            "--fixture",
            "--work-dir",
            str(tmp_path / "work"),
            "--out",
            str(tmp_path / "build" / "parquet"),
            "--datasets",
            "supreme_court,high_court",
            "--hc-year-from",
            "2020",
            "--baseline-manifest",
            str(bm),
        ]
    )
    assert rc == 0
    assert captured["baseline_manifest"] == bm
    assert captured["datasets"] == {"supreme_court", "high_court"}
    assert captured["hc_year_from"] == 2020


def test_cli_parser_version_and_dynamic_default_release_tag() -> None:
    parser = _build_parser()
    assert parser.description is not None
    assert f"Nyaya v{__version__}" in parser.description
    assert "v2.1" not in parser.description

    tag_re = re.compile(r"^corpus-v\d{4}\.\d{2}\.\d{2}$")
    pub_args = parser.parse_args(["publish", "--dry-run"])
    all_args = parser.parse_args(["all", "--fixture", "--dry-run"])
    assert tag_re.match(pub_args.tag), f"Unexpected publish default tag: {pub_args.tag!r}"
    assert tag_re.match(all_args.tag), f"Unexpected all default tag: {all_args.tag!r}"
    assert pub_args.tag != "v2026.11.22"
    assert all_args.tag != "v2026.11.22"
