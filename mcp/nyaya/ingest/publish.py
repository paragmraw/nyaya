"""Atomic blue/green publisher (`publish.py`) for Railway Storage Bucket (Tigris S3)
and public GitHub Releases mirrors.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx
import zstandard as zstd

from ..storage.manifest import CorpusManifest, PartitionEntry, load_manifest
from .gate import _partition_logical_key, collect_artifact_sha256s

PublishTarget = Literal["railway-bucket", "gh-release", "all"]

log = logging.getLogger("nyaya.ingest.publish")

_CANONICAL_LANCE_TABLES: tuple[str, ...] = (
    "sc_chunks",
    "hc_hot_chunks",
    "state_acts_regulators",
    "core_provisions",
    "tribunal_chunks",
    "cad_debates",
)
_GH_MAX_ASSET_BYTES = 2 * 1024 * 1024 * 1024
_GH_MAX_ASSETS = 1000
_RELEASE_PREFIX_RE = re.compile(r"^releases/([^/]+)/")
_HF_HOSTS: frozenset[str] = frozenset({"huggingface.co", "hf.co"})
_HF_REPO_BASE_RE = re.compile(
    r"^(https?://[^/]+/datasets/[^/]+/[^/]+/resolve/[^/]+)/",
    re.IGNORECASE,
)


class PublishGateError(RuntimeError):
    """Raised when `publish` is invoked without a valid, un-drifted `gate-pass.json`."""


class UploadClient(Protocol):
    """Protocol for injectable S3/Tigris or GitHub upload clients."""

    def upload_bytes(
        self,
        remote_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> None: ...


class InMemoryUploadClient:
    """Thread-safe in-memory upload recorder for hermetic unit tests."""

    is_thread_safe: bool = True

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.uploads: dict[str, bytes] = {}
        self.upload_order: list[str] = []

    def upload_bytes(
        self,
        remote_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        _ = content_type
        with self._lock:
            self.uploads[remote_key] = bytes(data)
            self.upload_order.append(remote_key)

    def upload_file(
        self,
        remote_key: str,
        file_path: Path,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        self.upload_bytes(remote_key, file_path.read_bytes(), content_type=content_type)

    def download_bytes(self, remote_key: str) -> bytes | None:
        with self._lock:
            return self.uploads.get(remote_key)

    def list_keys(self, prefix: str) -> list[str]:
        with self._lock:
            return sorted(k for k in self.uploads if k.startswith(prefix))

    def delete_keys(self, keys: Sequence[str]) -> int:
        deleted = 0
        with self._lock:
            for k in keys:
                if k in self.uploads:
                    del self.uploads[k]
                    deleted += 1
        return deleted


class Boto3BucketUploadClient:
    """SigV4 S3/Tigris upload client for Railway Storage Buckets with streaming multipart upload."""

    is_thread_safe: bool = True

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket_name: str,
        access_key_id: str,
        secret_access_key: str,
        region_name: str = "auto",
        url_style: str | None = None,
    ) -> None:
        import boto3  # type: ignore[import-untyped]
        from boto3.s3.transfer import TransferConfig  # type: ignore[import-untyped]
        from botocore.config import Config  # type: ignore[import-untyped]

        ep = endpoint_url.strip()
        if ep and "://" not in ep:
            ep = f"https://{ep}"

        eff_style = (url_style or os.environ.get("NYAYA_BUCKET_URL_STYLE") or "vhost").strip().lower()
        addressing_style = "virtual" if eff_style == "vhost" else "path"

        boto_cfg = Config(
            connect_timeout=15,
            read_timeout=120,
            retries={"max_attempts": 5, "mode": "adaptive"},
            max_pool_connections=16,
            s3={"addressing_style": addressing_style},
        )

        self.bucket_name = bucket_name
        self._transfer_config = TransferConfig(
            multipart_threshold=32 * 1024 * 1024,
            multipart_chunksize=16 * 1024 * 1024,
            max_concurrency=4,
        )
        self._s3 = boto3.client(
            "s3",
            endpoint_url=ep,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region_name or "auto",
            config=boto_cfg,
        )

    def upload_bytes(
        self,
        remote_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        self._s3.put_object(
            Bucket=self.bucket_name,
            Key=remote_key,
            Body=data,
            ContentType=content_type,
        )

    def upload_file(
        self,
        remote_key: str,
        file_path: Path,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        self._s3.upload_file(
            str(file_path),
            self.bucket_name,
            remote_key,
            ExtraArgs={"ContentType": content_type},
            Config=self._transfer_config,
        )

    def download_bytes(self, remote_key: str) -> bytes | None:
        try:
            obj = self._s3.get_object(Bucket=self.bucket_name, Key=remote_key)
        except Exception as exc:
            code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
            if code in ("NoSuchKey", "404", "NotFound") or isinstance(exc, KeyError):
                return None
            raise
        body = obj["Body"].read()
        return bytes(body) if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8")

    def list_keys(self, prefix: str) -> list[str]:
        keys: list[str] = []
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket_name, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            resp = self._s3.list_objects_v2(**kwargs)
            for item in resp.get("Contents") or []:
                k = item.get("Key")
                if k:
                    keys.append(str(k))
            if not resp.get("IsTruncated"):
                break
            token = resp.get("NextContinuationToken")
            if not token:
                break
        return keys

    def delete_keys(self, keys: Sequence[str]) -> int:
        deleted = 0
        key_list = [str(k) for k in keys if str(k)]
        for idx in range(0, len(key_list), 1000):
            batch = key_list[idx : idx + 1000]
            resp = self._s3.delete_objects(
                Bucket=self.bucket_name,
                Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
            )
            deleted += len(resp.get("Deleted") or batch)
        return deleted


def _gh_asset_name_for_key(remote_key: str, tag: str) -> str | None:
    if remote_key == "current/manifest.json":
        return "current-manifest.json"
    prefix = f"releases/{tag}/"
    if not remote_key.startswith(prefix):
        return None
    rel_after_tag = remote_key[len(prefix) :].lstrip("/")
    if not rel_after_tag:
        return None
    return rel_after_tag.replace("/", "__")


class GitHubReleaseUploadClient:
    """Uploads release assets to a GitHub Release tag via the ``gh`` CLI."""

    def __init__(
        self,
        *,
        tag: str,
        repo: str | None = None,
        title: str | None = None,
        notes: str | None = None,
        gh_bin: str = "gh",
        batch_size: int = 20,
    ) -> None:
        self.tag = tag
        self.repo = repo or os.environ.get("GITHUB_REPOSITORY") or None
        self.title = title or f"Nyaya Corpus {tag}"
        self.notes = notes or f"Automated gated corpus release {tag}"
        self.gh_bin = gh_bin
        self.batch_size = max(1, int(batch_size))
        self._stage_dir = Path(tempfile.mkdtemp(prefix="nyaya-gh-release-"))
        self._assets: dict[str, Path] = {}

    def _register_asset(self, asset_name: str, path: Path) -> None:
        if asset_name in self._assets:
            raise ValueError(f"Duplicate GitHub Release asset name collision: {asset_name!r}")
        self._assets[asset_name] = path

    def upload_bytes(
        self,
        remote_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        _ = content_type
        asset_name = _gh_asset_name_for_key(remote_key, self.tag)
        if asset_name is None:
            return
        if asset_name in self._assets:
            raise ValueError(f"Duplicate GitHub Release asset name collision: {asset_name!r}")
        try:
            self._stage_dir.mkdir(parents=True, exist_ok=True)
            dest = self._stage_dir / asset_name
            dest.write_bytes(data)
            self._register_asset(asset_name, dest)
        except Exception:
            self.cleanup()
            raise

    def upload_file(
        self,
        remote_key: str,
        file_path: Path,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        _ = content_type
        asset_name = _gh_asset_name_for_key(remote_key, self.tag)
        if asset_name is None:
            return
        if asset_name in self._assets:
            raise ValueError(f"Duplicate GitHub Release asset name collision: {asset_name!r}")
        try:
            if file_path.name == asset_name:
                self._register_asset(asset_name, file_path)
                return
            self._stage_dir.mkdir(parents=True, exist_ok=True)
            dest = self._stage_dir / asset_name
            try:
                dest.symlink_to(file_path.resolve())
            except OSError:
                try:
                    os.link(file_path, dest)
                except OSError:
                    shutil.copy2(file_path, dest)
            self._register_asset(asset_name, dest)
        except Exception:
            self.cleanup()
            raise

    def cleanup(self) -> None:
        shutil.rmtree(self._stage_dir, ignore_errors=True)

    def _run_gh_with_retries(self, cmd: list[str], *, attempts: int = 3) -> None:
        last_exc: subprocess.CalledProcessError | None = None
        for attempt in range(attempts):
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True)
                return
            except subprocess.CalledProcessError as exc:
                last_exc = exc
                log.warning(
                    "gh command failed (attempt %d/%d, exit=%s): %s",
                    attempt + 1,
                    attempts,
                    exc.returncode,
                    (exc.stderr or exc.stdout or "").strip(),
                )
                if attempt + 1 < attempts:
                    time.sleep(1.0 * (2**attempt))
        assert last_exc is not None
        detail = (last_exc.stderr or last_exc.stdout or str(last_exc)).strip()
        raise RuntimeError(
            f"GitHub Release command failed (exit {last_exc.returncode}): {detail}"
        ) from last_exc

    def finalize(self) -> None:
        try:
            if not self._assets:
                return
            if len(self._assets) > _GH_MAX_ASSETS:
                raise ValueError(
                    f"GitHub Release asset count {len(self._assets)} exceeds {_GH_MAX_ASSETS} limit."
                )
            for asset_name, p in self._assets.items():
                if not p.is_file():
                    raise FileNotFoundError(f"Missing GitHub Release asset {asset_name!r}: {p}")
                sz = p.stat().st_size
                if sz > _GH_MAX_ASSET_BYTES:
                    raise ValueError(
                        f"GitHub Release asset {asset_name!r} ({sz} bytes) exceeds 2 GiB limit."
                    )

            repo_args = ["--repo", self.repo] if self.repo else []
            asset_paths = [str(p) for p in self._assets.values()]
            view_cmd = [self.gh_bin, "release", "view", self.tag, *repo_args]
            exists = (
                subprocess.run(view_cmd, check=False, capture_output=True, text=True).returncode
                == 0
            )

            batches = [
                asset_paths[i : i + self.batch_size]
                for i in range(0, len(asset_paths), self.batch_size)
            ]
            for idx, batch in enumerate(batches):
                if idx == 0 and not exists:
                    cmd = [
                        self.gh_bin,
                        "release",
                        "create",
                        self.tag,
                        *batch,
                        "--title",
                        self.title,
                        "--notes",
                        self.notes,
                        *repo_args,
                    ]
                else:
                    cmd = [
                        self.gh_bin,
                        "release",
                        "upload",
                        self.tag,
                        *batch,
                        "--clobber",
                        *repo_args,
                    ]
                self._run_gh_with_retries(cmd)
        finally:
            self.cleanup()


@dataclass
class PublishResult:
    """Summary of a completed blue/green corpus release publish."""

    tag: str
    target: PublishTarget
    uploaded_keys: list[str] = field(default_factory=list)
    swapped_manifest_key: str = "current/manifest.json"
    dry_run: bool = False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def compress_sqlite_zst(sqlite_path: Path, *, level: int = 6) -> tuple[Path, Path]:
    """Stream-compress `nyaya-core.sqlite` -> `nyaya-core.sqlite.zst` and emit `.zst.sha256`."""
    zst_path = sqlite_path.with_name(f"{sqlite_path.name}.zst")
    cctx = zstd.ZstdCompressor(level=level)
    with sqlite_path.open("rb") as src, zst_path.open("wb") as dst:
        cctx.copy_stream(src, dst)
    zst_sha = _sha256_file(zst_path)
    zst_sha_path = zst_path.with_name(f"{zst_path.name}.sha256")
    zst_sha_path.write_text(f"{zst_sha}  {zst_path.name}\n", encoding="utf-8")
    return zst_path, zst_sha_path


def verify_gate_pass_for_publish(
    build_dir: Path,
    *,
    require_strict: bool = False,
) -> dict[str, Any]:
    """Verify `gate-pass.json` exists, passed=True, and no artifact SHA-256 has drifted."""
    gate_pass_path = build_dir / "gate-pass.json"
    if not gate_pass_path.is_file():
        raise PublishGateError(
            f"Refusing to publish: missing {gate_pass_path}. Run `nyaya-ingest verify-gate` first."
        )

    try:
        gate_data: Any = json.loads(gate_pass_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise PublishGateError(f"Failed to parse {gate_pass_path}: {exc}") from exc

    if not isinstance(gate_data, dict) or gate_data.get("passed") is not True:
        raise PublishGateError(f"Refusing to publish: {gate_pass_path} does not record passed=True.")

    if require_strict and gate_data.get("strict_landmarks") is not True:
        raise PublishGateError(
            f"Refusing to publish: {gate_pass_path} does not record strict_landmarks=True."
        )

    expected_shas = gate_data.get("artifact_sha256s")
    if not isinstance(expected_shas, dict) or not expected_shas:
        raise PublishGateError(
            f"Refusing to publish: {gate_pass_path} contains no bound artifact_sha256s."
        )

    current_shas = collect_artifact_sha256s(build_dir)
    for rel_key, expected_sha in expected_shas.items():
        actual_sha = current_shas.get(str(rel_key))
        if actual_sha is None:
            raise PublishGateError(
                f"Refusing to publish: gated artifact {rel_key!r} is missing from {build_dir}."
            )
        if actual_sha.lower() != str(expected_sha).strip().lower():
            raise PublishGateError(
                f"Refusing to publish: artifact {rel_key!r} SHA-256 drifted after gate "
                f"(expected {expected_sha}, got {actual_sha})."
            )

    return gate_data


def _local_rel_from_s3_key(s3_key: str, tag: str) -> str:
    cleaned = s3_key.lstrip("/")
    prefix = f"releases/{tag}/"
    if cleaned.startswith(prefix):
        return cleaned[len(prefix) :]
    m = _RELEASE_PREFIX_RE.match(cleaned)
    if m:
        return cleaned[m.end() :]
    return cleaned


def _default_public_base_url(tag: str, repo: str | None = None) -> str:
    env_base = os.environ.get("NYAYA_PUBLIC_BASE_URL", "").strip()
    if env_base:
        return env_base.rstrip("/")
    eff_repo = (repo or os.environ.get("GITHUB_REPOSITORY") or "paragmraw/nyaya").strip()
    return f"https://github.com/{eff_repo}/releases/download/{tag}"


def _format_public_url(base_url: str, s3_key: str, tag: str) -> str:
    base = base_url.rstrip("/")
    clean_s3 = s3_key.lstrip("/")
    if "/releases/download/" in base:
        asset_name = _gh_asset_name_for_key(clean_s3, tag) or clean_s3.replace("/", "__")
        return f"{base}/{asset_name}"
    return f"{base}/{clean_s3}"


def generate_release_manifest(
    build_dir: Path,
    *,
    tag: str,
    public_base_url: str | None = None,
) -> CorpusManifest:
    """Load and validate `manifest.json` in `build_dir` and bind release-tagged S3 & public keys."""
    manifest_path = build_dir / "manifest.json"
    manifest = load_manifest(manifest_path)
    eff_base_url = (
        public_base_url.rstrip("/")
        if public_base_url is not None
        else _default_public_base_url(tag)
    )

    for ds in manifest.datasets.values():
        for part in ds.partitions:
            local_rel = _local_rel_from_s3_key(part.s3_key, tag)
            pfile = build_dir / local_rel
            if not pfile.is_file():
                raise FileNotFoundError(
                    f"Missing local partition file for manifest entry {part.s3_key!r}: {pfile}"
                )
            part.bytes = pfile.stat().st_size
            part.sha256 = _sha256_file(pfile)
            rel_clean = local_rel.lstrip("/")
            if not part.s3_key.lstrip("/").startswith("releases/"):
                part.s3_key = f"releases/{tag}/{rel_clean}"
            part.public_url = _format_public_url(eff_base_url, part.s3_key, tag)

    manifest.release_tag = tag
    manifest.lancedb_prefix = f"releases/{tag}/lancedb"

    zst_path = build_dir / "nyaya-core.sqlite.zst"
    sqlite_path = build_dir / "nyaya-core.sqlite"
    if zst_path.is_file():
        zst_key = f"releases/{tag}/nyaya-core.sqlite.zst"
        zst_url = _format_public_url(eff_base_url, zst_key, tag)
        manifest.core_sqlite = {
            "s3_key": zst_key,
            "url": zst_url,
            "public_url": zst_url,
            "sha256": _sha256_file(zst_path),
            "bytes": zst_path.stat().st_size,
        }
    elif sqlite_path.is_file():
        sq_key = f"releases/{tag}/nyaya-core.sqlite"
        sq_url = _format_public_url(eff_base_url, sq_key, tag)
        manifest.core_sqlite = {
            "s3_key": sq_key,
            "url": sq_url,
            "public_url": sq_url,
            "sha256": _sha256_file(sqlite_path),
            "bytes": sqlite_path.stat().st_size,
        }

    return CorpusManifest.model_validate(manifest.model_dump())


# Shared `_partition_logical_key` imported from `.gate` so gate & publish match identically.


def _is_hf_url(url: str | None) -> bool:
    """Return True if ``url`` points to a Hugging Face host."""
    if not url:
        return False
    try:
        host = (urlsplit(url.strip()).hostname or "").lower()
    except ValueError:
        return False
    return host in _HF_HOSTS or host.endswith(".huggingface.co") or host.endswith(".hf.co")


def _hf_probe_cache_key(url: str) -> str:
    """Collapse per-shard HF URLs to their dataset+ref prefix so we probe once per repo."""
    cleaned = url.strip()
    m = _HF_REPO_BASE_RE.match(cleaned)
    return m.group(1).lower() if m else cleaned


def _is_public_url_accessible(url: str, *, timeout_s: float = 5.0) -> bool:
    """Anonymous HEAD probe (no Authorization / HF_TOKEN / netrc) for public mirror accessibility."""
    try:
        with httpx.Client(
            follow_redirects=False,
            trust_env=False,
            timeout=timeout_s,
        ) as client:
            resp = client.head(url, headers={})
        if 200 <= resp.status_code < 400:
            return True
        log.warning(
            "Anonymous HEAD probe rejected public URL %s (HTTP %d); treating as private/unavailable.",
            url,
            resp.status_code,
        )
        return False
    except (httpx.HTTPError, ValueError, OSError) as exc:
        log.warning(
            "Anonymous HEAD probe failed for public URL %s (%s); treating as unverified.",
            url,
            exc,
        )
        return False


def _normalize_lance_prefix(raw: str) -> str:
    return raw.strip().strip("/")


def _infer_baseline_release_tag(baseline: CorpusManifest) -> str | None:
    """Infer the release tag for a baseline manifest (including legacy v2.0 manifests)."""
    if baseline.release_tag and baseline.release_tag.strip():
        return baseline.release_tag.strip()
    if baseline.lancedb_prefix:
        t = _extract_release_tag_from_key(baseline.lancedb_prefix)
        if t:
            return t
    for tbl_prefix in baseline.lancedb_tables.values():
        t = _extract_release_tag_from_key(tbl_prefix)
        if t:
            return t
    if baseline.core_sqlite and isinstance(baseline.core_sqlite, dict):
        sq_key = str(baseline.core_sqlite.get("s3_key") or "")
        t = _extract_release_tag_from_key(sq_key)
        if t:
            return t
    tag_counts: dict[str, int] = {}
    for ds in baseline.datasets.values():
        for part in ds.partitions:
            t = _extract_release_tag_from_key(part.s3_key)
            if t:
                tag_counts[t] = tag_counts.get(t, 0) + 1
    if tag_counts:
        # Highest count wins; tie-break deterministically by tag descending.
        return max(tag_counts.items(), key=lambda item: (item[1], item[0]))[0]
    return None


def merge_release_manifest(
    candidate: CorpusManifest,
    baseline: CorpusManifest | None,
    *,
    tag: str,
    uploaded_lance_tables: Sequence[str] | set[str] | None = None,
    delta_mode: bool = False,
    public_url_probe: Callable[[str], bool] | None = None,
    strip_unverified_hf_urls: bool = True,
) -> CorpusManifest:
    """Merge a candidate (possibly delta) manifest onto a baseline manifest (Approach A)."""
    _ = delta_mode
    merged_datasets = (
        {k: v.model_copy(deep=True) for k, v in baseline.datasets.items()}
        if baseline is not None
        else {}
    )

    for ds_name, cand_ds in candidate.datasets.items():
        if ds_name not in merged_datasets:
            merged_datasets[ds_name] = cand_ds.model_copy(deep=True)
            continue

        base_ds = merged_datasets[ds_name]
        by_key: dict[tuple[Any, ...], PartitionEntry] = {
            _partition_logical_key(p): p.model_copy(deep=True)
            for p in base_ds.partitions
        }
        for cpart in cand_ds.partitions:
            by_key[_partition_logical_key(cpart)] = cpart.model_copy(deep=True)

        merged_parts = list(by_key.values())
        merged_rows = (
            sum(int(p.rows or 0) for p in merged_parts)
            if merged_parts
            else int(cand_ds.row_count or base_ds.row_count or 0)
        )
        base_ds.partitions = merged_parts
        base_ds.row_count = merged_rows
        if cand_ds.license_spdx:
            base_ds.license_spdx = cand_ds.license_spdx
        base_ds.commercial_safe = cand_ds.commercial_safe
        base_ds.terms_status = cand_ds.terms_status

    hf_probe_cache: dict[str, bool] = {}

    def _is_hf_url_allowed(url: str) -> bool:
        if public_url_probe is not None:
            ckey = _hf_probe_cache_key(url)
            if ckey not in hf_probe_cache:
                hf_probe_cache[ckey] = bool(public_url_probe(url))
            return hf_probe_cache[ckey]
        return not strip_unverified_hf_urls

    stripped_hf_urls = 0
    for ds in merged_datasets.values():
        for part in ds.partitions:
            if part.public_url and _is_hf_url(part.public_url) and not _is_hf_url_allowed(part.public_url):
                part.public_url = None
                stripped_hf_urls += 1
    if stripped_hf_urls:
        log.warning(
            "Stripped %d private/unverified Hugging Face public_url(s) when building manifest for %s.",
            stripped_hf_urls,
            tag,
        )

    release_lance_prefix = f"releases/{tag}/lancedb"
    versioned_baseline_prefix: str | None = None
    if baseline is not None:
        raw_bp = _normalize_lance_prefix(baseline.lancedb_prefix or "")
        if raw_bp.startswith("releases/"):
            versioned_baseline_prefix = raw_bp
        else:
            inferred_tag = _infer_baseline_release_tag(baseline)
            if inferred_tag:
                versioned_baseline_prefix = f"releases/{inferred_tag}/lancedb"

    if baseline is not None:
        if baseline.lancedb_tables:
            merged_lance_tables: dict[str, str] = {}
            normalized_count = 0
            for tbl, raw_pref in baseline.lancedb_tables.items():
                cleaned = _normalize_lance_prefix(str(raw_pref))
                if cleaned.startswith("releases/"):
                    merged_lance_tables[str(tbl)] = cleaned
                elif versioned_baseline_prefix is not None:
                    merged_lance_tables[str(tbl)] = versioned_baseline_prefix
                    normalized_count += 1
                else:
                    merged_lance_tables[str(tbl)] = cleaned or "lancedb"
            if normalized_count:
                log.warning(
                    "Normalized %d legacy unversioned lancedb_tables entry/entries to %s.",
                    normalized_count,
                    versioned_baseline_prefix,
                )
        else:
            seed_prefix = versioned_baseline_prefix or "lancedb"
            merged_lance_tables = {t: seed_prefix for t in _CANONICAL_LANCE_TABLES}
    else:
        merged_lance_tables = {}

    for tbl in uploaded_lance_tables or ():
        merged_lance_tables[str(tbl)] = release_lance_prefix

    # Never emit mixed versioned ("releases/<tag>/lancedb") and bare ("lancedb") prefixes.
    if merged_lance_tables:
        has_versioned = any(p.startswith("releases/") for p in merged_lance_tables.values())
        has_unversioned = any(not p.startswith("releases/") for p in merged_lance_tables.values())
        if has_versioned and has_unversioned:
            uniform_fallback = versioned_baseline_prefix or release_lance_prefix
            for tbl, pref in list(merged_lance_tables.items()):
                if not pref.startswith("releases/"):
                    merged_lance_tables[tbl] = uniform_fallback
            log.warning(
                "Enforced uniform versioned lancedb_tables prefixes using %s (avoided mixing bare 'lancedb').",
                uniform_fallback,
            )

    eff_core_sqlite = (
        dict(candidate.core_sqlite) if candidate.core_sqlite is not None else None
    )
    if eff_core_sqlite is None and baseline is not None and baseline.core_sqlite is not None:
        eff_core_sqlite = dict(baseline.core_sqlite)
    if eff_core_sqlite is not None:
        for url_key in ("url", "public_url"):
            val = eff_core_sqlite.get(url_key)
            if isinstance(val, str) and _is_hf_url(val) and not _is_hf_url_allowed(val):
                eff_core_sqlite[url_key] = None

    generated_at = candidate.generated_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    return CorpusManifest(
        schema_version=candidate.schema_version or "2.0",
        generated_at=generated_at,
        release_tag=tag,
        lancedb_prefix=release_lance_prefix,
        lancedb_tables=merged_lance_tables,
        core_sqlite=eff_core_sqlite,
        datasets=merged_datasets,
    )


def _upload_payload(
    client: UploadClient,
    remote_key: str,
    payload: Path | bytes,
    content_type: str,
) -> None:
    if isinstance(payload, Path):
        upload_file_fn = getattr(client, "upload_file", None)
        if callable(upload_file_fn):
            upload_file_fn(remote_key, payload, content_type=content_type)
        else:
            client.upload_bytes(remote_key, payload.read_bytes(), content_type=content_type)
    else:
        client.upload_bytes(remote_key, payload, content_type=content_type)


def _upload_payload_with_retry(
    client: UploadClient,
    remote_key: str,
    payload: Path | bytes,
    content_type: str,
    *,
    attempts: int = 3,
) -> None:
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            _upload_payload(client, remote_key, payload, content_type)
            return
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < attempts:
                time.sleep(0.5 * (2**attempt))
    assert last_exc is not None
    raise last_exc


def _upload_batch(
    client: UploadClient,
    items: Sequence[tuple[str, Path | bytes, str]],
    *,
    uploaded_tracker: list[str],
    result_keys: list[str],
    tracker_lock: threading.Lock,
) -> None:
    if not items:
        return

    def _one(item: tuple[str, Path | bytes, str]) -> None:
        rkey, payload, ctype = item
        _upload_payload_with_retry(client, rkey, payload, ctype)
        with tracker_lock:
            uploaded_tracker.append(rkey)
            result_keys.append(rkey)

    if getattr(client, "is_thread_safe", False) and len(items) > 1:
        with ThreadPoolExecutor(max_workers=8, thread_name_prefix="nyaya-pub") as pool:
            futures = [pool.submit(_one, item) for item in items]
            for fut in futures:
                fut.result()
    else:
        for item in items:
            _one(item)


def _lance_upload_phase(rel_posix: str) -> tuple[int, str]:
    wrapped = f"/{rel_posix}"
    if "/_versions/" in wrapped:
        return (4, rel_posix)
    if "/_transactions/" in wrapped:
        return (3, rel_posix)
    if "/data/" in wrapped:
        return (0, rel_posix)
    if "/_indices/" in wrapped:
        return (1, rel_posix)
    return (2, rel_posix)


def _extract_release_tag_from_key(key: str) -> str | None:
    m = _RELEASE_PREFIX_RE.match(key.lstrip("/"))
    return m.group(1) if m else None


def _collect_protected_prefixes(manifest: CorpusManifest, current_tag: str) -> tuple[set[str], set[str]]:
    protected_tags: set[str] = {current_tag}
    protected_keys: set[str] = set()
    if manifest.release_tag:
        protected_tags.add(manifest.release_tag)
    if manifest.lancedb_prefix:
        protected_keys.add(manifest.lancedb_prefix.lstrip("/"))
        t = _extract_release_tag_from_key(manifest.lancedb_prefix)
        if t:
            protected_tags.add(t)
    for tbl_prefix in manifest.lancedb_tables.values():
        cleaned = tbl_prefix.lstrip("/")
        protected_keys.add(cleaned)
        t = _extract_release_tag_from_key(cleaned)
        if t:
            protected_tags.add(t)
    for ds in manifest.datasets.values():
        for part in ds.partitions:
            cleaned = part.s3_key.lstrip("/")
            protected_keys.add(cleaned)
            t = _extract_release_tag_from_key(cleaned)
            if t:
                protected_tags.add(t)
    if manifest.core_sqlite and isinstance(manifest.core_sqlite, dict):
        sq_key = str(manifest.core_sqlite.get("s3_key") or "").lstrip("/")
        if sq_key:
            protected_keys.add(sq_key)
            t = _extract_release_tag_from_key(sq_key)
            if t:
                protected_tags.add(t)
    return protected_tags, protected_keys


def _prune_old_releases(
    bucket_client: UploadClient,
    active_manifest: CorpusManifest,
    *,
    current_tag: str,
    keep_releases: int,
) -> list[str]:
    list_fn = getattr(bucket_client, "list_keys", None)
    del_fn = getattr(bucket_client, "delete_keys", None)
    if not callable(list_fn) or not callable(del_fn) or keep_releases <= 0:
        return []

    all_release_keys: list[str] = list_fn("releases/")
    by_tag: dict[str, list[str]] = {}
    for k in all_release_keys:
        t = _extract_release_tag_from_key(k)
        if t:
            by_tag.setdefault(t, []).append(k)

    sorted_tags = sorted(by_tag.keys())
    keep_recent = set(sorted_tags[-keep_releases:])
    protected_tags, protected_keys = _collect_protected_prefixes(active_manifest, current_tag)
    safe_tags = keep_recent | protected_tags

    to_delete: list[str] = []
    for t, keys in by_tag.items():
        if t in safe_tags:
            continue
        for k in keys:
            k_clean = k.lstrip("/")
            if any(
                k_clean == pk or k_clean.startswith(f"{pk.rstrip('/')}/")
                for pk in protected_keys
            ):
                continue
            to_delete.append(k)

    if to_delete:
        del_fn(to_delete)
    return to_delete


def publish_release(
    build_dir: Path | str,
    *,
    tag: str,
    target: PublishTarget = "all",
    bucket_client: UploadClient | None = None,
    public_client: UploadClient | None = None,
    dry_run: bool = False,
    baseline_manifest: CorpusManifest | Path | None = None,
    merge_baseline: bool = False,
    delta_mode: bool = False,
    keep_releases: int = 3,
    public_base_url: str | None = None,
    require_strict_gate: bool = False,
    public_url_probe: Callable[[str], bool] | None = None,
) -> PublishResult:
    """Upload immutable `releases/<tag>/...` artifacts (including versioned LanceDB)
    BEFORE atomically swapping `current/manifest.json`.
    """
    bdir = Path(build_dir)
    verify_gate_pass_for_publish(bdir, require_strict=require_strict_gate)

    use_bucket = target in ("railway-bucket", "all") and bucket_client is not None
    use_public = target in ("gh-release", "all") and public_client is not None
    if not dry_run and not use_bucket and not use_public:
        raise RuntimeError(f"No upload clients configured for publish target={target!r}.")

    repo = getattr(public_client, "repo", None) if public_client is not None else None
    eff_public_base = (
        public_base_url
        if public_base_url is not None
        else _default_public_base_url(tag, repo=repo)
    )
    if not dry_run and _is_hf_url(eff_public_base):
        base_probe = public_url_probe or _is_public_url_accessible
        if not base_probe(eff_public_base):
            raise PublishGateError(
                f"Refusing to emit private/unaccessible Hugging Face public_base_url: {eff_public_base!r}. "
                "Use GitHub Releases or a verified anonymously accessible public mirror URL."
            )

    sqlite_path = bdir / "nyaya-core.sqlite"
    zst_path: Path | None = None
    zst_sha_path: Path | None = None
    if sqlite_path.is_file():
        sha_path = bdir / "nyaya-core.sqlite.sha256"
        if not sha_path.is_file():
            sha_path.write_text(
                f"{_sha256_file(sqlite_path)}  {sqlite_path.name}\n",
                encoding="utf-8",
            )
        zst_path, zst_sha_path = compress_sqlite_zst(sqlite_path)

    candidate_manifest = generate_release_manifest(
        bdir,
        tag=tag,
        public_base_url=eff_public_base,
    )

    lancedb_dir = bdir / "lancedb"
    uploaded_lance_tables: list[str] = []
    lance_pre_version_items: list[tuple[str, Path | bytes, str]] = []
    lance_version_items: list[tuple[str, Path | bytes, str]] = []
    if lancedb_dir.is_dir():
        uploaded_lance_tables = sorted(
            d.name[:-6]
            for d in lancedb_dir.iterdir()
            if d.is_dir() and d.name.endswith(".lance")
        )
        lance_files = sorted(
            (p for p in lancedb_dir.rglob("*") if p.is_file()),
            key=lambda p: _lance_upload_phase(p.relative_to(lancedb_dir).as_posix()),
        )
        for fpath in lance_files:
            rel_posix = fpath.relative_to(lancedb_dir).as_posix()
            remote_key = f"releases/{tag}/lancedb/{rel_posix}"
            phase, _ = _lance_upload_phase(rel_posix)
            item: tuple[str, Path | bytes, str] = (remote_key, fpath, "application/octet-stream")
            if phase >= 3:
                lance_version_items.append(item)
            else:
                lance_pre_version_items.append(item)

    eff_baseline: CorpusManifest | None = None
    if baseline_manifest is not None:
        eff_baseline = (
            baseline_manifest
            if isinstance(baseline_manifest, CorpusManifest)
            else load_manifest(Path(baseline_manifest))
        )
    elif merge_baseline and bucket_client is not None:
        dl_fn = getattr(bucket_client, "download_bytes", None)
        if callable(dl_fn):
            try:
                raw_cur = dl_fn("current/manifest.json")
                if raw_cur:
                    eff_baseline = CorpusManifest.model_validate_json(raw_cur.decode("utf-8"))
            except Exception:
                log.warning("Could not fetch baseline current/manifest.json from bucket", exc_info=True)

    if merge_baseline and eff_baseline is not None:
        eff_probe = (
            public_url_probe
            if public_url_probe is not None
            else (_is_public_url_accessible if not dry_run else None)
        )
        final_manifest = merge_release_manifest(
            candidate_manifest,
            eff_baseline,
            tag=tag,
            uploaded_lance_tables=uploaded_lance_tables,
            delta_mode=delta_mode,
            public_url_probe=eff_probe,
        )
        if delta_mode and final_manifest.core_sqlite is None:
            raise PublishGateError(
                "Refusing to publish delta manifest with core_sqlite=null: neither candidate build "
                "nor baseline manifest provides core_sqlite metadata. Run a full build including "
                "nyaya-core.sqlite first."
            )
    else:
        final_manifest = candidate_manifest
        if uploaded_lance_tables and not final_manifest.lancedb_tables:
            final_manifest.lancedb_tables = {
                t: f"releases/{tag}/lancedb" for t in uploaded_lance_tables
            }

    manifest_bytes = json.dumps(final_manifest.model_dump(), indent=2).encode("utf-8")

    # Collect immutable release artifacts in deterministic order (streamed via Path where on disk)
    immutable_items: list[tuple[str, Path | bytes, str]] = []
    if sqlite_path.is_file():
        immutable_items.append(
            (f"releases/{tag}/nyaya-core.sqlite", sqlite_path, "application/vnd.sqlite3")
        )
    sqlite_sha = bdir / "nyaya-core.sqlite.sha256"
    if sqlite_sha.is_file():
        immutable_items.append(
            (f"releases/{tag}/nyaya-core.sqlite.sha256", sqlite_sha, "text/plain")
        )
    if zst_path is not None and zst_path.is_file():
        immutable_items.append(
            (f"releases/{tag}/nyaya-core.sqlite.zst", zst_path, "application/zstd")
        )
    if zst_sha_path is not None and zst_sha_path.is_file():
        immutable_items.append(
            (f"releases/{tag}/nyaya-core.sqlite.zst.sha256", zst_sha_path, "text/plain")
        )

    for ds in candidate_manifest.datasets.values():
        for part in ds.partitions:
            local_rel = _local_rel_from_s3_key(part.s3_key, tag)
            pfile = bdir / local_rel
            if not pfile.is_file():
                raise FileNotFoundError(
                    f"Missing local partition file {pfile} for manifest key {part.s3_key!r}."
                )
            remote_key = (
                part.s3_key
                if part.s3_key.startswith("releases/")
                else f"releases/{tag}/{part.s3_key.lstrip('/')}"
            )
            immutable_items.append((remote_key, pfile, "application/vnd.apache.parquet"))

    release_manifest_item: tuple[str, Path | bytes, str] = (
        f"releases/{tag}/manifest.json",
        manifest_bytes,
        "application/json",
    )

    result = PublishResult(tag=tag, target=target, dry_run=dry_run)
    if dry_run:
        return result

    tracker_lock = threading.Lock()
    bucket_uploaded_this_run: list[str] = []

    try:
        if use_bucket and bucket_client is not None:
            # Step 1: Upload Parquet/SQLite artifacts and LanceDB data/ + _indices/ first
            _upload_batch(
                bucket_client,
                [*immutable_items, *lance_pre_version_items],
                uploaded_tracker=bucket_uploaded_this_run,
                result_keys=result.uploaded_keys,
                tracker_lock=tracker_lock,
            )
            # Step 2: Upload LanceDB _transactions/ and _versions/ strictly AFTER data/ + _indices/
            _upload_batch(
                bucket_client,
                lance_version_items,
                uploaded_tracker=bucket_uploaded_this_run,
                result_keys=result.uploaded_keys,
                tracker_lock=tracker_lock,
            )
            # Step 3: Upload immutable release manifest snapshot
            _upload_batch(
                bucket_client,
                [release_manifest_item],
                uploaded_tracker=bucket_uploaded_this_run,
                result_keys=result.uploaded_keys,
                tracker_lock=tracker_lock,
            )

        if use_public and public_client is not None:
            for remote_key, payload, ctype in [*immutable_items, release_manifest_item]:
                _upload_payload_with_retry(public_client, remote_key, payload, ctype)
                if not use_bucket:
                    result.uploaded_keys.append(remote_key)
            _upload_payload_with_retry(
                public_client, "current/manifest.json", manifest_bytes, "application/json"
            )
            if not use_bucket:
                result.uploaded_keys.append("current/manifest.json")
            fin_pub = getattr(public_client, "finalize", None)
            if callable(fin_pub):
                fin_pub()

        if use_bucket and bucket_client is not None:
            # Step 4: Atomically swap `current/manifest.json` strictly LAST after all targets succeed
            _upload_payload_with_retry(
                bucket_client, "current/manifest.json", manifest_bytes, "application/json"
            )
            result.uploaded_keys.append("current/manifest.json")
            fin_bkt = getattr(bucket_client, "finalize", None)
            if callable(fin_bkt):
                fin_bkt()
    except Exception:
        if use_bucket and bucket_client is not None and bucket_uploaded_this_run:
            del_fn = getattr(bucket_client, "delete_keys", None)
            if callable(del_fn):
                try:
                    del_fn(bucket_uploaded_this_run)
                except Exception:
                    log.warning(
                        "Failed to roll back partial bucket keys for tag %s", tag, exc_info=True
                    )
        raise

    if use_bucket and bucket_client is not None:
        try:
            _prune_old_releases(
                bucket_client,
                final_manifest,
                current_tag=tag,
                keep_releases=keep_releases,
            )
        except Exception:
            log.warning("Retention GC failed for tag %s (swap already succeeded)", tag, exc_info=True)

    return result
