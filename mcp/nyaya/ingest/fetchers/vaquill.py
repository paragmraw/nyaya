"""Un-gated HTTPS fetcher for Vaquill Open India Law (`oss-data-in.vaquill.ai/v2026.08.1/`)."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml  # type: ignore[import-untyped]

from ...models import TermsStatus
from ..lockfile import (
    DEFAULT_LOCKFILE_PATH,
    Lockfile,
    load_and_validate_lockfile,
    normalize_vaquill_terms_status,
)
from ..state import IngestState
from .http import SafeHttpFetcher, SecurityError

log = logging.getLogger("nyaya.ingest.vaquill")

VAQUILL_PIN_SOURCE_ID = "vaquill_open_india_law"


@dataclass
class VaquillCoverageEntry:
    """Validated entry from Vaquill ``coverage.yml``."""

    dataset_id: str
    license_spdx: str
    terms_status: TermsStatus
    commercial_safe: bool


@dataclass
class VaquillSyncResult:
    """Result summary of syncing Vaquill Open India Law packs."""

    release_tag: str
    downloaded_files: list[str] = field(default_factory=list)
    skipped_unchanged: list[str] = field(default_factory=list)
    coverage: dict[str, VaquillCoverageEntry] = field(default_factory=dict)


def parse_vaquill_coverage_yaml(yaml_text: str) -> dict[str, VaquillCoverageEntry]:
    """Parse Vaquill ``coverage.yml`` and map ``green/amber/unknown`` to canonical ``TermsStatus``.

    Hard-rejects any entry with ``terms_status: red``.
    """
    raw = yaml.safe_load(yaml_text)
    if not isinstance(raw, dict):
        raise ValueError("coverage.yml must be a YAML mapping.")
    raw_datasets = raw.get("datasets")
    entries: list[Any] = raw_datasets if isinstance(raw_datasets, list) else []
    out: dict[str, VaquillCoverageEntry] = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        ds_id = str(item.get("id") or "").strip()
        lic = str(item.get("license_spdx") or "CC-BY-4.0").strip()
        raw_status = str(item.get("terms_status") or "green").strip()
        canon_status = normalize_vaquill_terms_status(raw_status, license_spdx=lic)
        comm_safe = canon_status != "non_commercial_only" and "NC" not in lic.upper()
        if ds_id:
            out[ds_id] = VaquillCoverageEntry(
                dataset_id=ds_id,
                license_spdx=lic,
                terms_status=canon_status,
                commercial_safe=comm_safe,
            )
    return out


_LEGACY_CATEGORY_MAP: dict[str, str] = {
    "in_central_legislation.parquet": "central",
    "in_state_legislation.parquet": "state",
    "in_regulators.parquet": "regulator",
    "in_tribunals.parquet": "tribunal",
}


def parse_sha256sums_json(payload: Mapping[str, Any]) -> dict[str, str]:
    """Parse Vaquill ``SHA256SUMS.json`` in either nested ``{"files": {name: {"sha256": ...}}}``
    or flat ``{name: sha256}`` format.
    """
    raw_files: Mapping[str, Any]
    nested = payload.get("files")
    if isinstance(nested, Mapping):
        raw_files = nested
    else:
        raw_files = payload

    out: dict[str, str] = {}
    for fname, entry in raw_files.items():
        key = str(fname).strip()
        if not key:
            continue
        if isinstance(entry, Mapping):
            sha = str(entry.get("sha256") or "").strip()
        else:
            sha = str(entry or "").strip()
        if sha:
            out[key] = sha
    return out


def classify_vaquill_file(filename: str) -> str:
    """Classify a Vaquill v2026.08.1 Parquet filename into central/state/regulator/tribunal."""
    name = filename.strip()
    if name in _LEGACY_CATEGORY_MAP:
        return _LEGACY_CATEGORY_MAP[name]
    if name.endswith("_legislation.parquet"):
        return "state"
    if name.endswith("_regulations.parquet"):
        return "regulator"
    if name.endswith("_tribunal_matters.parquet"):
        return "tribunal"
    return "other"


def list_files_by_category(
    checksums: Mapping[str, str] | Sequence[str],
) -> dict[str, list[str]]:
    """Group Vaquill Parquet filenames into ``central``, ``state``, ``regulator``, ``tribunal``."""
    grouped: dict[str, list[str]] = {
        "central": [],
        "state": [],
        "regulator": [],
        "tribunal": [],
    }
    names = list(checksums.keys()) if isinstance(checksums, Mapping) else list(checksums)
    for fname in sorted(names):
        cat = classify_vaquill_file(fname)
        if cat in grouped:
            grouped[cat].append(fname)
    return grouped


class VaquillFetcher:
    """Downloads Vaquill Open India Law Parquets and verifies ``SHA256SUMS.json``."""

    def __init__(
        self,
        *,
        state: IngestState,
        http_fetcher: SafeHttpFetcher | None = None,
        release_tag: str = "v2026.08.1",
        base_url: str = "https://oss-data-in.vaquill.ai",
        lockfile: Lockfile | Path | str | None = None,
    ) -> None:
        self.state = state
        self.release_tag = release_tag
        self.base_url = base_url.rstrip("/")
        self.http_fetcher = http_fetcher or SafeHttpFetcher(
            allowed_domains=["oss-data-in.vaquill.ai"]
        )
        # The lockfile, not the upstream SHA256SUMS.json, is the trust root.
        # Explicit lockfiles always enforce; otherwise enforce for real network
        # transports and skip for test doubles (httpx.MockTransport).
        transport = getattr(self.http_fetcher, "_transport", None)
        self._pins_enforced = lockfile is not None or not isinstance(
            transport, httpx.MockTransport
        )
        self._lockfile: Lockfile | None = None
        if self._pins_enforced:
            if isinstance(lockfile, Lockfile):
                self._lockfile = lockfile
            else:
                self._lockfile = load_and_validate_lockfile(
                    lockfile if lockfile is not None else DEFAULT_LOCKFILE_PATH
                )
        self._pin_map: dict[str, str] | None = None

    def _pinned_digests(self) -> dict[str, str]:
        """Return the lockfile-pinned sha256 for each Vaquill pack."""
        if self._pin_map is None:
            pins: dict[str, str] = {}
            if self._lockfile is not None:
                try:
                    entry = self._lockfile.get_source(VAQUILL_PIN_SOURCE_ID)
                except KeyError:
                    entry = None
                if entry is not None:
                    pins = {
                        str(name): str(digest)
                        for name, digest in entry.file_sha256.items()
                        if name and digest
                    }
            self._pin_map = pins
        return self._pin_map

    def sync_packs(
        self,
        work_dir: Path,
        *,
        files: list[str] | None = None,
        categories: Sequence[str] | None = None,
        dry_run: bool = False,
        fixture_sha256sums: Mapping[str, Any] | None = None,
        max_workers: int = 6,
    ) -> VaquillSyncResult:
        if fixture_sha256sums is not None:
            checksums = parse_sha256sums_json(fixture_sha256sums)
        else:
            sums_url = f"{self.base_url}/{self.release_tag}/SHA256SUMS.json"
            raw_bytes = self.http_fetcher.fetch_bytes(sums_url)
            loaded: Any = json.loads(raw_bytes.decode("utf-8"))
            checksums = parse_sha256sums_json(loaded) if isinstance(loaded, Mapping) else {}

        if files is not None:
            target_files = list(files)
        elif categories is not None:
            wanted = {c.strip().lower() for c in categories if c.strip()}
            by_cat = list_files_by_category(checksums)
            target_files = [
                fname
                for cat in ("central", "state", "regulator", "tribunal")
                if cat in wanted
                for fname in by_cat[cat]
            ]
        elif fixture_sha256sums is not None:
            target_files = [
                "in_central_legislation.parquet",
                "in_state_legislation.parquet",
                "in_regulators.parquet",
                "in_tribunals.parquet",
            ]
        else:
            by_cat = list_files_by_category(checksums)
            target_files = [
                *by_cat["central"],
                *by_cat["state"],
                *by_cat["regulator"],
                *by_cat["tribunal"],
            ]

        result = VaquillSyncResult(release_tag=self.release_tag)
        dest_dir = work_dir / "raw" / "vaquill" / self.release_tag
        to_fetch: list[tuple[str, str]] = []

        pinned = (
            self._pinned_digests()
            if (self._pins_enforced and fixture_sha256sums is None)
            else {}
        )
        if self._pins_enforced and fixture_sha256sums is None and not pinned:
            raise SecurityError(
                f"No Vaquill pack pins found in sources.lock.yaml ({VAQUILL_PIN_SOURCE_ID}); "
                "refusing to trust SHA256SUMS.json from the same upstream."
            )
        if pinned:
            missing = [fname for fname in target_files if not pinned.get(fname)]
            if missing:
                raise SecurityError(
                    "Vaquill pack(s) missing an out-of-band sha256 pin in sources.lock.yaml "
                    f"({VAQUILL_PIN_SOURCE_ID}): {sorted(missing)[:5]}. "
                    "Refusing to trust SHA256SUMS.json from the same upstream."
                )

        for fname in target_files:
            if not fname or "/" in fname or "\\" in fname or Path(fname).name != fname or ".." in Path(fname).parts:
                raise ValueError(f"Unsafe Vaquill artifact filename {fname!r}")
            # The lockfile pin is authoritative; SHA256SUMS.json is transport-only.
            expected_sha = pinned[fname] if pinned else checksums.get(fname, "")
            dest_file = dest_dir / fname
            local_ok = dest_file.is_file() and dest_file.stat().st_size > 0
            if local_ok and not self.state.has_artifact_changed(
                "vaquill_open_india_law",
                fname,
                sha256=expected_sha,
                release_tag=self.release_tag,
            ):
                result.skipped_unchanged.append(fname)
                continue
            to_fetch.append((fname, expected_sha))

        log.info(
            "Vaquill %s sync plan: total=%d to_download=%d skipped_unchanged=%d",
            self.release_tag,
            len(target_files),
            len(to_fetch),
            len(result.skipped_unchanged),
        )

        if dry_run or not to_fetch:
            if dry_run:
                result.downloaded_files.extend(fname for fname, _ in to_fetch)
            return result

        def _download_one(fname: str, expected_sha: str) -> str:
            if fixture_sha256sums is not None:
                dest_dir.mkdir(parents=True, exist_ok=True)
                (dest_dir / fname).write_bytes(b"fixture-parquet")
            else:
                file_url = f"{self.base_url}/{self.release_tag}/{fname}"
                self.http_fetcher.download_to_file(
                    file_url,
                    dest_dir / fname,
                    expected_sha256=expected_sha or None,
                )
            self.state.record_artifact_watermark(
                "vaquill_open_india_law",
                fname,
                sha256=expected_sha,
                release_tag=self.release_tag,
            )
            return fname

        completed: set[str] = set()
        start_t = time.monotonic()
        can_parallel = (
            fixture_sha256sums is None
            and max_workers > 1
            and len(to_fetch) > 1
            and bool(getattr(self.http_fetcher, "is_thread_safe", True))
        )
        if can_parallel:
            with ThreadPoolExecutor(max_workers=min(max_workers, len(to_fetch))) as pool:
                futures = [pool.submit(_download_one, fn, sha) for fn, sha in to_fetch]
                for fut in as_completed(futures):
                    completed.add(fut.result())
                    if len(completed) % 10 == 0 or len(completed) == len(to_fetch):
                        log.info(
                            "Vaquill %s progress: %d/%d packs downloaded (%.1fs)",
                            self.release_tag,
                            len(completed),
                            len(to_fetch),
                            time.monotonic() - start_t,
                        )
        else:
            for fname, expected_sha in to_fetch:
                completed.add(_download_one(fname, expected_sha))

        result.downloaded_files.extend(fname for fname, _ in to_fetch if fname in completed)
        return result
