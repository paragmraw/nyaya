"""Tests for the atomic blue/green publisher (`publish.py`) and `nyaya-ingest` CLI (`cli.py`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from nyaya.ingest.builders.lance_fts import build_lance_fts_tables
from nyaya.ingest.builders.parquet_compact import build_compacted_parquets
from nyaya.ingest.builders.sqlite_core import build_sqlite_core, create_mini_ingest_input
from nyaya.ingest.cli import main as ingest_cli_main
from nyaya.ingest.gate import run_quality_gate
from nyaya.ingest.publish import (
    InMemoryUploadClient,
    PublishGateError,
    publish_release,
)


def _build_gated_dir(tmp_path: Path) -> Path:
    bundle = create_mini_ingest_input()
    build_sqlite_core(tmp_path / "nyaya-core.sqlite", input_data=bundle)
    build_lance_fts_tables(tmp_path / "lancedb", input_data=bundle)
    build_compacted_parquets(tmp_path, input_data=bundle)
    report = run_quality_gate(tmp_path)
    assert report.passed
    return tmp_path


def test_publish_refuses_when_gate_pass_missing(tmp_path: Path) -> None:
    bundle = create_mini_ingest_input()
    build_sqlite_core(tmp_path / "nyaya-core.sqlite", input_data=bundle)
    build_compacted_parquets(tmp_path, input_data=bundle)
    # No run_quality_gate() called -> gate-pass.json is absent

    bucket_client = InMemoryUploadClient()
    with pytest.raises(PublishGateError, match="gate-pass.json"):
        publish_release(
            tmp_path,
            tag="v2026.11.22",
            target="railway-bucket",
            bucket_client=bucket_client,
        )
    assert len(bucket_client.uploads) == 0


def test_publish_refuses_when_artifact_sha256_drifted_after_gate(tmp_path: Path) -> None:
    build_dir = _build_gated_dir(tmp_path)
    # Tamper with nyaya-core.sqlite AFTER gate-pass.json was signed
    with (build_dir / "nyaya-core.sqlite").open("ab") as f:
        f.write(b"tampered-bytes")

    bucket_client = InMemoryUploadClient()
    with pytest.raises(PublishGateError, match="SHA-256|drifted|mismatch"):
        publish_release(
            build_dir,
            tag="v2026.11.22",
            target="railway-bucket",
            bucket_client=bucket_client,
        )
    assert len(bucket_client.uploads) == 0


def test_publish_uploads_immutable_release_before_atomic_current_manifest_swap(
    tmp_path: Path,
) -> None:
    build_dir = _build_gated_dir(tmp_path)
    bucket_client = InMemoryUploadClient()
    public_client = InMemoryUploadClient()

    result = publish_release(
        build_dir,
        tag="v2026.11.22",
        target="all",
        bucket_client=bucket_client,
        public_client=public_client,
    )
    assert result.tag == "v2026.11.22"
    assert len(bucket_client.upload_order) >= 5
    assert len(public_client.upload_order) >= 5

    # Blue/green invariant: every immutable `releases/v2026.11.22/...` key (including LanceDB!)
    # is uploaded BEFORE `current/manifest.json` is atomically swapped at the very end!
    # Live `lancedb/` prefix must NEVER be overwritten in place.
    assert bucket_client.upload_order[-1] == "current/manifest.json"
    for key in bucket_client.upload_order[:-1]:
        assert key.startswith("releases/v2026.11.22/"), f"Unexpected pre-swap key: {key}"
    assert not any(k.startswith("lancedb/") for k in bucket_client.upload_order)
    lance_keys = [k for k in bucket_client.upload_order if k.startswith("releases/v2026.11.22/lancedb/")]
    assert lance_keys
    # LanceDB data/ and _indices/ must be uploaded strictly BEFORE _versions/
    data_indices_pos = [
        i for i, k in enumerate(bucket_client.upload_order)
        if k.startswith("releases/v2026.11.22/lancedb/") and ("/data/" in k or "/_indices/" in k)
    ]
    versions_pos = [
        i for i, k in enumerate(bucket_client.upload_order)
        if k.startswith("releases/v2026.11.22/lancedb/") and "/_versions/" in k
    ]
    assert data_indices_pos and versions_pos
    assert max(data_indices_pos) < min(versions_pos)
    assert "releases/v2026.11.22/nyaya-core.sqlite.zst" in bucket_client.uploads
    assert "releases/v2026.11.22/nyaya-core.sqlite.zst.sha256" in bucket_client.uploads

    assert public_client.upload_order[-1] == "current/manifest.json"
    for key in public_client.upload_order[:-1]:
        assert key.startswith("releases/v2026.11.22/"), f"Unexpected public pre-swap key: {key}"

    # Verify manifest.json partitions point to releases/<tag>/... S3 keys, preserve NC metadata,
    # and populate release_tag, lancedb_prefix, lancedb_tables, core_sqlite, and GitHub public_url.
    swapped_manifest = json.loads(public_client.uploads["current/manifest.json"].decode("utf-8"))
    assert swapped_manifest["release_tag"] == "v2026.11.22"
    assert swapped_manifest["lancedb_prefix"] == "releases/v2026.11.22/lancedb"
    assert swapped_manifest["lancedb_tables"]["sc_chunks"] == "releases/v2026.11.22/lancedb"
    assert swapped_manifest["core_sqlite"]["s3_key"] == "releases/v2026.11.22/nyaya-core.sqlite.zst"
    assert "huggingface.co" not in str(swapped_manifest["core_sqlite"]["url"])
    ddl_meta = swapped_manifest["datasets"]["district_court"]
    assert ddl_meta["commercial_safe"] is False
    assert ddl_meta["license_spdx"] == "CC-BY-NC-SA-4.0"
    assert ddl_meta["terms_status"] == "non_commercial_only"
    assert ddl_meta["partitions"][0]["s3_key"].startswith("releases/v2026.11.22/parquet/")
    assert "huggingface.co" not in (ddl_meta["partitions"][0].get("public_url") or "")


def test_nyaya_ingest_cli_end_to_end_with_fixture(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    build_dir = tmp_path / "build"

    rc = ingest_cli_main(
        [
            "all",
            "--fixture",
            "--work-dir",
            str(work_dir),
            "--build-dir",
            str(build_dir),
            "--tag",
            "v2026.11.22",
            "--dry-run",
        ]
    )
    assert rc == 0
    assert (build_dir / "nyaya-core.sqlite").is_file()
    assert (build_dir / "manifest.json").is_file()
    assert (build_dir / "gate-pass.json").is_file()


def test_publish_rejects_removed_hf_dataset_target() -> None:
    with pytest.raises(SystemExit):
        ingest_cli_main(["publish", "--target", "hf-dataset"])


def test_publish_merge_baseline_approach_a_preserves_untouched_datasets_and_tables(
    tmp_path: Path,
) -> None:
    import lancedb

    from nyaya.ingest.publish import merge_release_manifest
    from nyaya.storage.manifest import (
        CorpusManifest,
        DatasetManifest,
        PartitionEntry,
        load_manifest,
    )

    # Build a delta dir with only sc_chunks + hc_hot_chunks and NO nyaya-core.sqlite
    bundle = create_mini_ingest_input()
    build_lance_fts_tables(tmp_path / "lancedb", input_data=bundle)
    # Remove non-delta tables so lancedb/ only contains sc_chunks + hc_hot_chunks
    db = lancedb.connect(str(tmp_path / "lancedb"))
    for t in ("state_acts_regulators", "core_provisions", "tribunal_chunks", "cad_debates"):
        db.drop_table(t)
    build_compacted_parquets(tmp_path, input_data=bundle)
    # Remove district_court from candidate manifest to simulate untouched DDL 81M in delta mode
    m_raw = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    m_raw["datasets"].pop("district_court", None)
    (tmp_path / "manifest.json").write_text(json.dumps(m_raw, indent=2), encoding="utf-8")

    cand_manifest = load_manifest(tmp_path / "manifest.json")
    hc_part = cand_manifest.datasets["high_court"].partitions[0].model_copy(deep=True)
    hc_pre2020 = PartitionEntry(
        court_code="7_26",
        year_min=2015,
        year_max=2019,
        rows=500_000,
        s3_key="releases/v2026.11.01/parquet/high_court/court=7_26/year=2018.parquet",
        sha256="b" * 64,
    )
    ddl_part = PartitionEntry(
        state_code="MH",
        year_min=2015,
        year_max=2015,
        rows=81_000_000,
        s3_key="releases/v2026.11.01/parquet/district_court/state=MH/year=2015.parquet",
        sha256="c" * 64,
    )
    baseline = CorpusManifest(
        release_tag="v2026.11.01",
        generated_at="2026-11-01T00:00:00Z",
        lancedb_prefix="releases/v2026.11.01/lancedb",
        lancedb_tables={
            "sc_chunks": "releases/v2026.11.01/lancedb",
            "hc_hot_chunks": "releases/v2026.11.01/lancedb",
            "state_acts_regulators": "releases/v2026.11.01/lancedb",
            "core_provisions": "releases/v2026.11.01/lancedb",
            "tribunal_chunks": "releases/v2026.11.01/lancedb",
            "cad_debates": "releases/v2026.11.01/lancedb",
        },
        core_sqlite={"s3_key": "releases/v2026.11.01/nyaya-core.sqlite.zst", "sha256": "d" * 64},
        datasets={
            "high_court": DatasetManifest(
                license_spdx="CC-BY-4.0",
                commercial_safe=True,
                row_count=500_000 + hc_part.rows,
                partitions=[hc_pre2020, hc_part],
            ),
            "district_court": DatasetManifest(
                license_spdx="CC-BY-NC-SA-4.0",
                commercial_safe=False,
                terms_status="non_commercial_only",
                row_count=81_000_000,
                partitions=[ddl_part],
            ),
        },
    )

    # Also test merge_release_manifest directly when migrating from legacy baseline (no lancedb_tables)
    legacy_base = baseline.model_copy(update={"lancedb_tables": {}, "lancedb_prefix": None})
    migrated = merge_release_manifest(
        cand_manifest,
        legacy_base,
        tag="v2026.12.07",
        uploaded_lance_tables=["sc_chunks", "hc_hot_chunks"],
        delta_mode=True,
    )
    assert migrated.lancedb_tables["cad_debates"] == "releases/v2026.11.01/lancedb"
    assert migrated.lancedb_tables["sc_chunks"] == "releases/v2026.12.07/lancedb"
    assert all(p.startswith("releases/") and p.endswith("/lancedb") for p in migrated.lancedb_tables.values())

    report = run_quality_gate(
        tmp_path,
        baseline_manifest=baseline,
        delta_mode=True,
        expected_lance_tables={"sc_chunks", "hc_hot_chunks"},
    )
    assert report.passed, f"Delta gate failed: {report.all_errors}"

    bucket_client = InMemoryUploadClient()
    publish_release(
        tmp_path,
        tag="v2026.12.07",
        target="railway-bucket",
        bucket_client=bucket_client,
        baseline_manifest=baseline,
        merge_baseline=True,
        delta_mode=True,
    )
    swapped = json.loads(bucket_client.uploads["current/manifest.json"].decode("utf-8"))
    assert swapped["release_tag"] == "v2026.12.07"
    assert swapped["lancedb_prefix"] == "releases/v2026.12.07/lancedb"
    assert swapped["lancedb_tables"]["sc_chunks"] == "releases/v2026.12.07/lancedb"
    assert swapped["lancedb_tables"]["cad_debates"] == "releases/v2026.11.01/lancedb"
    assert swapped["core_sqlite"]["s3_key"] == "releases/v2026.11.01/nyaya-core.sqlite.zst"
    hc_keys = [p["s3_key"] for p in swapped["datasets"]["high_court"]["partitions"]]
    assert "releases/v2026.11.01/parquet/high_court/court=7_26/year=2018.parquet" in hc_keys
    assert any(k.startswith("releases/v2026.12.07/parquet/high_court/") for k in hc_keys)
    assert swapped["datasets"]["district_court"]["row_count"] == 81_000_000


def test_publish_fails_loudly_on_zero_clients_or_missing_partition(tmp_path: Path) -> None:
    from nyaya.ingest.publish import generate_release_manifest

    build_dir = _build_gated_dir(tmp_path)
    with pytest.raises(RuntimeError, match="No upload clients"):
        publish_release(
            build_dir,
            tag="v2026.12.07",
            target="all",
            bucket_client=None,
            public_client=None,
            dry_run=False,
        )

    # Remove one partition file and ensure generate_release_manifest rejects missing file
    mdata = json.loads((build_dir / "manifest.json").read_text(encoding="utf-8"))
    first_rel = mdata["datasets"]["high_court"]["partitions"][0]["s3_key"]
    (build_dir / first_rel).unlink()
    with pytest.raises(FileNotFoundError):
        generate_release_manifest(build_dir, tag="v2026.12.07")


def test_publish_pre_swap_failure_rolls_back_uploaded_keys(tmp_path: Path) -> None:
    build_dir = _build_gated_dir(tmp_path)

    class _FailingMidUploadClient(InMemoryUploadClient):
        def upload_file(self, remote_key: str, file_path: Path, *, content_type: str = "application/octet-stream") -> None:
            if "/_versions/" in remote_key:
                raise RuntimeError("Simulated mid-upload S3 failure")
            super().upload_file(remote_key, file_path, content_type=content_type)

    bucket_client = _FailingMidUploadClient()
    with pytest.raises(RuntimeError, match="Simulated mid-upload S3 failure"):
        publish_release(
            build_dir,
            tag="v2026.12.07-fail",
            target="railway-bucket",
            bucket_client=bucket_client,
        )

    assert "current/manifest.json" not in bucket_client.uploads
    # Partial keys uploaded in this run must have been rolled back via delete_keys
    assert not any(k.startswith("releases/v2026.12.07-fail/") for k in bucket_client.uploads)


def test_publish_retention_gc_preserves_referenced_prefixes(tmp_path: Path) -> None:
    from nyaya.storage.manifest import CorpusManifest, DatasetManifest, PartitionEntry

    build_dir = _build_gated_dir(tmp_path)
    bucket_client = InMemoryUploadClient()
    # Seed old releases v1..v4
    for old_tag in ("v2026.11.01", "v2026.11.02", "v2026.11.03", "v2026.11.04"):
        bucket_client.upload_bytes(f"releases/{old_tag}/manifest.json", b"{}")
        bucket_client.upload_bytes(f"releases/{old_tag}/lancedb/cad_debates.lance/data/0.lance", b"x")
    bucket_client.upload_bytes(
        "releases/v2026.11.01/parquet/district_court/state=MH/year=2015.parquet", b"PAR1"
    )

    baseline = CorpusManifest(
        release_tag="v2026.11.04",
        lancedb_prefix="releases/v2026.11.04/lancedb",
        lancedb_tables={"cad_debates": "releases/v2026.11.01/lancedb"},
        datasets={
            "district_court": DatasetManifest(
                license_spdx="CC-BY-NC-SA-4.0",
                commercial_safe=False,
                terms_status="non_commercial_only",
                row_count=10,
                partitions=[
                    PartitionEntry(
                        state_code="MH",
                        year_min=2015,
                        year_max=2015,
                        rows=10,
                        s3_key="releases/v2026.11.01/parquet/district_court/state=MH/year=2015.parquet",
                        sha256="a" * 64,
                    )
                ],
            )
        },
    )

    publish_release(
        build_dir,
        tag="v2026.12.07",
        target="railway-bucket",
        bucket_client=bucket_client,
        baseline_manifest=baseline,
        merge_baseline=True,
        keep_releases=2,
    )

    remaining_keys = set(bucket_client.uploads.keys())
    # v2026.11.01 MUST be kept because current/manifest.json references its parquet + cad_debates!
    assert "releases/v2026.11.01/parquet/district_court/state=MH/year=2015.parquet" in remaining_keys
    assert "releases/v2026.11.01/lancedb/cad_debates.lance/data/0.lance" in remaining_keys
    # v2026.11.04 + v2026.12.07 kept (keep_releases=2)
    assert any(k.startswith("releases/v2026.11.04/") for k in remaining_keys)
    assert any(k.startswith("releases/v2026.12.07/") for k in remaining_keys)
    # Unreferenced v2026.11.02 and v2026.11.03 must be pruned
    assert not any(k.startswith("releases/v2026.11.02/") for k in remaining_keys)
    assert not any(k.startswith("releases/v2026.11.03/") for k in remaining_keys)


def test_github_release_upload_client_flattens_collisions_limits_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from nyaya.ingest.publish import GitHubReleaseUploadClient

    p1 = tmp_path / "p1" / "decade=2020s.parquet"
    p2 = tmp_path / "p2" / "decade=2020s.parquet"
    p1.parent.mkdir()
    p2.parent.mkdir()
    p1.write_bytes(b"dhc-2020s")
    p2.write_bytes(b"bhc-2020s")

    client = GitHubReleaseUploadClient(tag="v2026.12.07", repo="paragmraw/nyaya")
    client.upload_file("releases/v2026.12.07/parquet/high_court/court=7_26/decade=2020s.parquet", p1)
    client.upload_file("releases/v2026.12.07/parquet/high_court/court=27_1/decade=2020s.parquet", p2)
    client.upload_bytes("releases/v2026.12.07/manifest.json", b"{}")
    client.upload_bytes("current/manifest.json", b"{}")

    assert "parquet__high_court__court=7_26__decade=2020s.parquet" in client._assets
    assert "parquet__high_court__court=27_1__decade=2020s.parquet" in client._assets
    assert "manifest.json" in client._assets
    assert "current-manifest.json" in client._assets

    # Collision check
    with pytest.raises(ValueError, match="collision"):
        client.upload_file("releases/v2026.12.07/parquet/high_court/court=7_26/decade=2020s.parquet", p1)

    calls: list[list[str]] = []
    attempts = {"create": 0}

    def _fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(list(cmd))
        if cmd[:3] == ["gh", "release", "view"]:
            return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()
        if cmd[:3] == ["gh", "release", "create"]:
            attempts["create"] += 1
            if attempts["create"] == 1:
                raise subprocess.CalledProcessError(1, cmd, stderr="transient GitHub 502")
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr("nyaya.ingest.publish.time.sleep", lambda _s: None)
    stage_dir = client._stage_dir
    client.finalize()
    assert attempts["create"] == 2
    assert not stage_dir.exists()


def test_boto3_bucket_upload_client_config_and_helpers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from types import SimpleNamespace

    from nyaya.ingest.publish import Boto3BucketUploadClient

    captured: dict[str, Any] = {}

    class _FakeConfig:
        def __init__(self, **kwargs: Any) -> None:
            for k, v in kwargs.items():
                setattr(self, k, v)

    class _FakeTransferConfig:
        def __init__(self, **kwargs: Any) -> None:
            for k, v in kwargs.items():
                setattr(self, k, v)

    class _FakeBody:
        def __init__(self, data: bytes) -> None:
            self._data = data

        def read(self) -> bytes:
            return self._data

    class _FakeS3:
        def put_object(self, **kwargs: Any) -> None:
            captured["put"] = kwargs

        def upload_file(self, *args: Any, **kwargs: Any) -> None:
            captured["upload_file"] = (args, kwargs)

        def get_object(self, Key: str, **_kwargs: Any) -> dict[str, Any]:
            if Key == "missing":
                raise KeyError("NoSuchKey")
            return {"Body": _FakeBody(b"hello-s3")}

        def list_objects_v2(self, Prefix: str, **_kwargs: Any) -> dict[str, Any]:
            return {"Contents": [{"Key": f"{Prefix}a"}, {"Key": f"{Prefix}b"}], "IsTruncated": False}

        def delete_objects(self, Delete: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
            return {"Deleted": Delete["Objects"]}

    def _fake_boto_client(service: str, **kwargs: Any) -> _FakeS3:
        captured["service"] = service
        captured["client_kwargs"] = kwargs
        return _FakeS3()

    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=_fake_boto_client))
    monkeypatch.setitem(sys.modules, "botocore", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "botocore.config", SimpleNamespace(Config=_FakeConfig))
    monkeypatch.setitem(
        sys.modules, "boto3.s3", SimpleNamespace(transfer=SimpleNamespace(TransferConfig=_FakeTransferConfig))
    )
    monkeypatch.setitem(
        sys.modules, "boto3.s3.transfer", SimpleNamespace(TransferConfig=_FakeTransferConfig)
    )

    client = Boto3BucketUploadClient(
        endpoint_url="t3.storageapi.dev",
        bucket_name="nyaya-bucket",
        access_key_id="ak",
        secret_access_key="sk",
        url_style="vhost",
    )
    assert client.is_thread_safe is True
    assert captured["client_kwargs"]["endpoint_url"] == "https://t3.storageapi.dev"
    cfg = captured["client_kwargs"]["config"]
    assert cfg.s3["addressing_style"] == "virtual"
    assert cfg.retries["mode"] == "adaptive"
    assert cfg.connect_timeout == 15
    assert cfg.read_timeout == 120

    local_f = tmp_path / "f.bin"
    local_f.write_bytes(b"123")
    client.upload_file("k/f.bin", local_f)
    tcfg = captured["upload_file"][1]["Config"]
    assert tcfg.multipart_threshold == 32 * 1024 * 1024
    assert tcfg.multipart_chunksize == 16 * 1024 * 1024
    assert tcfg.max_concurrency == 4

    assert client.download_bytes("present") == b"hello-s3"
    assert client.list_keys("releases/v1/") == ["releases/v1/a", "releases/v1/b"]
    assert client.delete_keys(["releases/v1/a", "releases/v1/b"]) == 2


def test_merge_release_manifest_replaces_hc_decade_when_year_max_advances() -> None:
    from nyaya.ingest.publish import merge_release_manifest
    from nyaya.storage.manifest import CorpusManifest, DatasetManifest, PartitionEntry

    baseline = CorpusManifest(
        release_tag="corpus-v2026.12.01-1",
        lancedb_prefix="releases/corpus-v2026.12.01-1/lancedb",
        datasets={
            "high_court": DatasetManifest(
                license_spdx="CC-BY-4.0",
                row_count=100,
                partitions=[
                    PartitionEntry(
                        court_code="10_8",
                        year_min=2020,
                        year_max=2025,
                        rows=100,
                        s3_key="releases/corpus-v2026.12.01-1/parquet/high_court/court=10_8/decade=2020s.parquet",
                        bytes=1000,
                        sha256="a" * 64,
                    )
                ],
            ),
        },
    )
    candidate = CorpusManifest(
        datasets={
            "high_court": DatasetManifest(
                license_spdx="CC-BY-4.0",
                row_count=125,
                partitions=[
                    PartitionEntry(
                        court_code="10_8",
                        year_min=2020,
                        year_max=2026,
                        rows=125,
                        s3_key="releases/corpus-v2026.12.07-2/parquet/high_court/court=10_8/decade=2020s.parquet",
                        bytes=1250,
                        sha256="b" * 64,
                    )
                ],
            ),
        },
    )
    merged = merge_release_manifest(
        candidate,
        baseline,
        tag="corpus-v2026.12.07-2",
        uploaded_lance_tables=["sc_chunks", "hc_hot_chunks"],
        delta_mode=True,
    )
    hc_parts = merged.datasets["high_court"].partitions
    assert len(hc_parts) == 1
    assert hc_parts[0].year_max == 2026
    assert merged.datasets["high_court"].row_count == 125


def test_merge_release_manifest_carries_forward_core_sqlite_and_normalizes_mixed_lance_prefixes() -> None:
    from nyaya.ingest.publish import merge_release_manifest
    from nyaya.storage.manifest import CorpusManifest, DatasetManifest, PartitionEntry

    # Case 1: legacy v2.0 baseline (no release_tag, no lancedb_prefix, no lancedb_tables),
    # with partition s3_keys carrying releases/corpus-v2026.12.01-v22/...
    legacy_baseline = CorpusManifest(
        release_tag=None,
        lancedb_prefix=None,
        lancedb_tables={},
        core_sqlite={
            "s3_key": "releases/corpus-v2026.12.01-v22/nyaya-core.sqlite.zst",
            "url": "https://github.com/paragmraw/nyaya/releases/download/corpus-v2026.12.01-v22/nyaya-core.sqlite.zst",
            "public_url": "https://github.com/paragmraw/nyaya/releases/download/corpus-v2026.12.01-v22/nyaya-core.sqlite.zst",
            "sha256": "e" * 64,
            "bytes": 75_766_402,
        },
        datasets={
            "district_court": DatasetManifest(
                license_spdx="CC-BY-NC-SA-4.0",
                commercial_safe=False,
                terms_status="non_commercial_only",
                row_count=100,
                partitions=[
                    PartitionEntry(
                        state_code="MH",
                        year_min=2015,
                        year_max=2015,
                        rows=100,
                        s3_key="releases/corpus-v2026.12.01-v22/parquet/district_court/state=MH/year=2015.parquet",
                        public_url="https://github.com/paragmraw/nyaya/releases/download/corpus-v2026.12.01-v22/dc.parquet",
                        sha256="a" * 64,
                    )
                ],
            )
        },
    )
    cand = CorpusManifest(datasets={})
    merged = merge_release_manifest(
        cand,
        legacy_baseline,
        tag="corpus-v2026.12.20-34",
        uploaded_lance_tables=["sc_chunks", "hc_hot_chunks"],
        delta_mode=False,
    )
    assert merged.core_sqlite == legacy_baseline.core_sqlite
    assert merged.lancedb_tables["sc_chunks"] == "releases/corpus-v2026.12.20-34/lancedb"
    assert merged.lancedb_tables["hc_hot_chunks"] == "releases/corpus-v2026.12.20-34/lancedb"
    for untouched in ("state_acts_regulators", "core_provisions", "tribunal_chunks", "cad_debates"):
        assert merged.lancedb_tables[untouched] == "releases/corpus-v2026.12.01-v22/lancedb"
    assert all(p.startswith("releases/") and p.endswith("/lancedb") for p in merged.lancedb_tables.values())

    # Case 2: already-mixed baseline like corpus-v2026.12.20-33
    mixed_baseline = CorpusManifest(
        release_tag="corpus-v2026.12.20-33",
        lancedb_prefix="releases/corpus-v2026.12.20-33/lancedb",
        lancedb_tables={
            "sc_chunks": "releases/corpus-v2026.12.20-33/lancedb",
            "hc_hot_chunks": "releases/corpus-v2026.12.20-33/lancedb",
            "state_acts_regulators": "lancedb",
            "core_provisions": "lancedb",
            "tribunal_chunks": "lancedb",
            "cad_debates": "lancedb",
        },
        datasets={},
    )
    fixed = merge_release_manifest(
        cand,
        mixed_baseline,
        tag="corpus-v2026.12.21-35",
        uploaded_lance_tables=["sc_chunks", "hc_hot_chunks"],
        delta_mode=True,
    )
    assert fixed.lancedb_tables["sc_chunks"] == "releases/corpus-v2026.12.21-35/lancedb"
    for untouched in ("state_acts_regulators", "core_provisions", "tribunal_chunks", "cad_debates"):
        assert fixed.lancedb_tables[untouched] == "releases/corpus-v2026.12.20-33/lancedb"
    assert "lancedb" not in fixed.lancedb_tables.values()


def test_merge_release_manifest_strips_private_hf_urls_and_caches_probe() -> None:
    from nyaya.ingest.publish import merge_release_manifest
    from nyaya.storage.manifest import CorpusManifest, DatasetManifest, PartitionEntry

    hf_base = "https://huggingface.co/datasets/nyaya-mcp/corpus/resolve/main/releases/corpus-v2026.12.01-v22"
    gh_url = "https://github.com/paragmraw/nyaya/releases/download/corpus-v2026.12.01-v22/sc.parquet"
    baseline = CorpusManifest(
        release_tag="corpus-v2026.12.01-v22",
        core_sqlite={
            "s3_key": "releases/corpus-v2026.12.01-v22/nyaya-core.sqlite.zst",
            "url": f"{hf_base}/nyaya-core.sqlite.zst",
            "public_url": f"{hf_base}/nyaya-core.sqlite.zst",
            "sha256": "d" * 64,
        },
        datasets={
            "district_court": DatasetManifest(
                license_spdx="CC-BY-NC-SA-4.0",
                commercial_safe=False,
                terms_status="non_commercial_only",
                row_count=200,
                partitions=[
                    PartitionEntry(
                        state_code="MH",
                        year_min=2015,
                        year_max=2015,
                        rows=100,
                        s3_key="releases/corpus-v2026.12.01-v22/parquet/district_court/state=MH/year=2015.parquet",
                        public_url=f"{hf_base}/parquet/district_court/state=MH/year=2015.parquet",
                        sha256="a" * 64,
                    ),
                    PartitionEntry(
                        state_code="DL",
                        year_min=2015,
                        year_max=2015,
                        rows=100,
                        s3_key="releases/corpus-v2026.12.01-v22/parquet/district_court/state=DL/year=2015.parquet",
                        public_url=f"{hf_base}/parquet/district_court/state=DL/year=2015.parquet",
                        sha256="b" * 64,
                    ),
                ],
            ),
            "supreme_court": DatasetManifest(
                license_spdx="CC-BY-4.0",
                row_count=50,
                partitions=[
                    PartitionEntry(
                        court_code="SCI",
                        rows=50,
                        s3_key="releases/corpus-v2026.12.01-v22/parquet/supreme_court/sc_metadata.parquet",
                        public_url=gh_url,
                        sha256="c" * 64,
                    )
                ],
            ),
        },
    )

    # Without a probe, unverified HF URLs are stripped by default; non-HF URLs stay.
    stripped_default = merge_release_manifest(
        CorpusManifest(datasets={}),
        baseline,
        tag="corpus-v2026.12.21-35",
        delta_mode=True,
    )
    assert all(p.public_url is None for p in stripped_default.datasets["district_court"].partitions)
    assert stripped_default.datasets["supreme_court"].partitions[0].public_url == gh_url
    assert stripped_default.core_sqlite is not None
    assert stripped_default.core_sqlite["sha256"] == "d" * 64
    assert stripped_default.core_sqlite["url"] is None
    assert stripped_default.core_sqlite["public_url"] is None

    # Probe returning False (401) is memoized per HF dataset+ref prefix (1 call for 2 shards + core_sqlite).
    probed_urls: list[str] = []

    def _deny_probe(url: str) -> bool:
        probed_urls.append(url)
        return False

    stripped_probed = merge_release_manifest(
        CorpusManifest(datasets={}),
        baseline,
        tag="corpus-v2026.12.21-35",
        delta_mode=True,
        public_url_probe=_deny_probe,
    )
    assert len(probed_urls) == 1
    assert all(p.public_url is None for p in stripped_probed.datasets["district_court"].partitions)

    # Probe returning True keeps verified public HF URLs.
    kept_verified = merge_release_manifest(
        CorpusManifest(datasets={}),
        baseline,
        tag="corpus-v2026.12.21-35",
        delta_mode=True,
        public_url_probe=lambda _url: True,
    )
    assert all(
        (p.public_url or "").startswith("https://huggingface.co/")
        for p in kept_verified.datasets["district_court"].partitions
    )
    assert kept_verified.core_sqlite is not None
    assert (kept_verified.core_sqlite["public_url"] or "").startswith("https://huggingface.co/")


def test_publish_release_refuses_null_core_sqlite_in_delta_and_private_hf_base_url(
    tmp_path: Path,
) -> None:
    from nyaya.storage.manifest import CorpusManifest

    bundle = create_mini_ingest_input()
    build_lance_fts_tables(tmp_path / "lancedb", input_data=bundle)
    build_compacted_parquets(tmp_path, input_data=bundle)
    baseline_no_sqlite = CorpusManifest(
        release_tag="corpus-v2026.12.01-v22",
        core_sqlite=None,
        datasets={},
    )
    report = run_quality_gate(tmp_path, baseline_manifest=baseline_no_sqlite, delta_mode=True)
    assert report.passed

    bucket_client = InMemoryUploadClient()
    with pytest.raises(PublishGateError, match="core_sqlite=null"):
        publish_release(
            tmp_path,
            tag="corpus-v2026.12.21-35",
            target="railway-bucket",
            bucket_client=bucket_client,
            baseline_manifest=baseline_no_sqlite,
            merge_baseline=True,
            delta_mode=True,
        )
    assert bucket_client.uploads == {}

    with pytest.raises(PublishGateError, match="Hugging Face"):
        publish_release(
            tmp_path,
            tag="corpus-v2026.12.21-35",
            target="railway-bucket",
            bucket_client=bucket_client,
            public_base_url="https://huggingface.co/datasets/nyaya-mcp/corpus/resolve/main",
            public_url_probe=lambda _u: False,
        )
    assert bucket_client.uploads == {}


