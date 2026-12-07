"""Parquet/corpus manifest loader, SHA-256 verifier, and partition pruner."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, Field

from ..citations import canonicalize_court, normalize_jurisdiction
from ..exceptions import CommercialLicenseBlocked, StorageUnavailable
from ..models import TermsStatus

_TRUSTED_REDIRECT_SUFFIXES: tuple[str, ...] = (
    "github.com",
    "githubusercontent.com",
    "huggingface.co",
    "hf.co",
    "storageapi.dev",
    "r2.cloudflarestorage.com",
    "amazonaws.com",
    "cloudfront.net",
    "fastly.net",
    "jsdelivr.net",
)
_BLOCKED_REDIRECT_HOSTS: frozenset[str] = frozenset(
    {"localhost", "metadata.google.internal", "169.254.169.254"}
)
_RELEASE_PREFIX_RE = re.compile(r"^releases/[^/]+/")


class PartitionEntry(BaseModel):
    court_code: str | None = None
    court_name: str | None = None
    state_code: str | None = None
    forum_code: str | None = None
    regulator_code: str | None = None
    year_min: int | None = None
    year_max: int | None = None
    rows: int = 0
    s3_key: str
    public_url: str | None = None
    bytes: int = 0
    sha256: str = ""


class DatasetManifest(BaseModel):
    license_spdx: str
    commercial_safe: bool = True
    terms_status: TermsStatus = "cleared"
    row_count: int = 0
    partitions: list[PartitionEntry] = Field(default_factory=list)


class CorpusManifest(BaseModel):
    schema_version: str = "2.0"
    generated_at: str = ""
    release_tag: str | None = None
    lancedb_prefix: str | None = None
    lancedb_tables: dict[str, str] = Field(default_factory=dict)
    core_sqlite: dict[str, Any] | None = None
    datasets: dict[str, DatasetManifest] = Field(default_factory=dict)


def verify_partition_sha256(
    path: Path,
    expected_sha256: str,
    *,
    allow_empty: bool = False,
) -> bool:
    """Verify SHA-256 checksum of a downloaded local partition file."""
    cleaned = expected_sha256.strip().lower()
    if not cleaned:
        return bool(allow_empty)
    if not path.is_file():
        return False
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower() == cleaned


def _is_trusted_redirect_host(source_host: str, target_host: str) -> bool:
    src = source_host.strip().lower().removeprefix("www.")
    tgt = target_host.strip().lower()
    tgt_bare = tgt.removeprefix("www.")
    if tgt_bare == src:
        return True
    return any(tgt == sfx or tgt.endswith(f".{sfx}") for sfx in _TRUSTED_REDIRECT_SUFFIXES)


def _validate_manifest_redirect_target(source_url: str, target_url: str) -> None:
    src_parsed = urlsplit(source_url)
    tgt_parsed = urlsplit(target_url)
    if tgt_parsed.scheme.lower() != "https":
        raise ValueError(f"Blocked non-HTTPS manifest redirect to {target_url!r}")
    if not tgt_parsed.hostname or tgt_parsed.username is not None or tgt_parsed.password is not None:
        raise ValueError(f"Invalid manifest redirect URL {target_url!r}")
    host = tgt_parsed.hostname.strip().lower()
    if host in _BLOCKED_REDIRECT_HOSTS or host.endswith((".local", ".internal")):
        raise ValueError(f"Blocked private/local manifest redirect host {host!r}")
    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise ValueError(f"Blocked non-public IP redirect host {host!r}")
    except ValueError as exc:
        if "Blocked non-public IP" in str(exc):
            raise
    src_host = (src_parsed.hostname or "").strip().lower()
    if not _is_trusted_redirect_host(src_host, host):
        raise ValueError(f"Blocked untrusted manifest redirect host {host!r}")


def load_manifest(
    source: Path | str,
    *,
    offline_only: bool = False,
    timeout_s: float = 5.0,
) -> CorpusManifest:
    """Load and validate ``manifest.json`` from a local path or HTTPS URL."""
    if isinstance(source, Path) or not str(source).startswith(("http://", "https://")):
        path = Path(source)
        if not path.is_file():
            raise StorageUnavailable(
                f"Manifest file not found at {path}",
                degraded_capabilities=["parquet_cold"],
            )
        raw = path.read_text(encoding="utf-8")
        return CorpusManifest.model_validate(json.loads(raw))

    if offline_only:
        raise StorageUnavailable(
            "Remote manifest fetch blocked in offline_only mode",
            degraded_capabilities=["parquet_cold"],
        )
    try:
        current_url = str(source)
        data: Any = None
        for _ in range(6):
            resp = httpx.get(current_url, timeout=timeout_s, follow_redirects=False)
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location") or resp.headers.get("location")
                if not location:
                    raise ValueError(f"Redirect {resp.status_code} missing Location header")
                next_url = urljoin(current_url, location)
                _validate_manifest_redirect_target(current_url, next_url)
                current_url = next_url
                continue
            resp.raise_for_status()
            data = resp.json()
            break
        else:
            raise ValueError("Too many redirects while fetching manifest")
    except Exception as exc:
        raise StorageUnavailable(
            f"Failed to fetch manifest from {source}: {exc}",
            degraded_capabilities=["parquet_cold"],
        ) from exc
    return CorpusManifest.model_validate(data)


def _match_court(part_court: str | None, requested: str | list[str] | None) -> bool:
    if requested is None:
        return True
    if not part_court:
        return False
    req_list = [requested] if isinstance(requested, str) else list(requested)
    p_norm = part_court.strip().lower()
    p_canon = (canonicalize_court(part_court) or "").lower()
    for r in req_list:
        r_norm = r.strip().lower()
        r_canon = (canonicalize_court(r) or "").lower()
        if r_norm == p_norm or (r_canon and r_canon == p_canon):
            return True
    return False


def resolve_partitions(
    manifest: CorpusManifest,
    dataset: str,
    *,
    court: str | list[str] | None = None,
    state: str | None = None,
    forum: str | None = None,
    regulator: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    commercial_safe_only: bool = False,
    base_dir: Path | None = None,
    s3_bucket: str | None = None,
    offline_only: bool = False,
) -> list[str]:
    """Prune partitions in Python and return concrete local/S3/HTTPS URIs."""
    ds = manifest.datasets.get(dataset)
    if ds is None:
        return []
    if commercial_safe_only and not ds.commercial_safe:
        raise CommercialLicenseBlocked(
            f"Dataset {dataset!r} ({ds.license_spdx}) is non-commercial only and blocked when commercial_safe_only=True.",
            license_spdx=ds.license_spdx,
            hint="Disable commercial_safe_only for academic/non-commercial research.",
        )

    norm_state = normalize_jurisdiction(state)
    uris: list[str] = []
    for part in ds.partitions:
        if court is not None and not _match_court(part.court_code or part.court_name, court):
            continue
        if norm_state is not None and (part.state_code or "").lower() != norm_state.lower():
            continue
        if forum is not None and (part.forum_code or "").lower() != forum.strip().lower():
            continue
        if regulator is not None and (part.regulator_code or "").lower() != regulator.strip().lower():
            continue
        if year_from is not None and part.year_max is not None and part.year_max < year_from:
            continue
        if year_to is not None and part.year_min is not None and part.year_min > year_to:
            continue

        if base_dir is not None:
            clean_key = part.s3_key.lstrip("/")
            if "\\" not in clean_key and not Path(clean_key).is_absolute() and ".." not in Path(clean_key).parts:
                local_path = base_dir / clean_key
                if local_path.is_file():
                    uris.append(str(local_path))
                    continue
                stripped_key = _RELEASE_PREFIX_RE.sub("", clean_key)
                if stripped_key != clean_key and "\\" not in stripped_key and ".." not in Path(stripped_key).parts:
                    stripped_path = base_dir / stripped_key
                    if stripped_path.is_file():
                        uris.append(str(stripped_path))
                        continue
        if s3_bucket and not offline_only:
            uris.append(f"s3://{s3_bucket}/{part.s3_key}")
        elif part.public_url and not offline_only:
            uris.append(part.public_url)

    return uris
