"""Lockfile parser and validator for ``sources.lock.yaml`` with strict license & domain hygiene."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel, Field, model_validator

from ..models import TermsStatus

DATA_DIR = Path(__file__).resolve().parent / "data"
DEFAULT_LOCKFILE_PATH = DATA_DIR / "sources.lock.yaml"
DEFAULT_AMENDMENTS_PATH = DATA_DIR / "amendments_1_106.yaml"
DEFAULT_CONCORDANCE_PATH = DATA_DIR / "criminal_concordance.yaml"
DEFAULT_INVALIDATIONS_PATH = DATA_DIR / "judicial_invalidations.yaml"
DEFAULT_COURTS_PATH = DATA_DIR / "courts_directory.yaml"

AccessMethod = Literal[
    "https_parquet",
    "s3_anonymous",
    "https_archive",
    "https_json",
    "https_pdf",
    "git_release",
]

IngestTier = Literal["daily", "static"]

_ALLOWED_S3_BUCKETS = frozenset(
    {
        "indian-supreme-court-judgments",
        "indian-high-court-judgments",
    }
)

_BANNED_URI_SUBSTRINGS = (
    "indiankanoon.org",
    "indiavotes",
    "sansadsaar",
    "civictech-india",
    "mratanusarkar",
    "ecourts",
    "pymupdf",
    "surya-ocr",
)

_BANNED_LICENSE_PREFIXES = (
    "GPL",
    "AGPL",
    "LGPL",
    "CC-BY-ND",
    "CC-BY-NC-ND",
    "UNKNOWN",
    "PROPRIETARY",
)

_VALID_SPDX_LICENSES = frozenset(
    {
        "CC-BY-4.0",
        "CC0-1.0",
        "Apache-2.0",
        "MIT",
        "BSD-3-Clause",
        "IN-S52-1-q",
        "CC-BY-NC-4.0",
        "CC-BY-NC-SA-4.0",
    }
)

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _is_sha256_digest(value: str) -> bool:
    return bool(_SHA256_RE.fullmatch(value.strip()))


def is_non_commercial_license(license_spdx: str) -> bool:
    """Return True if an SPDX identifier restricts commercial use."""
    upper = license_spdx.strip().upper()
    return "NC" in upper.split("-")


def normalize_vaquill_terms_status(
    raw: str,
    *,
    license_spdx: str = "",
) -> TermsStatus:
    """Map Vaquill ``coverage.yml`` status or canonical string to ``TermsStatus``.

    Hard-rejects ``"red"`` or any unknown posture.
    """
    cleaned = raw.strip().lower()
    if cleaned == "red":
        raise ValueError(
            "Upstream source with terms_status='red' is strictly prohibited by Nyaya license gate."
        )
    if license_spdx and is_non_commercial_license(license_spdx):
        if cleaned in ("green", "amber", "cleared", "attribution_required", "non_commercial_only"):
            return "non_commercial_only"
    mapping: dict[str, TermsStatus] = {
        "green": "cleared",
        "cleared": "cleared",
        "amber": "attribution_required",
        "attribution_required": "attribution_required",
        "non_commercial_only": "non_commercial_only",
        "unknown": "upstream_unknown",
        "upstream_unknown": "upstream_unknown",
    }
    if cleaned not in mapping:
        raise ValueError(
            f"Invalid terms_status {raw!r}; must be one of {sorted(mapping.keys())} (never 'red')."
        )
    return mapping[cleaned]


class SourceEntry(BaseModel):
    """Single verified upstream legal data source entry in ``sources.lock.yaml``."""

    id: str
    name: str
    domain: str
    access_method: AccessMethod
    uri: str
    checksum_manifest: str | None = None
    release_tag: str | None = None
    sha256: str | None = None
    # Immutable upstream revision (e.g. a HuggingFace commit SHA) so fetches
    # never resolve the mutable ``main`` branch.
    revision: str | None = None
    # Per-artifact sha256 pins (artifact filename -> digest). Used by Vaquill
    # packs and single-file research downloads.
    file_sha256: dict[str, str] = Field(default_factory=dict)
    # Out-of-band SHA-256 of a single archive/bundle artifact (e.g. the DDL
    # 81M district-court zip). Record the real digest with an explicit
    # ``--update-pins`` run and verify it before extraction (F26).
    archive_sha256: str | None = None
    # Immutable Archive.org item identifiers (item key -> identifier) for
    # multi-item sources such as the Constituent Assembly Debates (F27).
    archive_item_ids: dict[str, str] = Field(default_factory=dict)
    # ``dataset_id`` / ``github:owner/repo`` -> immutable commit SHA for
    # multi-dataset sources (IL-TUR, NyayaAnumana, OpenNyAI).
    dataset_revisions: dict[str, str] = Field(default_factory=dict)
    # Id of another source whose pins cover this source (e.g. category-specific
    # Vaquill entries covered by the aggregate pack manifest).
    pin_source: str | None = None
    region: str | None = None
    etag_watermark_prefixes: list[str] = Field(default_factory=list)
    license_spdx: str
    commercial_safe: bool | None = None
    terms_status: TermsStatus
    copyright_basis: str
    attribution: str
    target_store: str
    tier: IngestTier = "static"
    update_cadence: str = "static"
    enabled: bool = True
    drop_columns: list[str] = Field(default_factory=list)
    pack_counts: dict[str, int] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _preprocess_terms_and_commercial_safe(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        lic = str(out.get("license_spdx") or "").strip()
        raw_terms = str(out.get("terms_status") or "").strip()
        if raw_terms:
            # Normalize Vaquill green/amber/unknown or validate canonical TermsStatus;
            # raises ValueError on 'red'.
            out["terms_status"] = normalize_vaquill_terms_status(raw_terms, license_spdx=lic)
        is_nc = is_non_commercial_license(lic) or out.get("terms_status") == "non_commercial_only"
        if out.get("commercial_safe") is None:
            out["commercial_safe"] = not is_nc
        return out

    @model_validator(mode="after")
    def _validate_hygiene(self) -> SourceEntry:
        if not self.id.strip():
            raise ValueError("Source id must be non-empty.")
        lic = self.license_spdx.strip()
        if not lic:
            raise ValueError(f"Source {self.id!r} has empty license_spdx.")
        lic_upper = lic.upper()
        for banned_prefix in _BANNED_LICENSE_PREFIXES:
            if lic_upper.startswith(banned_prefix):
                raise ValueError(
                    f"Source {self.id!r} uses banned/copyleft license {self.license_spdx!r}."
                )
        if lic not in _VALID_SPDX_LICENSES:
            raise ValueError(
                f"Source {self.id!r} uses unapproved SPDX license {self.license_spdx!r}."
            )

        if not self.copyright_basis or not self.copyright_basis.strip():
            raise ValueError(
                f"Source {self.id!r} is missing mandatory copyright_basis (e.g. Copyright Act s.52(1)(q))."
            )
        if not self.attribution or not self.attribution.strip():
            raise ValueError(f"Source {self.id!r} is missing mandatory attribution.")

        uri_lower = self.uri.strip().lower()
        for banned in _BANNED_URI_SUBSTRINGS:
            if banned in uri_lower:
                raise ValueError(
                    f"Source {self.id!r} URI {self.uri!r} contains banned upstream {banned!r}."
                )

        if self.archive_sha256 is not None and not _is_sha256_digest(self.archive_sha256):
            raise ValueError(
                f"Source {self.id!r} archive_sha256 {self.archive_sha256!r} is not a "
                "64-char hex SHA-256 digest."
            )

        is_nc = is_non_commercial_license(lic) or self.terms_status == "non_commercial_only"
        if is_nc and self.commercial_safe is True:
            raise ValueError(
                f"Source {self.id!r} has non-commercial license/terms ({lic} / {self.terms_status}) "
                "and cannot set commercial_safe=True."
            )
        if not is_nc and self.commercial_safe is None:
            self.commercial_safe = True
        return self


class Lockfile(BaseModel):
    """Top-level validated ``sources.lock.yaml`` model."""

    schema_version: int = 2
    updated_at: str
    allowed_domains: list[str]
    sources: list[SourceEntry]

    @model_validator(mode="after")
    def _validate_domains_and_uniqueness(self) -> Lockfile:
        if self.schema_version != 2:
            raise ValueError(f"Unsupported lockfile schema_version {self.schema_version}; expected 2.")
        allowed = {d.strip().lower() for d in self.allowed_domains if d.strip()}
        for d in allowed:
            for banned in _BANNED_URI_SUBSTRINGS:
                if banned in d:
                    raise ValueError(f"Banned domain {d!r} cannot appear in allowed_domains.")

        seen_ids: set[str] = set()
        for src in self.sources:
            if src.id in seen_ids:
                raise ValueError(f"Duplicate source id {src.id!r} in lockfile.")
            seen_ids.add(src.id)

            parsed = urlsplit(src.uri)
            if parsed.scheme == "s3":
                bucket = parsed.netloc.strip()
                if bucket not in _ALLOWED_S3_BUCKETS:
                    raise ValueError(
                        f"Source {src.id!r} references non-allowlisted S3 bucket {bucket!r}."
                    )
            elif parsed.scheme == "https":
                host = (parsed.hostname or "").lower()
                if host not in allowed:
                    raise ValueError(
                        f"Source {src.id!r} host {host!r} is not in lockfile allowed_domains."
                    )
            else:
                raise ValueError(
                    f"Source {src.id!r} URI {src.uri!r} must use 'https://' or 's3://' scheme."
                )
        return self

    def get_source(self, source_id: str) -> SourceEntry:
        for src in self.sources:
            if src.id == source_id:
                return src
        raise KeyError(f"Source {source_id!r} not found in lockfile.")

    def is_pinned(self, source_id: str, _seen: frozenset[str] | None = None) -> bool:
        """Return True when ``source_id`` resolves to an out-of-band pin."""
        seen = _seen or frozenset()
        if source_id in seen:
            return False
        src = self.get_source(source_id)
        if (
            src.sha256
            or src.archive_sha256
            or src.file_sha256
            or src.revision
            or src.dataset_revisions
        ):
            return True
        if src.pin_source:
            try:
                return self.is_pinned(src.pin_source, seen | {source_id})
            except KeyError:
                return False
        return False

    def filter_sources(
        self,
        *,
        tier: IngestTier | None = None,
        source_ids: list[str] | None = None,
        commercial_safe_only: bool = False,
        include_disabled: bool = False,
    ) -> list[SourceEntry]:
        out: list[SourceEntry] = []
        id_filter = {s.strip() for s in source_ids} if source_ids else None
        for src in self.sources:
            if not include_disabled and id_filter is None and not src.enabled:
                continue
            if tier is not None and src.tier != tier:
                continue
            if id_filter is not None and src.id not in id_filter and src.domain not in id_filter:
                continue
            if commercial_safe_only and not src.commercial_safe:
                continue
            out.append(src)
        return out


def load_and_validate_lockfile(path: Path | str = DEFAULT_LOCKFILE_PATH) -> Lockfile:
    """Load and validate ``sources.lock.yaml`` from disk."""
    lock_path = Path(path)
    if not lock_path.is_file():
        raise FileNotFoundError(f"Lockfile not found at {lock_path}")
    raw = yaml.safe_load(lock_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Lockfile at {lock_path} must be a YAML mapping.")
    return Lockfile.model_validate(raw)


def source_pins_required() -> bool:
    """Return True when the run must fail closed on any missing source pin.

    Operators and the CI ingest gate set ``NYAYA_REQUIRE_SOURCE_PINS=1`` so an
    unpinned mutable upstream (DDL Dropbox share, Archive.org CAD item, ...)
    cannot be fetched and published silently.
    """
    return os.environ.get("NYAYA_REQUIRE_SOURCE_PINS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def update_source_pins_requested(explicit: bool = False) -> bool:
    """Return True when pins may be (re)recorded from a trusted fetch.

    Pins are only written when the operator passes ``--update-pins`` explicitly
    or sets ``NYAYA_UPDATE_SOURCE_PINS=1``; otherwise a missing pin either fails
    closed (pin-required mode) or fetches unpinned for backward compatibility.
    """
    if explicit:
        return True
    return os.environ.get("NYAYA_UPDATE_SOURCE_PINS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def record_source_pin(
    lockfile_path: Path | str,
    source_id: str,
    *,
    archive_sha256: str | None = None,
    file_sha256: dict[str, str] | None = None,
    archive_item_ids: dict[str, str] | None = None,
) -> bool:
    """Merge freshly observed digests/identifiers into ``sources.lock.yaml``.

    Only called from an explicit ``--update-pins`` path. The file is rewritten
    atomically and re-validated before being replaced. Returns ``True`` when the
    lockfile changed.
    """
    lock_path = Path(lockfile_path)
    if not lock_path.is_file():
        return False
    raw = yaml.safe_load(lock_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return False
    sources = raw.get("sources")
    if not isinstance(sources, list):
        return False
    target: dict[str, Any] | None = None
    for item in sources:
        if isinstance(item, dict) and item.get("id") == source_id:
            target = item
            break
    if target is None:
        return False

    changed = False
    if archive_sha256:
        digest = archive_sha256.strip().lower()
        if not _is_sha256_digest(digest):
            raise ValueError(f"Refusing to record invalid archive_sha256 {archive_sha256!r}.")
        if target.get("archive_sha256") != digest:
            target["archive_sha256"] = digest
            changed = True
    if file_sha256:
        existing = target.get("file_sha256")
        merged = dict(existing) if isinstance(existing, dict) else {}
        for name, digest in file_sha256.items():
            clean = str(digest).strip().lower()
            if not _is_sha256_digest(clean):
                raise ValueError(f"Refusing to record invalid sha256 for {name!r}.")
            if merged.get(name) != clean:
                merged[name] = clean
                changed = True
        target["file_sha256"] = merged
    if archive_item_ids:
        existing_items = target.get("archive_item_ids")
        merged_items = dict(existing_items) if isinstance(existing_items, dict) else {}
        for key, item_id in archive_item_ids.items():
            if merged_items.get(key) != item_id:
                merged_items[key] = item_id
                changed = True
        target["archive_item_ids"] = merged_items

    if not changed:
        return False
    # Re-validate the whole lockfile before writing so a bad edit never lands.
    Lockfile.model_validate(raw)
    tmp_path = lock_path.with_suffix(lock_path.suffix + ".tmp")
    try:
        tmp_path.write_text(
            yaml.safe_dump(raw, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        tmp_path.replace(lock_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return True
