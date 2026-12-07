"""Anonymous ap-south-1 S3 fetcher for Dattam Labs SC & HC OpenJustice buckets."""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from ..state import IngestState, S3DeltaPlan, S3ObjectInfo, parse_s3_list_objects_xml
from .http import SafeHttpFetcher, SecurityError

log = logging.getLogger("nyaya.ingest.s3_dattam")

ALLOWED_DATTAM_BUCKETS = frozenset(
    {
        "indian-supreme-court-judgments",
        "indian-high-court-judgments",
    }
)


@dataclass
class S3SyncSummary:
    """Result summary of syncing an OpenJustice S3 bucket."""

    bucket: str
    delta: S3DeltaPlan
    downloaded_keys: list[str] = field(default_factory=list)
    dry_run: bool = False


def parse_s3_list_objects_page(xml_text: str) -> tuple[list[S3ObjectInfo], str | None]:
    """Parse one AWS S3 ``ListObjectsV2`` XML page and return ``(objects, next_continuation_token)``."""
    objs = parse_s3_list_objects_xml(xml_text)
    root = ET.fromstring(xml_text.strip())
    is_truncated = False
    next_token: str | None = None
    for elem in root:
        tag = elem.tag.split("}", 1)[-1]
        text = (elem.text or "").strip()
        if tag == "IsTruncated":
            is_truncated = text.lower() == "true"
        elif tag == "NextContinuationToken" and text:
            next_token = text
    return objs, (next_token if is_truncated and next_token else None)


def _expand_year_prefixes(
    prefixes: list[str],
    year_from: int | None,
    year_to: int | None,
) -> list[str]:
    if year_from is None and year_to is None:
        return prefixes
    y_min = year_from if year_from is not None else 1950
    y_max = year_to if year_to is not None else max(2026, datetime.now(UTC).year)
    if y_max < y_min:
        return []
    expanded: list[str] = []
    for p in prefixes:
        if "year=" in p:
            expanded.append(p)
        elif p.endswith("/"):
            for yr in range(y_min, y_max + 1):
                expanded.append(f"{p}year={yr}/")
        else:
            expanded.append(p)
    return expanded


def _filter_objects_by_year(
    objects: list[S3ObjectInfo],
    year_from: int | None,
    year_to: int | None,
) -> list[S3ObjectInfo]:
    if year_from is None and year_to is None:
        return objects
    out: list[S3ObjectInfo] = []
    for obj in objects:
        if obj.year is not None:
            if year_from is not None and obj.year < year_from:
                continue
            if year_to is not None and obj.year > year_to:
                continue
        out.append(obj)
    return out


def _resolve_safe_dest(raw_root: Path, key: str) -> Path:
    if not key or key.startswith("/") or "\\" in key:
        raise SecurityError(f"Unsafe S3 object key {key!r}")
    parts = PurePosixPath(key).parts
    if not parts or ".." in parts or any(":" in p for p in parts):
        raise SecurityError(f"Path traversal blocked in S3 object key {key!r}")
    dest = raw_root.joinpath(*parts)
    root_abs = Path(os.path.abspath(raw_root))
    dest_abs = Path(os.path.abspath(dest))
    if not dest_abs.is_relative_to(root_abs):
        raise SecurityError(f"S3 object key escapes raw directory: {key!r}")
    return dest


def _should_skip_s3_key(key: str, *, parquet_only: bool) -> bool:
    if not key or key.endswith("/"):
        return True
    lower = key.lower()
    if (parquet_only or "parquet" in lower) and not lower.endswith(".parquet"):
        return True
    return False


class DattamS3Fetcher:
    """Polls anonymous AWS Open Data S3 ``ListObjectsV2`` across all year prefixes."""

    def __init__(
        self,
        *,
        state: IngestState,
        http_fetcher: SafeHttpFetcher | None = None,
        region: str = "ap-south-1",
    ) -> None:
        self.state = state
        self.region = region
        self.http_fetcher = http_fetcher or SafeHttpFetcher(
            allowed_domains=[
                f"indian-supreme-court-judgments.s3.{region}.amazonaws.com",
                f"indian-high-court-judgments.s3.{region}.amazonaws.com",
            ]
        )

    def bucket_base_url(self, bucket: str) -> str:
        if bucket not in ALLOWED_DATTAM_BUCKETS:
            raise ValueError(f"Bucket {bucket!r} is not an allowlisted Dattam OpenJustice bucket.")
        return f"https://{bucket}.s3.{self.region}.amazonaws.com"

    def _list_prefix_paginated(self, base_url: str, prefix: str) -> list[S3ObjectInfo]:
        collected: list[S3ObjectInfo] = []
        token: str | None = None
        seen_tokens: set[str] = set()
        while True:
            list_url = f"{base_url}/?list-type=2&prefix={quote(prefix, safe='/')}"
            if token is not None:
                list_url += f"&continuation-token={quote(token, safe='')}"
            xml_bytes = self.http_fetcher.fetch_bytes(list_url)
            page_objs, next_token = parse_s3_list_objects_page(xml_bytes.decode("utf-8"))
            collected.extend(page_objs)
            if not next_token or next_token in seen_tokens:
                break
            seen_tokens.add(next_token)
            token = next_token
        return collected

    def sync_bucket(
        self,
        bucket: str,
        work_dir: Path,
        *,
        prefixes: list[str] | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        dry_run: bool = False,
        fixture_xml: str | None = None,
        fixture_index_json: dict[str, Any] | None = None,
        max_workers: int = 8,
        commit_batch_size: int = 25,
    ) -> S3SyncSummary:
        base_url = self.bucket_base_url(bucket)
        listed: list[S3ObjectInfo] = []
        raw_prefixes = list(prefixes or ["metadata/parquet/", "data/tar/"])
        parquet_only = bool(raw_prefixes) and all("parquet" in p.lower() for p in raw_prefixes)
        can_parallel = (
            max_workers > 1
            and bool(getattr(self.http_fetcher, "is_thread_safe", True))
        )

        if fixture_xml is not None:
            listed.extend(parse_s3_list_objects_xml(fixture_xml))
        else:
            target_prefixes = _expand_year_prefixes(raw_prefixes, year_from, year_to)
            if can_parallel and len(target_prefixes) > 1:
                with ThreadPoolExecutor(max_workers=min(max_workers, len(target_prefixes))) as pool:
                    for prefix_objs in pool.map(
                        lambda p: self._list_prefix_paginated(base_url, p),
                        target_prefixes,
                    ):
                        listed.extend(prefix_objs)
            else:
                for prefix in target_prefixes:
                    listed.extend(self._list_prefix_paginated(base_url, prefix))

        raw_root = work_dir / "raw" / bucket
        filtered: list[S3ObjectInfo] = []
        for obj in _filter_objects_by_year(listed, year_from, year_to):
            if obj.key.endswith("/"):
                continue
            _resolve_safe_dest(raw_root, obj.key)
            if _should_skip_s3_key(obj.key, parquet_only=parquet_only):
                continue
            filtered.append(obj)

        delta = self.state.plan_s3_delta(
            bucket,
            filtered,
            index_json=fixture_index_json,
            raw_dir=raw_root,
        )
        summary = S3SyncSummary(bucket=bucket, delta=delta, dry_run=dry_run)

        to_fetch = [*delta.added, *delta.modified]
        total_mb = sum(o.size_bytes for o in to_fetch) / (1024 * 1024)
        try:
            free_gb = shutil.disk_usage(work_dir if work_dir.exists() else work_dir.parent).free / (1024**3)
        except OSError:
            free_gb = -1.0
        log.info(
            "S3 delta plan [%s]: added=%d modified=%d unchanged=%d to_fetch=%d (%.2f MB) free_disk=%.2f GB",
            bucket,
            len(delta.added),
            len(delta.modified),
            len(delta.unchanged),
            len(to_fetch),
            total_mb,
            free_gb,
        )

        if dry_run or not to_fetch:
            return summary

        batch_sz = max(1, int(commit_batch_size))
        pending_commit: list[S3ObjectInfo] = []
        last_log_t = time.monotonic()

        def _fetch_one(obj: S3ObjectInfo) -> S3ObjectInfo:
            dest = _resolve_safe_dest(raw_root, obj.key)
            if fixture_xml is not None:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(json.dumps({"key": obj.key, "etag": obj.etag}).encode("utf-8"))
            else:
                obj_url = f"{base_url}/{quote(obj.key, safe='/')}"
                self.http_fetcher.download_to_file(obj_url, dest)
                if obj.size_bytes > 0:
                    actual_size = dest.stat().st_size
                    if actual_size != obj.size_bytes:
                        dest.unlink(missing_ok=True)
                        raise ValueError(
                            f"Downloaded size mismatch for {obj.key!r}: "
                            f"expected {obj.size_bytes} bytes, got {actual_size}"
                        )
            return obj

        def _record_done(done_obj: S3ObjectInfo) -> None:
            nonlocal last_log_t
            summary.downloaded_keys.append(done_obj.key)
            pending_commit.append(done_obj)
            if len(pending_commit) >= batch_sz:
                self.state.commit_s3_objects(bucket, pending_commit)
                pending_commit.clear()
            now = time.monotonic()
            if len(summary.downloaded_keys) % 25 == 0 or (now - last_log_t) >= 15.0:
                log.info(
                    "S3 sync [%s] progress: %d/%d files downloaded",
                    bucket,
                    len(summary.downloaded_keys),
                    len(to_fetch),
                )
                last_log_t = now

        try:
            if fixture_xml is None and can_parallel and len(to_fetch) > 1:
                with ThreadPoolExecutor(max_workers=min(max_workers, len(to_fetch))) as pool:
                    futures = [pool.submit(_fetch_one, obj) for obj in to_fetch]
                    for fut in as_completed(futures):
                        _record_done(fut.result())
            else:
                for obj in to_fetch:
                    _record_done(_fetch_one(obj))
        finally:
            if pending_commit:
                self.state.commit_s3_objects(bucket, pending_commit)
                pending_commit.clear()

        return summary
