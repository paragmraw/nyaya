"""Parquet/corpus manifest loader, SHA-256 verifier, and partition pruner."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, Field

from ..citations import canonicalize_court, normalize_jurisdiction
from ..exceptions import CommercialLicenseBlocked, InvalidFilter, StorageUnavailable
from ..limits import MAX_COURT_FILTERS, MAX_COURT_ITEM_LENGTH
from ..models import TermsStatus

# Hard ceiling on partitions returned for one request. Storage callers may ask
# for fewer, never more: this bounds attacker-supplied court lists that would
# otherwise force a scan of every High Court / district partition.
MAX_RESOLVED_PARTITIONS = 25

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
REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
MAX_SAFE_REDIRECTS = 6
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


def validate_https_url(url: str, *, context: str = "download") -> None:
    """Validate that ``url`` is HTTPS, has no userinfo, and targets a public host."""
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Blocked non-HTTPS {context} URL {url!r}")
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError(f"Invalid {context} URL {url!r}")
    host = parsed.hostname.strip().lower()
    if host in _BLOCKED_REDIRECT_HOSTS or host.endswith((".local", ".internal")):
        raise ValueError(f"Blocked private/local {context} host {host!r}")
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
            raise ValueError(f"Blocked non-public IP {context} host {host!r}")
    except ValueError as exc:
        if "Blocked non-public IP" in str(exc):
            raise


def validate_redirect_target(
    source_url: str,
    target_url: str,
    *,
    context: str = "manifest",
) -> None:
    """Validate that a redirect target is HTTPS, public, and on a trusted host."""
    validate_https_url(target_url, context=f"{context} redirect")
    src_host = (urlsplit(source_url).hostname or "").strip().lower()
    tgt_host = (urlsplit(target_url).hostname or "").strip().lower()
    if not _is_trusted_redirect_host(src_host, tgt_host):
        raise ValueError(f"Blocked untrusted {context} redirect host {tgt_host!r}")


def safe_get_json(
    client: httpx.Client,
    url: str,
    *,
    max_redirects: int = MAX_SAFE_REDIRECTS,
    context: str = "manifest",
) -> Any:
    """GET JSON from ``url`` with ``follow_redirects=False`` and SSRF-safe redirect checks."""
    current_url = str(url)
    validate_https_url(current_url, context=context)
    for _ in range(max_redirects):
        resp = client.get(current_url, follow_redirects=False)
        if resp.status_code in REDIRECT_STATUS_CODES:
            location = resp.headers.get("Location") or resp.headers.get("location")
            if not location:
                raise ValueError(f"Redirect {resp.status_code} missing Location header")
            next_url = urljoin(current_url, location)
            validate_redirect_target(current_url, next_url, context=context)
            current_url = next_url
            continue
        resp.raise_for_status()
        return resp.json()
    raise ValueError(f"Too many redirects while fetching {context}")


@contextmanager
def safe_stream_get(
    client: httpx.Client,
    url: str,
    *,
    max_redirects: int = MAX_SAFE_REDIRECTS,
    context: str = "download",
) -> Iterator[httpx.Response]:
    """Stream-GET ``url`` with ``follow_redirects=False`` and SSRF-safe redirect checks."""
    current_url = str(url)
    validate_https_url(current_url, context=context)
    for _ in range(max_redirects):
        with client.stream("GET", current_url, follow_redirects=False) as resp:
            if resp.status_code in REDIRECT_STATUS_CODES:
                location = resp.headers.get("Location") or resp.headers.get("location")
                if not location:
                    raise ValueError(f"Redirect {resp.status_code} missing Location header")
                next_url = urljoin(current_url, location)
                validate_redirect_target(current_url, next_url, context=context)
                current_url = next_url
                continue
            resp.raise_for_status()
            yield resp
            return
    raise ValueError(f"Too many redirects while fetching {context}")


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
        validate_https_url(current_url, context="manifest")
        data: Any = None
        for _ in range(MAX_SAFE_REDIRECTS):
            resp = httpx.get(current_url, timeout=timeout_s, follow_redirects=False)
            if resp.status_code in REDIRECT_STATUS_CODES:
                location = resp.headers.get("Location") or resp.headers.get("location")
                if not location:
                    raise ValueError(f"Redirect {resp.status_code} missing Location header")
                next_url = urljoin(current_url, location)
                validate_redirect_target(current_url, next_url, context="manifest")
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


def _court_filter_keys(requested: str | list[str] | None) -> set[tuple[str, str]] | None:
    """Canonicalize every requested court exactly once into a lookup set.

    Returns ``None`` when no court filter was supplied, otherwise a set of
    ``(kind, value)`` pairs where kind is either ``"norm"`` (whitespace/lower
    normal form) or ``"canon"`` (canonical court code). Validation happens at
    the storage boundary so direct callers cannot bypass the model-layer caps.
    """
    if requested is None:
        return None
    items = [requested] if isinstance(requested, str) else list(requested)
    if len(items) > MAX_COURT_FILTERS:
        raise InvalidFilter(
            f"court accepts at most {MAX_COURT_FILTERS} values; got {len(items)}.",
            kind="court",
            hint=f"Use at most {MAX_COURT_FILTERS} court values.",
        )
    keys: set[tuple[str, str]] = set()
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        if len(text) > MAX_COURT_ITEM_LENGTH:
            raise InvalidFilter(
                f"court value too long ({len(text)} chars); maximum is {MAX_COURT_ITEM_LENGTH}.",
                kind="court",
                hint=f"Shorten each court value to at most {MAX_COURT_ITEM_LENGTH} characters.",
            )
        keys.add(("norm", text.lower()))
        canon = (canonicalize_court(text) or "").lower()
        if canon:
            keys.add(("canon", canon))
    return keys


def _match_court(part_court: str | None, court_keys: set[tuple[str, str]] | None) -> bool:
    """O(1) partition match against pre-canonicalized requested courts."""
    if court_keys is None:
        return True
    if not part_court:
        return False
    p_norm = part_court.strip().lower()
    if ("norm", p_norm) in court_keys:
        return True
    p_canon = (canonicalize_court(part_court) or "").lower()
    return bool(p_canon) and ("canon", p_canon) in court_keys


def _limit_resolved_partitions(
    matched: list[tuple[PartitionEntry, str]],
    max_partitions: int,
) -> list[str]:
    """Return at most ``max_partitions`` URIs, round-robin across court/state groups."""
    if len(matched) <= max_partitions:
        return [uri for _, uri in matched]
    grouped: dict[str, list[tuple[int, str]]] = {}
    order: list[str] = []
    for part, uri in matched:
        key = (
            part.court_code
            or part.state_code
            or part.forum_code
            or part.regulator_code
            or ""
        ).strip().lower() or uri
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append((int(part.year_max or part.year_min or 0), uri))
    for items in grouped.values():
        items.sort(key=lambda pair: pair[0], reverse=True)
    selected: list[str] = []
    idx = 0
    while len(selected) < max_partitions:
        progressed = False
        for key in order:
            items = grouped[key]
            if idx < len(items):
                selected.append(items[idx][1])
                progressed = True
                if len(selected) >= max_partitions:
                    break
        if not progressed:
            break
        idx += 1
    return selected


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
    max_partitions: int = MAX_RESOLVED_PARTITIONS,
) -> list[str]:
    """Prune partitions in Python and return concrete local/S3/HTTPS URIs.

    The result is capped at ``max_partitions`` (never above
    ``MAX_RESOLVED_PARTITIONS``). A huge attacker-supplied ``court`` list is
    rejected up front rather than expanded once per partition.
    """
    ds = manifest.datasets.get(dataset)
    if ds is None:
        return []
    if commercial_safe_only and not ds.commercial_safe:
        raise CommercialLicenseBlocked(
            f"Dataset {dataset!r} ({ds.license_spdx}) is non-commercial only and blocked when commercial_safe_only=True.",
            license_spdx=ds.license_spdx,
            hint="Disable commercial_safe_only for academic/non-commercial research.",
        )

    cap = max(1, min(int(max_partitions), MAX_RESOLVED_PARTITIONS))
    court_keys = _court_filter_keys(court)
    norm_state = normalize_jurisdiction(state)
    matched: list[tuple[PartitionEntry, str]] = []
    for part in ds.partitions:
        if court_keys is not None and not _match_court(part.court_code or part.court_name, court_keys):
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
                    matched.append((part, str(local_path)))
                    continue
                stripped_key = _RELEASE_PREFIX_RE.sub("", clean_key)
                if stripped_key != clean_key and "\\" not in stripped_key and ".." not in Path(stripped_key).parts:
                    stripped_path = base_dir / stripped_key
                    if stripped_path.is_file():
                        matched.append((part, str(stripped_path)))
                        continue
        if s3_bucket and not offline_only:
            matched.append((part, f"s3://{s3_bucket}/{part.s3_key}"))
        elif part.public_url and not offline_only:
            matched.append((part, part.public_url))

    return _limit_resolved_partitions(matched, cap)
