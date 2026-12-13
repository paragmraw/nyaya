"""Fetchers and sanitizers for academic/research packs:
- DDL 81M District Courts (`CC-BY-NC-SA-4.0`, `commercial_safe=False`, strips ML religion/caste columns)
- ILDC Supreme Court Research Pack (`CC-BY-NC-4.0`, `commercial_safe=False`)
- Justice Hub KHOJ High Court Judges (`CC-BY-4.0`, `commercial_safe=True`)
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from ...citations import normalize_jurisdiction
from ..lockfile import (
    DEFAULT_LOCKFILE_PATH,
    Lockfile,
    SourceEntry,
    load_and_validate_lockfile,
    record_source_pin,
    source_pins_required,
    update_source_pins_requested,
)
from ..state import IngestState
from .http import SafeHttpFetcher, SecurityError

DDL_BANNED_DEMOGRAPHIC_COLUMNS = frozenset(
    {
        "predicted_religion",
        "predicted_caste",
        "judge_predicted_religion",
        "judge_predicted_caste",
        "defendant_religion",
        "petitioner_religion",
        "defendant_caste",
        "petitioner_caste",
    }
)

# Zip-bomb bounds for untrusted research archives (F82). These are generous for
# the ~5 GiB DDL bundle while still bounding disk/CPU from a high-ratio archive.
MAX_ZIP_MEMBERS = 10_000
MAX_ZIP_MEMBER_UNCOMPRESSED_BYTES = 4 * 1024 * 1024 * 1024
MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES = 12 * 1024 * 1024 * 1024
MAX_ZIP_COMPRESSION_RATIO = 250.0

# Sources whose fetches must resolve to an immutable revision / pinned digest.
PIN_MANAGED_SOURCE_IDS = frozenset(
    {
        "ildc",
        "opennyai_legal_nlp",
        "overthelex_decisions",
        "india_public_courts",
    }
)


def safe_int(value: Any) -> int | None:
    """Coerce an untrusted scalar to ``int`` without raising."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        value = text
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None

RESEARCH_SOURCE_IDS: tuple[str, ...] = (
    "justicehub_khoj",
    "ddl_81m",
    "ildc",
)

DDL_JUDICIAL_DATA_PAGE_URL = "https://www.devdatalab.org/judicial-data"
DDL_DROPBOX_SHARE_URL = (
    "https://www.dropbox.com/sh/hkcde3z2l1h9mq1/AADRe-BuBQ92ozAJiG7YERdCa?dl=1"
)
INDIA_PUBLIC_COURTS_URL = (
    "https://huggingface.co/datasets/therajasekhar/india-public-courts/resolve/main/data/courts.parquet"
)
DAKSH_DEFAULT_CSV_URLS: tuple[str, ...] = (
    "https://www.dakshindia.org/wp-content/uploads/2023/01/daksh_case_types.csv",
)
_DROPBOX_LINK_RE = re.compile(
    r"https://(?:www\.)?dropbox\.com/(?:sh|scl/fo)/[^\s\"'<>]+",
    re.IGNORECASE,
)

_HONORIFIC_RE = re.compile(
    r"^(?:(?:hon'?ble|mr\.?|mrs\.?|ms\.?|shri|smt\.?|dr\.?|justice)\s+)+",
    re.IGNORECASE,
)


@dataclass
class ResearchFetchResult:
    """Result summary of syncing or fetching a research pack or directory."""

    source_id: str
    uri: str
    dest_path: Path | None = None
    sha256: str = ""
    byte_count: int = 0
    skipped_unchanged: bool = False
    dry_run: bool = False


def sanitize_ddl_district_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    extra_drop_columns: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Strip ML-inferred religion/caste columns from DDL District Court rows and force
    ``commercial_safe=False``, ``license_spdx="CC-BY-NC-SA-4.0"``, ``terms_status="non_commercial_only"``.
    """
    drop_set = set(DDL_BANNED_DEMOGRAPHIC_COLUMNS)
    if extra_drop_columns:
        drop_set.update(c.strip() for c in extra_drop_columns if c.strip())

    cleaned: list[dict[str, Any]] = []
    for row in rows:
        item = {k: v for k, v in row.items() if k not in drop_set}
        item["commercial_safe"] = False
        item["license_spdx"] = "CC-BY-NC-SA-4.0"
        item["terms_status"] = "non_commercial_only"
        item["source_id"] = "ddl_81m"
        cleaned.append(item)
    return cleaned


def tag_ildc_research_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Ensure ILDC research rows carry mandatory non-commercial provenance metadata."""
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["commercial_safe"] = False
        item["license_spdx"] = "CC-BY-NC-4.0"
        item["terms_status"] = "non_commercial_only"
        item["source_id"] = str(item.get("source_id") or "ildc")
        out.append(item)
    return out


def normalize_judge_name(raw_name: str) -> str:
    """Strip judicial honorifics and collapse whitespace for canonical HC judge matching."""
    cleaned = re.sub(r"\s+", " ", (raw_name or "").strip())
    cleaned = _HONORIFIC_RE.sub("", cleaned).strip(" ,.-")
    return cleaned


def _resolve_lockfile(lockfile: Lockfile | Path | str | None) -> Lockfile:
    if lockfile is None:
        return load_and_validate_lockfile(DEFAULT_LOCKFILE_PATH)
    if isinstance(lockfile, Lockfile):
        return lockfile
    return load_and_validate_lockfile(lockfile)


def _read_research_files(staged_dir: Path) -> list[dict[str, Any]]:
    if not staged_dir.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(staged_dir.rglob("*")):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix == ".parquet":
            con = duckdb.connect(":memory:")
            try:
                escaped = str(path).replace("'", "''")
                cur = con.execute(f"SELECT * FROM read_parquet('{escaped}')")
                cols = [desc[0] for desc in (cur.description or ())]
                rows.extend(dict(zip(cols, r, strict=False)) for r in cur.fetchall())
            finally:
                con.close()
        elif suffix == ".json":
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, list):
                rows.extend(dict(x) for x in payload if isinstance(x, dict))
            elif isinstance(payload, dict):
                extracted = False
                for key in ("records", "rows", "data", "judges", "cases", "items"):
                    val = payload.get(key)
                    if isinstance(val, list):
                        rows.extend(dict(x) for x in val if isinstance(x, dict))
                        extracted = True
                        break
                if not extracted:
                    rows.append(dict(payload))
        elif suffix == ".jsonl":
            for line in path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped:
                    item = json.loads(stripped)
                    if isinstance(item, dict):
                        rows.append(item)
        elif suffix == ".csv":
            with path.open("r", encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                rows.extend(dict(r) for r in reader)
    return rows


class ResearchPacksFetcher:
    """Fetches and loads DDL 81M, ILDC, and Justice Hub KHOJ packs with strict license hygiene."""

    def __init__(
        self,
        http_fetcher: SafeHttpFetcher | None = None,
        lockfile: Lockfile | Path | str | None = None,
        *,
        state: IngestState | None = None,
    ) -> None:
        self.lockfile = _resolve_lockfile(lockfile)
        if isinstance(lockfile, Lockfile):
            self._lockfile_path: Path | None = None
        elif lockfile is None:
            self._lockfile_path = DEFAULT_LOCKFILE_PATH
        else:
            self._lockfile_path = Path(lockfile)
        self.http_fetcher = http_fetcher or SafeHttpFetcher(
            allowed_domains=self.lockfile.allowed_domains
        )
        self.state = state

    def get_source_entry(self, source_id: str) -> SourceEntry:
        if source_id not in RESEARCH_SOURCE_IDS:
            raise ValueError(
                f"Unknown research source {source_id!r}; expected one of {RESEARCH_SOURCE_IDS}"
            )
        return self.lockfile.get_source(source_id)

    @staticmethod
    def _pinned_url(entry: SourceEntry, target_url: str, *, explicit: bool) -> str:
        """Rewrite a mutable HF ``resolve/main`` URL to the pinned commit.

        Explicit caller URLs (tests, user overrides) are left untouched; the
        configured source URI is always resolved to its immutable revision when
        one is pinned.
        """
        if explicit or not entry.revision:
            return target_url
        if "/resolve/main/" in target_url:
            return target_url.replace(
                "/resolve/main/", f"/resolve/{entry.revision}/", 1
            )
        return target_url

    @staticmethod
    def _pin_for_filename(entry: SourceEntry, fname: str) -> str | None:
        for key in (fname, Path(fname).name):
            value = entry.file_sha256.get(key)
            if value:
                return value
        return entry.sha256

    def fetch_source(
        self,
        source_id: str,
        *,
        work_dir: Path | str | None = None,
        dest_dir: Path | str | None = None,
        url: str | None = None,
        expected_sha256: str | None = None,
        verify_sha256: bool = True,
        dry_run: bool = False,
        fixture: bool = False,
    ) -> ResearchFetchResult:
        entry = self.get_source_entry(source_id)
        target_url = self._pinned_url(entry, url or entry.uri, explicit=url is not None)
        raw_name = Path(urlsplit(target_url).path).name
        is_artifact = bool(raw_name) and "." in raw_name
        fname = raw_name if is_artifact else f"{source_id}.json"
        sha_to_check = (
            expected_sha256
            if expected_sha256 is not None
            else (self._pin_for_filename(entry, fname) if verify_sha256 else None)
        )

        resolved_dir: Path | None = None
        if dest_dir is not None:
            resolved_dir = Path(dest_dir)
        elif work_dir is not None:
            resolved_dir = Path(work_dir) / "raw" / source_id

        dest_path = (resolved_dir / fname) if resolved_dir is not None else None

        if dry_run:
            return ResearchFetchResult(
                source_id=source_id,
                uri=target_url,
                dest_path=dest_path,
                sha256=sha_to_check or "",
                dry_run=True,
            )

        if fixture:
            payload = self._fixture_payload_bytes(source_id)
            digest = hashlib.sha256(payload).hexdigest()
            if dest_path is not None:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                dest_path.write_bytes(payload)
            if self.state is not None:
                self.state.record_artifact_watermark(
                    source_id,
                    fname,
                    sha256=digest,
                    release_tag=entry.release_tag or "",
                )
            return ResearchFetchResult(
                source_id=source_id,
                uri=target_url,
                dest_path=dest_path,
                sha256=digest,
                byte_count=len(payload),
            )

        explicit_url = url is not None
        has_immutable_revision = bool(
            entry.revision or entry.dataset_revisions or entry.pin_source
        )
        if (
            verify_sha256
            and source_id in PIN_MANAGED_SOURCE_IDS
            and not sha_to_check
            and (explicit_url or not has_immutable_revision)
        ):
            raise SecurityError(
                f"Source {source_id!r} is not pinned to an immutable revision/sha256 "
                "in sources.lock.yaml; refusing mutable upstream content."
            )

        if self.state is not None and sha_to_check and dest_path is not None and dest_path.is_file():
            if not self.state.has_artifact_changed(
                source_id,
                fname,
                sha256=sha_to_check,
                release_tag=entry.release_tag or "",
            ):
                return ResearchFetchResult(
                    source_id=source_id,
                    uri=target_url,
                    dest_path=dest_path,
                    sha256=sha_to_check,
                    byte_count=dest_path.stat().st_size,
                    skipped_unchanged=True,
                )

        if dest_path is not None:
            digest = self.http_fetcher.download_to_file(
                target_url,
                dest_path,
                expected_sha256=sha_to_check,
            )
            byte_count = dest_path.stat().st_size
        else:
            raw_bytes = self.http_fetcher.fetch_bytes(
                target_url,
                expected_sha256=sha_to_check,
            )
            digest = hashlib.sha256(raw_bytes).hexdigest()
            byte_count = len(raw_bytes)

        if self.state is not None:
            self.state.record_artifact_watermark(
                source_id,
                fname,
                sha256=digest,
                release_tag=entry.release_tag or "",
            )

        return ResearchFetchResult(
            source_id=source_id,
            uri=target_url,
            dest_path=dest_path,
            sha256=digest,
            byte_count=byte_count,
        )

    def sync_source(
        self,
        source_id: str,
        *,
        work_dir: Path | str,
        dry_run: bool = False,
        fixture: bool = False,
        verify_sha256: bool = True,
    ) -> ResearchFetchResult:
        return self.fetch_source(
            source_id,
            work_dir=work_dir,
            dry_run=dry_run,
            fixture=fixture,
            verify_sha256=verify_sha256,
        )

    def discover_ddl_dropbox_url(self, *, html: str | None = None) -> str:
        """Inspect DDL's judicial-data page for the Dropbox share URL and normalize ``dl=1``."""
        page_html = html
        if page_html is None:
            page_html = self.http_fetcher.fetch_bytes(DDL_JUDICIAL_DATA_PAGE_URL).decode(
                "utf-8", errors="replace"
            )
        m = _DROPBOX_LINK_RE.search(page_html)
        if not m:
            return DDL_DROPBOX_SHARE_URL
        found = m.group(0)
        if "dl=0" in found:
            return found.replace("dl=0", "dl=1")
        if "dl=1" not in found:
            sep = "&" if "?" in found else "?"
            return f"{found}{sep}dl=1"
        return found

    @staticmethod
    def _safe_extract_zip(
        archive_path: Path,
        dest_dir: Path,
        *,
        max_members: int = MAX_ZIP_MEMBERS,
        max_member_bytes: int = MAX_ZIP_MEMBER_UNCOMPRESSED_BYTES,
        max_total_bytes: int = MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES,
        max_ratio: float = MAX_ZIP_COMPRESSION_RATIO,
    ) -> list[Path]:
        """Extract supported members safely, bounding zip-slip and zip bombs.

        Enforces a member-count cap, a per-member uncompressed byte cap, a total
        uncompressed byte cap and a compression-ratio cap while streaming (so a
        high-ratio archive cannot fill the runner's disk).
        """
        extracted: list[Path] = []
        root = dest_dir.resolve()
        total_written = 0
        member_count = 0
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                member_count += 1
                if member_count > max_members:
                    raise ValueError(
                        f"Zip archive has too many members (> {max_members})"
                    )
                rel = Path(member.filename)
                if rel.is_absolute() or ".." in rel.parts:
                    raise ValueError(f"Unsafe zip member path {member.filename!r}")
                target = (root / rel).resolve()
                if not target.is_relative_to(root):
                    raise ValueError(f"Zip member escapes target directory: {member.filename!r}")
                if target.suffix.lower() not in {".parquet", ".csv", ".json", ".jsonl"}:
                    continue

                declared_size = int(member.file_size)
                if declared_size > max_member_bytes:
                    raise ValueError(
                        f"Zip member {member.filename!r} declares {declared_size} "
                        f"uncompressed bytes (> {max_member_bytes})"
                    )
                if declared_size > 0:
                    compress_size = int(member.compress_size)
                    if compress_size <= 0 or declared_size / compress_size > max_ratio:
                        raise ValueError(
                            f"Zip member {member.filename!r} exceeds compression ratio cap "
                            f"({max_ratio})"
                        )
                if total_written + declared_size > max_total_bytes:
                    raise ValueError(
                        f"Zip archive exceeds total uncompressed byte cap ({max_total_bytes})"
                    )

                target.parent.mkdir(parents=True, exist_ok=True)
                tmp_target = target.with_suffix(target.suffix + ".part")
                written = 0
                try:
                    with zf.open(member, "r") as src, tmp_target.open("wb") as dst:
                        while chunk := src.read(65536):
                            written += len(chunk)
                            if written > max_member_bytes:
                                raise ValueError(
                                    f"Zip member {member.filename!r} exceeded per-member "
                                    f"uncompressed cap ({max_member_bytes})"
                                )
                            if total_written + written > max_total_bytes:
                                raise ValueError(
                                    "Zip archive exceeded total uncompressed byte cap "
                                    f"({max_total_bytes})"
                                )
                            dst.write(chunk)
                    compress_size = int(member.compress_size)
                    if written > 0 and (compress_size <= 0 or written / compress_size > max_ratio):
                        raise ValueError(
                            f"Zip member {member.filename!r} exceeded compression ratio cap "
                            f"({max_ratio})"
                        )
                    tmp_target.replace(target)
                except Exception:
                    tmp_target.unlink(missing_ok=True)
                    raise
                total_written += written
                extracted.append(target)
        return extracted

    def sync_ddl_archive(
        self,
        *,
        work_dir: Path | str,
        url: str | None = None,
        expected_sha256: str | None = None,
        dry_run: bool = False,
        fixture: bool = False,
        extract_zip: bool = True,
        update_pins: bool = False,
    ) -> ResearchFetchResult:
        """Sync DDL 81M District Courts archive from Dropbox share respecting allowlist/dry_run/fixture."""
        target_url = url or DDL_DROPBOX_SHARE_URL
        raw_dir = Path(work_dir) / "raw" / "ddl_81m"
        dest_path = raw_dir / ("ddl_81m_fixture.parquet" if fixture else "ddl_81m_bundle.zip")

        entry = self.get_source_entry("ddl_81m")
        pinned_sha = (expected_sha256 or entry.archive_sha256 or "").strip() or None
        update_mode = update_source_pins_requested(update_pins)
        if not pinned_sha and source_pins_required() and not update_mode:
            raise SecurityError(
                "Source 'ddl_81m' has no archive_sha256 pin in sources.lock.yaml; "
                "refusing the mutable Dropbox bundle because "
                "NYAYA_REQUIRE_SOURCE_PINS is set. Record a trusted digest with "
                "--update-pins (or NYAYA_UPDATE_SOURCE_PINS=1)."
            )

        if dry_run:
            return ResearchFetchResult(
                source_id="ddl_81m",
                uri=target_url,
                dest_path=dest_path,
                sha256=pinned_sha or "",
                dry_run=True,
            )

        if fixture:
            buf = io.BytesIO()
            pq.write_table(
                pa.Table.from_pylist(json.loads(self._fixture_payload_bytes("ddl_81m").decode("utf-8"))),
                buf,
            )
            payload = buf.getvalue()
            digest = hashlib.sha256(payload).hexdigest()
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(payload)
            return ResearchFetchResult(
                source_id="ddl_81m",
                uri=target_url,
                dest_path=dest_path,
                sha256=digest,
                byte_count=len(payload),
            )

        digest = self.http_fetcher.download_to_file(
            target_url,
            dest_path,
            expected_sha256=pinned_sha,
        )
        # A pin is only recorded from an explicit --update-pins run; otherwise a
        # missing pin either fetched unpinned (compat) or failed closed above.
        if not pinned_sha and update_mode:
            if self._lockfile_path is not None:
                record_source_pin(self._lockfile_path, "ddl_81m", archive_sha256=digest)
            entry.archive_sha256 = digest
        if self.state is not None:
            self.state.record_artifact_watermark(
                "ddl_81m", dest_path.name, sha256=digest
            )
        if extract_zip and zipfile.is_zipfile(dest_path):
            extracted = self._safe_extract_zip(dest_path, raw_dir)
            byte_count = sum(p.stat().st_size for p in extracted if p.is_file())
            dest_path.unlink(missing_ok=True)
        else:
            byte_count = dest_path.stat().st_size
        return ResearchFetchResult(
            source_id="ddl_81m",
            uri=target_url,
            dest_path=dest_path,
            sha256=digest,
            byte_count=byte_count,
        )

    def sync_india_public_courts(
        self,
        *,
        work_dir: Path | str,
        url: str | None = None,
        expected_sha256: str | None = None,
        dry_run: bool = False,
        fixture: bool = False,
    ) -> ResearchFetchResult:
        """Sync ``therajasekhar/india-public-courts`` ``data/courts.parquet`` from HuggingFace."""
        entry = self.lockfile.get_source("india_public_courts")
        target_url = self._pinned_url(
            entry, url or INDIA_PUBLIC_COURTS_URL, explicit=url is not None
        )
        fname = Path(urlsplit(target_url).path).name or "courts.parquet"
        sha_to_check = (
            expected_sha256
            if expected_sha256 is not None
            else self._pin_for_filename(entry, fname)
        )
        raw_dir = Path(work_dir) / "raw" / "india_public_courts"
        dest_path = raw_dir / "courts.parquet"

        if dry_run:
            return ResearchFetchResult(
                source_id="india_public_courts",
                uri=target_url,
                dest_path=dest_path,
                sha256=sha_to_check or "",
                dry_run=True,
            )

        if fixture:
            buf = io.BytesIO()
            pq.write_table(
                pa.Table.from_pylist(
                    [
                        {
                            "entity_uid": "dist:mh:pune",
                            "court_name": "District and Sessions Court, Pune",
                            "court_type": "district",
                            "city": "Pune",
                            "state": "Maharashtra",
                            "established_year": 1960,
                            "jurisdiction": "Pune District",
                            "source": "eCourts",
                        }
                    ]
                ),
                buf,
            )
            payload = buf.getvalue()
            digest = hashlib.sha256(payload).hexdigest()
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(payload)
            return ResearchFetchResult(
                source_id="india_public_courts",
                uri=target_url,
                dest_path=dest_path,
                sha256=digest,
                byte_count=len(payload),
            )

        if not sha_to_check:
            raise SecurityError(
                "Source 'india_public_courts' has no pinned sha256 in sources.lock.yaml; "
                "refusing mutable upstream content."
            )

        digest = self.http_fetcher.download_to_file(
            target_url,
            dest_path,
            expected_sha256=sha_to_check,
        )
        return ResearchFetchResult(
            source_id="india_public_courts",
            uri=target_url,
            dest_path=dest_path,
            sha256=digest,
            byte_count=dest_path.stat().st_size,
        )

    def load_india_public_courts(self, staged_dir: Path | str) -> list[dict[str, Any]]:
        """Load and normalize staged ``therajasekhar/india-public-courts`` directory rows."""
        raw = _read_research_files(Path(staged_dir))
        out: list[dict[str, Any]] = []
        for row in raw:
            state_raw = str(row.get("state") or "").strip()
            item = dict(row)
            item["state_code"] = normalize_jurisdiction(state_raw) if state_raw else None
            item["source_id"] = "india_public_courts"
            out.append(item)
        return out

    def sync_daksh_csvs(
        self,
        *,
        work_dir: Path | str,
        urls: Sequence[str] | None = None,
        expected_sha256s: Mapping[str, str] | None = None,
        dry_run: bool = False,
        fixture: bool = False,
    ) -> list[ResearchFetchResult]:
        """Sync DAKSH civil/criminal case-type and stage CSVs respecting allowlist/dry_run/fixture."""
        target_urls = list(urls) if urls is not None else list(DAKSH_DEFAULT_CSV_URLS)
        raw_dir = Path(work_dir) / "raw" / "daksh"
        results: list[ResearchFetchResult] = []
        sha_map = expected_sha256s or {}

        for idx, target_url in enumerate(target_urls, start=1):
            fname = Path(urlsplit(target_url).path).name or f"daksh_{idx}.csv"
            if not fname.lower().endswith(".csv"):
                fname = f"{fname}.csv"
            dest_path = raw_dir / fname
            exp_sha = sha_map.get(target_url)

            if dry_run:
                results.append(
                    ResearchFetchResult(
                        source_id="daksh",
                        uri=target_url,
                        dest_path=dest_path,
                        sha256=exp_sha or "",
                        dry_run=True,
                    )
                )
                continue

            if fixture:
                payload = (
                    b"case_type,category,stage\n"
                    b"Sessions Case,Criminal,Evidence\n"
                    b"Civil Suit,Civil,Arguments\n"
                )
                digest = hashlib.sha256(payload).hexdigest()
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                dest_path.write_bytes(payload)
                results.append(
                    ResearchFetchResult(
                        source_id="daksh",
                        uri=target_url,
                        dest_path=dest_path,
                        sha256=digest,
                        byte_count=len(payload),
                    )
                )
                continue

            digest = self.http_fetcher.download_to_file(
                target_url,
                dest_path,
                expected_sha256=exp_sha,
            )
            results.append(
                ResearchFetchResult(
                    source_id="daksh",
                    uri=target_url,
                    dest_path=dest_path,
                    sha256=digest,
                    byte_count=dest_path.stat().st_size,
                )
            )
        return results

    def load_daksh_mappings(self, staged_dir: Path | str) -> list[dict[str, Any]]:
        """Load staged DAKSH case-type and stage CSV rows."""
        raw = _read_research_files(Path(staged_dir))
        out: list[dict[str, Any]] = []
        for row in raw:
            item = dict(row)
            item["source_id"] = "daksh"
            out.append(item)
        return out

    def _fixture_payload_bytes(self, source_id: str) -> bytes:
        if source_id == "justicehub_khoj":
            return json.dumps(
                [
                    {
                        "judge_name": "Hon'ble Justice Vibhu Bakhru",
                        "court_code": "7_26",
                        "court_name": "High Court of Delhi",
                        "designation": "Judge",
                        "appointment_date": "2013-04-17",
                        "retirement_date": "2028-11-01",
                    }
                ]
            ).encode("utf-8")
        if source_id == "ddl_81m":
            return json.dumps(
                [
                    {
                        "case_id": "ddl:mh:2015:1",
                        "cnr": "MHAU020000012015",
                        "state_code": "MH",
                        "court_code": "MH_DIST_01",
                        "court_name": "District and Sessions Court, Pune",
                        "district": "Pune",
                        "title": "State of Maharashtra v. Accused A",
                        "decision_date": "2015-08-12",
                        "year": 2015,
                        "disposal_nature": "Acquitted",
                        "case_type": "Sessions Case",
                        "act": "IPC",
                        "predicted_religion": "STRIPPED",
                        "predicted_caste": "STRIPPED",
                    }
                ]
            ).encode("utf-8")
        return json.dumps(
            [
                {
                    "case_id": "ildc:2020:001",
                    "title": "State of Maharashtra v. Sample ILDC Appellant",
                    "year": 2020,
                    "decision_date": "2020-02-01",
                    "text": "1. ILDC non-commercial academic research annotation.",
                }
            ]
        ).encode("utf-8")

    def load_ddl_district_rows(
        self,
        staged_dir: Path | str,
        *,
        extra_drop_columns: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Load staged DDL 81M District Court rows, stripping ML demographic columns."""
        raw = _read_research_files(Path(staged_dir))
        if not raw:
            return []
        entry = self.get_source_entry("ddl_81m")
        combined_drops = list(entry.drop_columns)
        if extra_drop_columns:
            combined_drops.extend(extra_drop_columns)
        return sanitize_ddl_district_rows(raw, extra_drop_columns=combined_drops)

    def load_ildc_rows(self, staged_dir: Path | str) -> list[dict[str, Any]]:
        """Load staged ILDC Supreme Court research rows with non-commercial provenance."""
        raw = _read_research_files(Path(staged_dir))
        if not raw:
            return []
        entry = self.get_source_entry("ildc")
        normalized: list[dict[str, Any]] = []
        for idx, row in enumerate(raw, start=1):
            item = dict(row)
            case_id = str(item.get("case_id") or f"ildc:{item.get('year') or 2020}:{idx}").strip()
            text = str(item.get("text") or item.get("explanation") or item.get("judgment_text") or "").strip()
            title = str(item.get("title") or item.get("case_name") or case_id).strip()
            if not title:
                continue
            item["case_id"] = case_id
            item["court_code"] = str(item.get("court_code") or "SCI")
            item["court_name"] = str(item.get("court_name") or "Supreme Court of India")
            item["title"] = title
            item["text"] = text
            item["source_id"] = "ildc"
            item["source_url"] = str(item.get("source_url") or entry.uri)
            if item.get("year") is not None:
                item["year"] = safe_int(item["year"])
            normalized.append(item)
        return tag_ildc_research_rows(normalized)

    def load_justicehub_khoj(self, staged_dir: Path | str) -> list[dict[str, Any]]:
        """Load and normalize Justice Hub KHOJ High Court Judges directory (`CC-BY-4.0`, `commercial_safe=True`)."""
        raw = _read_research_files(Path(staged_dir))
        if not raw:
            return []
        entry = self.get_source_entry("justicehub_khoj")
        out: list[dict[str, Any]] = []
        for row in raw:
            raw_name = str(
                row.get("judge_name") or row.get("name") or row.get("judge") or ""
            ).strip()
            canon_name = normalize_judge_name(raw_name)
            if not canon_name:
                continue
            court_code = str(row.get("court_code") or row.get("hc_code") or "").strip().replace("~", "_")
            court_name = str(row.get("court_name") or row.get("high_court") or row.get("court") or "").strip()
            out.append(
                {
                    "judge_name": canon_name,
                    "judge_name_norm": canon_name.lower(),
                    "raw_name": raw_name,
                    "court_code": court_code or None,
                    "court_name": court_name or None,
                    "designation": str(row.get("designation") or "Judge").strip(),
                    "bench": str(row.get("bench") or "").strip() or None,
                    "appointment_date": (
                        str(row.get("appointment_date") or row.get("date_of_appointment") or "").strip() or None
                    ),
                    "retirement_date": (
                        str(row.get("retirement_date") or row.get("date_of_retirement") or "").strip() or None
                    ),
                    "gender": str(row.get("gender") or "").strip() or None,
                    "parent_high_court": str(row.get("parent_high_court") or "").strip() or None,
                    "source_of_recruitment": str(row.get("source_of_recruitment") or "").strip() or None,
                    "elevated_to_sc": bool(row.get("elevated_to_sc", False)),
                    "commercial_safe": True,
                    "license_spdx": "CC-BY-4.0",
                    "terms_status": "attribution_required",
                    "source_id": "justicehub_khoj",
                    "source_url": str(row.get("source_url") or entry.uri),
                }
            )
        return out
