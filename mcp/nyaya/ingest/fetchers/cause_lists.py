"""Automated CAPTCHA-free daily cause-list portal fetcher and Railway Bucket sync.

Audits ``robots.txt`` per host, fetches daily cause lists from 7 official Indian
judicial portals with per-portal fault isolation, parses HTML tables and
``pypdfium2`` PDFs, writes normalized JSONL to ``work_dir/raw/cause_lists/``,
and publishes snapshots atomically to Railway Storage Bucket (Tigris S3) while
refusing to overwrite ``current/cause_lists.jsonl`` on zero-entry days.
"""

from __future__ import annotations

import json
import logging
import random
import re
import socket
import ssl
import time
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date as Date
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from ...limits import MAX_URL_LENGTH
from ...models import CauseListEntry
from ...sanitize import normalize_identifier, normalize_metadata_text
from ..extract.pdf import PdfExtractionError, extract_pdf_bytes
from ..lockfile import _BANNED_URI_SUBSTRINGS
from ..publish import Boto3BucketUploadClient, UploadClient

log = logging.getLogger("nyaya.ingest.cause_lists")

DEFAULT_USER_AGENT = "NyayaMCP-CauseListBot/2.1 (+https://github.com/paragmraw/nyaya)"
MAX_PORTAL_PDF_BYTES = 50 * 1024 * 1024
# HTML/JSON feeds are parsed eagerly into pydantic objects, so they get a much
# smaller body cap than PDFs (F16). The cap is enforced *before* parsing.
MAX_PORTAL_FEED_BYTES = 8 * 1024 * 1024
# Hard ceiling on CauseListEntry objects materialized from one feed/portal.
MAX_PORTAL_FEED_ENTRIES = 5000
# Per-entry advocate list cap (per-field lengths are capped separately).
MAX_PORTAL_FEED_ADVOCATES = 32
# Field-name -> maximum accepted length before pydantic object construction.
_FEED_FIELD_LIMITS: dict[str, int] = {
    "court": 64,
    "cause_list_date": 32,
    "date": 32,
    "bench": 512,
    "judge": 512,
    "item_number": 64,
    "item_no": 64,
    "sr_no": 64,
    "case_number": 128,
    "cnr": 64,
    "parties": 2000,
    "purpose": 512,
    "source_url": 2048,
}
_FEED_ITEM_KEYS = ("entries", "results", "data", "cause_list", "items")
# Upper bound for a ``robots.txt`` body, including any transparent decompression
# performed by httpx. Keeps an allowlisted portal from exhausting runner memory.
MAX_ROBOTS_BYTES = 512 * 1024
# An upstream-supplied ``Retry-After`` must never stall the whole refresh.
MAX_RETRY_SLEEP_S = 10.0
# Per-portal and whole-run wall-clock budgets (the refresh job itself times out
# after 30 minutes; leave headroom for writing/publishing).
DEFAULT_PORTAL_BUDGET_S = 300.0
DEFAULT_RUN_BUDGET_S = 1500.0


class _PortalBudgetExceeded(RuntimeError):
    """Raised when a single portal exceeds its wall-clock fetch budget."""


def _scrub_surrogates(value: Any) -> Any:
    """Return ``value`` with lone UTF-16 surrogates replaced by U+FFFD.

    ``json.loads`` turns ``"\\ud800"`` into a lone surrogate, which cannot be
    encoded to UTF-8 and would otherwise abort the whole JSONL write.
    """
    if isinstance(value, str):
        if not any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            return value
        return "".join(
            "�" if 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in value
        )
    if isinstance(value, list):
        return [_scrub_surrogates(item) for item in value]
    if isinstance(value, dict):
        return {key: _scrub_surrogates(item) for key, item in value.items()}
    return value


def _cap_feed_item(item: Mapping[str, Any]) -> dict[str, Any]:
    """Copy one untrusted feed row with per-field length caps applied.

    Runs before ``CauseListEntry`` construction so a single row cannot allocate
    multi-megabyte strings from an 8 MiB body (F16).
    """
    capped: dict[str, Any] = dict(item)
    for field_name, limit in _FEED_FIELD_LIMITS.items():
        if field_name not in capped or capped[field_name] is None:
            continue
        capped[field_name] = str(capped[field_name])[:limit]
    advocates = capped.get("advocates")
    if advocates is None:
        advocates = capped.get("counsel")
    if isinstance(advocates, (list, tuple)):
        capped["advocates"] = [str(a)[:256] for a in list(advocates)[:MAX_PORTAL_FEED_ADVOCATES]]
    elif isinstance(advocates, str):
        capped["advocates"] = advocates[:4096]
    return capped


def _truncate_html_rows(text: str, max_entries: int) -> str:
    """Cut an HTML feed after ``max_entries`` data rows so the table parser
    never materializes more rows than the entry cap (F16)."""
    # One extra <tr> is the header row.
    allowed_rows = max_entries + 1
    for idx, match in enumerate(re.finditer(r"<tr\b", text, re.IGNORECASE), start=1):
        if idx > allowed_rows:
            return text[: match.start()]
    return text


def _truncate_jsonl(text: str, max_entries: int) -> str:
    """Keep only the first ``max_entries`` non-empty JSONL lines."""
    kept: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if len(kept) >= max_entries:
            break
        kept.append(line)
    return "\n".join(kept)


def _bound_feed_payload(
    payload: Any,
    *,
    max_entries: int,
    max_bytes: int,
) -> Any:
    """Bound an untrusted HTML/JSON/JSONL feed before it reaches the parser.

    Enforces the body-size cap before any parse, truncates JSON arrays and HTML
    tables to ``max_entries``, and caps per-field lengths. Returns a payload in
    a shape ``parse_cause_list_feed`` accepts.
    """
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", errors="replace")

    if isinstance(payload, Sequence) and not isinstance(payload, str):
        return [
            _cap_feed_item(item)
            for item in list(payload)[:max_entries]
            if isinstance(item, Mapping)
        ]

    if isinstance(payload, Mapping):
        out: dict[str, Any] = dict(payload)
        found_list = False
        for key in _FEED_ITEM_KEYS:
            value = out.get(key)
            if isinstance(value, list):
                found_list = True
                out[key] = [
                    _cap_feed_item(item)
                    for item in value[:max_entries]
                    if isinstance(item, Mapping)
                ]
        # Truncate every list-valued feed key, not just the first: an empty
        # first key must not leave a later huge list untouched.
        return out if found_list else _cap_feed_item(out)

    if not isinstance(payload, str):
        return payload

    # Body-size cap must happen before json.loads / HTML parser allocation.
    if len(payload.encode("utf-8", errors="replace")) > max_bytes:
        raise ValueError(
            f"Cause-list feed body exceeded {max_bytes} bytes; refusing to parse."
        )

    stripped = payload.lstrip()
    if stripped.startswith(("[", "{")):
        try:
            loaded = json.loads(payload)
        except json.JSONDecodeError:
            return _truncate_jsonl(payload, max_entries)
        if isinstance(loaded, list):
            return [
                _cap_feed_item(item)
                for item in loaded[:max_entries]
                if isinstance(item, Mapping)
            ]
        if isinstance(loaded, Mapping):
            out = dict(loaded)
            found_list = False
            for key in _FEED_ITEM_KEYS:
                value = out.get(key)
                if isinstance(value, list):
                    found_list = True
                    out[key] = [
                        _cap_feed_item(item)
                        for item in value[:max_entries]
                        if isinstance(item, Mapping)
                    ]
            return out if found_list else _cap_feed_item(out)
        return []

    return _truncate_html_rows(payload, max_entries)


def _bound_feed_entries(
    entries: Sequence[CauseListEntry],
    *,
    max_entries: int,
) -> list[CauseListEntry]:
    """Defense-in-depth: cap entry count and field lengths after parsing."""
    bounded: list[CauseListEntry] = []
    for entry in list(entries)[:max_entries]:
        advocates = [
            normalize_metadata_text(adv, max_chars=256)
            for adv in list(entry.advocates)[:MAX_PORTAL_FEED_ADVOCATES]
            if str(adv).strip()
        ]
        bounded.append(
            entry.model_copy(
                update={
                    "court": normalize_metadata_text(entry.court, max_chars=64),
                    "cause_list_date": normalize_identifier(
                        entry.cause_list_date, max_chars=32
                    ),
                    "bench": (
                        normalize_metadata_text(entry.bench, max_chars=512)
                        if entry.bench is not None
                        else None
                    ),
                    "judge": (
                        normalize_metadata_text(entry.judge, max_chars=512)
                        if entry.judge is not None
                        else None
                    ),
                    "item_number": (
                        normalize_identifier(entry.item_number, max_chars=64)
                        if entry.item_number is not None
                        else None
                    ),
                    "case_number": (
                        normalize_identifier(entry.case_number, max_chars=128)
                        if entry.case_number is not None
                        else None
                    ),
                    "cnr": (
                        normalize_identifier(entry.cnr, max_chars=64)
                        if entry.cnr is not None
                        else None
                    ),
                    "parties": (
                        normalize_metadata_text(entry.parties, max_chars=2000)
                        if entry.parties is not None
                        else None
                    ),
                    "advocates": advocates,
                    "purpose": (
                        normalize_metadata_text(entry.purpose, max_chars=512)
                        if entry.purpose is not None
                        else None
                    ),
                    "source_url": normalize_metadata_text(
                        entry.source_url, max_chars=2048
                    ),
                }
            )
        )
    return bounded


@dataclass(frozen=True)
class CauseListPortalSpec:
    """Official CAPTCHA-free daily cause-list portal specification."""

    court: str
    name: str
    url: str
    default_bench: str | None = None


CAUSE_LIST_PORTALS: tuple[CauseListPortalSpec, ...] = (
    CauseListPortalSpec(
        court="SC",
        name="Supreme Court of India",
        url="https://www.sci.gov.in/cause-list/",
    ),
    CauseListPortalSpec(
        court="KAR",
        name="High Court of Karnataka",
        url="https://judiciary.karnataka.gov.in/entire_causelist.php",
    ),
    CauseListPortalSpec(
        court="DHC",
        name="High Court of Delhi",
        url="https://delhihighcourt.nic.in/web/cause-lists/cause-list",
    ),
    CauseListPortalSpec(
        court="BHC",
        name="High Court of Bombay",
        url="https://bombayhighcourt.gov.in/causelist.php",
    ),
    CauseListPortalSpec(
        court="NCLAT",
        name="National Company Law Appellate Tribunal",
        url="https://nclat.nic.in/cause-list",
    ),
    CauseListPortalSpec(
        court="NCLT",
        name="National Company Law Tribunal",
        url="https://nclt.gov.in/all-cause-list",
    ),
    CauseListPortalSpec(
        court="NGT",
        name="National Green Tribunal",
        url="https://www.greentribunal.gov.in/",
    ),
)

_ALLOWED_PORTAL_HOSTS: frozenset[str] = frozenset(
    {
        "www.sci.gov.in",
        "sci.gov.in",
        "judiciary.karnataka.gov.in",
        "delhihighcourt.nic.in",
        "bombayhighcourt.gov.in",
        "nclat.nic.in",
        "efiling.nclat.gov.in",
        "nclt.gov.in",
        "www.greentribunal.gov.in",
        "greentribunal.gov.in",
        "cdnbbsr.s3waas.gov.in",
    }
)


@dataclass
class CauseListSyncSummary:
    """Result summary of syncing daily cause lists across official portals."""

    total_entries: int
    by_forum: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    output_path: Path = Path("raw/cause_lists/cause_lists.jsonl")
    robots_audited: dict[str, str] = field(default_factory=dict)


@dataclass
class CauseListPublishResult:
    """Summary of uploading daily cause-list JSONL to Railway Bucket."""

    published: bool
    total_entries: int
    uploaded_keys: list[str] = field(default_factory=list)
    skipped_reason: str | None = None
    dry_run: bool = False


class _AnchorLinkParser(HTMLParser):
    """Minimal HTML anchor parser extracting ``<a href="...">`` links and text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_a = False
        self._href: str | None = None
        self._text: list[str] = []
        self.links: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            self._in_a = True
            self._text = []
            self._href = None
            for k, v in attrs:
                if k.lower() == "href" and v:
                    self._href = v.strip()

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._in_a:
            if self._href:
                label = " ".join("".join(self._text).split())
                self.links.append((self._href, label))
            self._in_a = False
            self._href = None

    def handle_data(self, data: str) -> None:
        if self._in_a:
            self._text.append(data)


class _DisallowAllRobots:
    """Sentinel robots policy when a host explicitly blocks bot access (401/403)."""

    def can_fetch(self, user_agent: str, url: str) -> bool:
        _ = (user_agent, url)
        return False


def _is_same_site_or_allowed(initial_host: str, candidate_host: str) -> bool:
    if not candidate_host:
        return False
    ch = candidate_host.lower()
    ih = initial_host.lower()
    return (
        ch == ih
        or ch == f"www.{ih}"
        or ih == f"www.{ch}"
        or ch in _ALLOWED_PORTAL_HOSTS
    )


def _validate_portal_url(url: str, *, initial_host: str | None = None) -> str:
    clean = (url or "").strip()
    if not clean:
        raise ValueError("Cause-list URL is empty.")
    if len(clean) > MAX_URL_LENGTH:
        raise ValueError(
            f"Cause-list URL too long ({len(clean)} chars; max {MAX_URL_LENGTH})."
        )
    if any(
        ord(ch) < 0x21 or ord(ch) == 0x7F or 0xD800 <= ord(ch) <= 0xDFFF
        for ch in clean
    ):
        raise ValueError(f"Cause-list URL {clean!r} contains non-printable characters.")
    lower = clean.lower()
    for banned in _BANNED_URI_SUBSTRINGS:
        if banned in lower:
            raise ValueError(f"Cause-list URL {clean!r} contains banned upstream {banned!r}.")
    try:
        parsed = urlsplit(clean)
        # Accessing ``port`` validates non-numeric / out-of-range ports, which
        # would otherwise surface later as httpx.InvalidURL inside the client.
        parsed.port
        host = parsed.hostname
    except ValueError as exc:
        raise ValueError(f"Cause-list URL {clean!r} has an invalid host/port: {exc}") from exc
    if parsed.scheme.lower() != "https" or not host:
        raise ValueError(f"Cause-list URL {clean!r} must use HTTPS with a valid host.")
    if parsed.username or parsed.password:
        raise ValueError(f"Cause-list URL {clean!r} must not contain userinfo.")
    host = host.lower()
    if len(host) > 253 or any(len(label) > 63 for label in host.split(".")):
        raise ValueError(f"Cause-list URL {clean!r} has an invalid host name.")
    if initial_host is not None and not _is_same_site_or_allowed(initial_host, host):
        raise ValueError(
            f"Cross-domain cause-list redirect/link blocked: {initial_host!r} -> {host!r}"
        )
    if initial_host is None and host not in _ALLOWED_PORTAL_HOSTS:
        raise ValueError(f"Cause-list host {host!r} is not an allowlisted official portal.")
    return clean


def _extract_pdf_links(html: str, base_url: str, *, max_links: int = 15) -> list[str]:
    parser = _AnchorLinkParser()
    parser.feed(html)
    base_host = (urlsplit(base_url).hostname or "").lower()
    seen: set[str] = set()
    prioritized: list[str] = []
    other_pdfs: list[str] = []

    for href, label in parser.links:
        if href.startswith(("javascript:", "mailto:", "#")):
            continue
        abs_url = urljoin(base_url, href)
        try:
            _validate_portal_url(abs_url, initial_host=base_host)
        except ValueError:
            continue
        parsed = urlsplit(abs_url)
        path_lower = parsed.path.lower()
        if not (path_lower.endswith(".pdf") or ".pdf" in path_lower):
            continue
        if abs_url in seen:
            continue
        seen.add(abs_url)
        hint_text = f"{path_lower} {label.lower()}"
        if any(
            kw in hint_text
            for kw in ("consolidation", "consolidated", "cause", "daily", "list", "/sites/default/files/")
        ):
            prioritized.append(abs_url)
        else:
            other_pdfs.append(abs_url)

    return (prioritized + other_pdfs)[:max_links]


_ISO_DATE_RE = re.compile(r"\b((?:19|20)\d{2})[-/](\d{1,2})[-/](\d{1,2})\b")
_DMY_DATE_RE = re.compile(r"\b(\d{1,2})[-/.](\d{1,2})[-/.]((?:19|20)\d{2})\b")
_TEXT_DATE_RE = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+"
    r"(January|February|March|April|May|June|July|August|September|October|November|December)"
    r",?\s+((?:19|20)\d{2})\b",
    re.IGNORECASE,
)
_MONTH_MAP: dict[str, int] = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}

_BENCH_HEADER_RE = re.compile(
    r"(?i)^(?:COURT\s+(?:HALL\s+)?(?:NO\.?|ROOM)\s*[:.-]?\s*.+|"
    r"BENCH\s*[:.-]\s*.+|"
    r"(?:PRINCIPAL|BENGALURU|DHARWAD|KALABURAGI|CHENNAI|MUMBAI|NAGPUR|AURANGABAD|GOA)\s+BENCH.*)$"
)
_JUDGE_HEADER_RE = re.compile(
    r"(?i)^(?:(?:BEFORE|CORAM)\s*[:.-]\s*.+|HON['’]?BLE\s+(?:MR\.|MS\.|SMT\.|DR\.|THE\s+)?(?:CHIEF\s+)?JUSTICE.+)$"
)
_PARTIES_SPLIT_RE = re.compile(r"\s+(?:v\.|vs\.?|versus)\s+", re.IGNORECASE)
_CASE_NUMBER_RE = re.compile(
    r"\b(?:W\.?P\.?(?:\([A-Za-z.]+\))?|SLP(?:\([A-Za-z.]+\))?|C\.?A\.?|"
    r"CRL\.?[AP]\.?|CRL\.?M\.?C\.?|FAO(?:\([A-Z]+\))?|RSA|RFA|CMP|CP(?:\([A-Z]+\))?|"
    r"Comp\.?\s*App\.?(?:\s*\([A-Za-z]+\)){0,3}|O\.?A\.?|M\.?A\.?|I\.?A\.?|E\.?A\.?|"
    r"Appeal|Petition|Application)\s*(?:No\.?\s*)?[A-Za-z0-9./()-]{0,32}\d{1,7}"
    r"\s*[/-]\s*\d{4}\b",
    re.IGNORECASE,
)
_ADVOCATE_HINT_RE = re.compile(
    r"(?i)\b(?:Adv\.?|Sr\.?\s*Adv\.?|SG|ASG|AG|SPP|AOR|Counsel|GP|CGSC)\b"
)
_PURPOSE_HINT_RE = re.compile(
    r"(?i)\b(?:Admission|Hearing|Orders?|Directions?|Notice|Stay|Arguments?|"
    r"Disposal|Mentioning|Pronouncement|Compliance|Further\s+Proceedings)\b"
)
_ITEM_LINE_RE = re.compile(r"^\s*(\d{1,5})\.?\s+(.+)$")


def _extract_date_from_text(text: str) -> str | None:
    m_iso = _ISO_DATE_RE.search(text)
    if m_iso:
        try:
            return Date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))).isoformat()
        except ValueError:
            pass
    m_dmy = _DMY_DATE_RE.search(text)
    if m_dmy:
        try:
            return Date(int(m_dmy.group(3)), int(m_dmy.group(2)), int(m_dmy.group(1))).isoformat()
        except ValueError:
            pass
    m_txt = _TEXT_DATE_RE.search(text)
    if m_txt:
        month = _MONTH_MAP.get(m_txt.group(2).lower())
        if month:
            try:
                return Date(int(m_txt.group(3)), month, int(m_txt.group(1))).isoformat()
            except ValueError:
                pass
    return None


def _infer_bench_from_url(url: str) -> str | None:
    low = url.lower()
    if "blrconsolidation" in low:
        return "Bengaluru Bench"
    if "dwdconsolidation" in low:
        return "Dharwad Bench"
    if "klbconsolidation" in low:
        return "Kalaburagi Bench"
    return None


def _split_advocate_list(raw: str) -> list[str]:
    sep = ";" if ";" in raw else ","
    return [part.strip() for part in raw.split(sep) if part.strip()]


def parse_cause_list_pdf_text(
    text: str,
    *,
    court: str,
    cause_list_date: Date | str | None = None,
    bench: str | None = None,
    judge: str | None = None,
    source_url: str = "",
    max_entries: int | None = None,
    budget_check: Callable[[], None] | None = None,
) -> list[CauseListEntry]:
    """Parse extracted cause-list PDF text into structured ``CauseListEntry`` items.

    ``max_entries`` bounds how many entries are constructed, and
    ``budget_check`` (called periodically) lets the portal fetcher abort a
    parse that outstays its wall-clock budget (F11/F16).
    """
    if not text or not text.strip():
        return []

    detected_date = _extract_date_from_text(text)
    fallback_date = (
        cause_list_date.isoformat()
        if isinstance(cause_list_date, Date)
        else (str(cause_list_date).strip()[:10] if cause_list_date else "")
    )
    resolved_date = detected_date or fallback_date or Date.today().isoformat()

    cur_bench = bench or _infer_bench_from_url(source_url)
    cur_judge = judge

    entries: list[CauseListEntry] = []
    current: dict[str, Any] | None = None

    def _flush_current() -> None:
        nonlocal current
        if current is None:
            return
        if max_entries is not None and len(entries) >= max_entries:
            current = None
            return
        if current.get("case_number") or current.get("parties"):
            adv_raw = current.get("advocates") or []
            entries.append(
                CauseListEntry(
                    court=normalize_metadata_text(court, max_chars=64),
                    cause_list_date=normalize_identifier(resolved_date, max_chars=32),
                    bench=normalize_metadata_text(current.get("bench"), max_chars=512)
                    if current.get("bench") is not None
                    else None,
                    judge=normalize_metadata_text(current.get("judge"), max_chars=512)
                    if current.get("judge") is not None
                    else None,
                    item_number=normalize_identifier(current.get("item_number"), max_chars=64)
                    if current.get("item_number") is not None
                    else None,
                    case_number=normalize_identifier(current.get("case_number"), max_chars=128)
                    if current.get("case_number") is not None
                    else None,
                    cnr=None,
                    parties=normalize_metadata_text(current.get("parties"), max_chars=2000)
                    if current.get("parties") is not None
                    else None,
                    advocates=[
                        normalize_metadata_text(adv, max_chars=256)
                        for adv in adv_raw
                        if str(adv).strip()
                    ],
                    purpose=normalize_metadata_text(current.get("purpose"), max_chars=512)
                    if current.get("purpose") is not None
                    else None,
                    source_url=normalize_metadata_text(source_url, max_chars=2048),
                )
            )
        current = None

    for line_index, raw_line in enumerate(text.splitlines()):
        if budget_check is not None and line_index % 512 == 0:
            budget_check()
        if max_entries is not None and len(entries) >= max_entries:
            break
        line = raw_line.strip()
        if not line:
            continue

        if _BENCH_HEADER_RE.match(line):
            _flush_current()
            cur_bench = " ".join(line.split())
            continue

        if _JUDGE_HEADER_RE.match(line):
            _flush_current()
            cleaned_judge = re.sub(r"(?i)^(?:BEFORE|CORAM)\s*[:.-]\s*", "", line).strip()
            cur_judge = " ".join(cleaned_judge.split())
            continue

        cols = [c.strip() for c in re.split(r"\s{2,}|\t+", line) if c.strip()]
        m_item = _ITEM_LINE_RE.match(line)
        if m_item and (len(cols) >= 2 or _CASE_NUMBER_RE.search(m_item.group(2))):
            _flush_current()
            item_no = m_item.group(1)
            # Strip leading item number from first column if cols[0] combined item + case
            rem_cols = list(cols)
            if rem_cols and re.fullmatch(r"\d{1,5}\.?", rem_cols[0]):
                rem_cols = rem_cols[1:]
            elif rem_cols:
                rem_cols[0] = re.sub(r"^\d{1,5}\.?\s+", "", rem_cols[0]).strip()
                if not rem_cols[0]:
                    rem_cols = rem_cols[1:]

            case_no: str | None = None
            parties: str | None = None
            advocates: list[str] = []
            purpose: str | None = None

            if len(rem_cols) >= 2:
                for idx, col in enumerate(rem_cols):
                    if case_no is None and (_CASE_NUMBER_RE.search(col) or idx == 0):
                        m_case = _CASE_NUMBER_RE.search(col)
                        case_no = m_case.group(0).strip() if m_case else col
                    elif parties is None and _PARTIES_SPLIT_RE.search(col):
                        parties = col
                    elif _ADVOCATE_HINT_RE.search(col):
                        advocates.extend(_split_advocate_list(col))
                    elif purpose is None and (
                        _PURPOSE_HINT_RE.search(col) or idx == len(rem_cols) - 1
                    ):
                        purpose = col
                    elif parties is None:
                        parties = col
                    else:
                        advocates.extend(_split_advocate_list(col))
            else:
                rest = m_item.group(2).strip()
                m_case = _CASE_NUMBER_RE.search(rest)
                if m_case:
                    case_no = m_case.group(0).strip()
                    tail = rest[m_case.end() :].strip(" -:")
                else:
                    parts = rest.split(None, 1)
                    case_no = parts[0]
                    tail = parts[1] if len(parts) > 1 else ""
                if tail:
                    if _PARTIES_SPLIT_RE.search(tail):
                        parties = tail
                    elif _ADVOCATE_HINT_RE.search(tail):
                        advocates.extend(_split_advocate_list(tail))
                    else:
                        parties = tail

            current = {
                "bench": cur_bench,
                "judge": cur_judge,
                "item_number": item_no,
                "case_number": case_no,
                "parties": parties,
                "advocates": advocates,
                "purpose": purpose,
            }
            continue

        if current is not None:
            if _PARTIES_SPLIT_RE.search(line) and not current.get("parties"):
                current["parties"] = line
            elif _ADVOCATE_HINT_RE.search(line):
                current["advocates"].extend(_split_advocate_list(line))
            elif _PURPOSE_HINT_RE.search(line) and not current.get("purpose"):
                current["purpose"] = line

    _flush_current()
    return entries


def _fixture_entries(target_date: Date) -> list[CauseListEntry]:
    d_str = target_date.isoformat()
    return [
        CauseListEntry(
            court="SC",
            cause_list_date=d_str,
            bench="Court No. 1 (Chief Justice's Court)",
            judge="Hon'ble The Chief Justice of India",
            item_number="1",
            case_number="W.P.(C) 101/2026",
            cnr="SCIN010001012026",
            parties="State of Maharashtra v. Union of India",
            advocates=["Attorney General for India", "Sr. Adv. A. Singhvi"],
            purpose="Final Hearing",
            source_url="https://www.sci.gov.in/cause-list/",
        ),
        CauseListEntry(
            court="DHC",
            cause_list_date=d_str,
            bench="DB-I",
            judge="Hon'ble Chief Justice & Bench",
            item_number="12",
            case_number="W.P.(C) 4421/2026",
            cnr="DLHC010044212026",
            parties="Rohan Sharma v. State of NCT of Delhi",
            advocates=["Adv. Meera Krishnan"],
            purpose="Admission",
            source_url="https://delhihighcourt.nic.in/web/cause-lists/cause-list",
        ),
        CauseListEntry(
            court="KAR",
            cause_list_date=d_str,
            bench="Bengaluru Bench - Court Hall No. 1",
            judge="Hon'ble The Chief Justice",
            item_number="3",
            case_number="W.P. 1024/2026",
            parties="Karnataka Chambers v. State of Karnataka",
            advocates=["Adv. S. Naganand"],
            purpose="For Admission",
            source_url="https://judiciary.karnataka.gov.in/consolidatedCauselist/blrconsolidation.pdf",
        ),
        CauseListEntry(
            court="NCLAT",
            cause_list_date=d_str,
            bench="Principal Bench, New Delhi",
            judge="Justice Ashok Bhushan, Chairperson",
            item_number="5",
            case_number="Comp. App. (AT) (Ins) No. 412/2026",
            parties="Alpha Lenders v. Beta Infra Pvt Ltd",
            advocates=["Adv. N. Kohli"],
            purpose="For Orders",
            source_url="https://nclat.nic.in/sites/default/files/2026-11/daily_cause_list.pdf",
        ),
    ]


def _is_permanent_connect_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (socket.gaierror, ssl.SSLCertVerificationError)):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _is_legacy_renegotiation_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "renegotiation" in msg or "unsafe_legacy" in msg


def _bounded_decompress(data: bytes, *, wbits: int, max_bytes: int) -> bytes:
    """Decompress ``data`` using ``zlib`` while enforcing an upper bound on output size."""
    decompressor = zlib.decompressobj(wbits)
    chunks: list[bytes] = []
    total = 0
    out = decompressor.decompress(data, max_bytes + 1)
    total += len(out)
    if total > max_bytes:
        raise ValueError(f"Decompressed response exceeded max_bytes ({max_bytes})")
    chunks.append(out)
    while decompressor.unconsumed_tail:
        remaining = max_bytes + 1 - total
        if remaining <= 0:
            raise ValueError(f"Decompressed response exceeded max_bytes ({max_bytes})")
        out = decompressor.decompress(decompressor.unconsumed_tail, remaining)
        total += len(out)
        if total > max_bytes:
            raise ValueError(f"Decompressed response exceeded max_bytes ({max_bytes})")
        chunks.append(out)
    tail = decompressor.flush()
    total += len(tail)
    if total > max_bytes:
        raise ValueError(f"Decompressed response exceeded max_bytes ({max_bytes})")
    chunks.append(tail)
    return b"".join(chunks)


def _decode_response_bytes(
    raw: bytes,
    content_encoding: str | None,
    *,
    max_bytes: int,
    url: str,
) -> bytes:
    """Decode wire bytes honoring ``Content-Encoding``, with fallback for lying headers.

    Some Indian judicial portals (e.g. NCLAT/NGT) send uncompressed or raw-deflate
    bodies alongside a ``Content-Encoding: gzip``/``deflate`` header, which causes
    ``httpx``'s transparent decoder to abort with ``Error -3: incorrect header check``.
    """
    enc_header = (content_encoding or "").strip().lower()
    if not enc_header or enc_header == "identity" or not raw:
        return raw

    encodings = [part.strip() for part in enc_header.split(",") if part.strip()]
    decoded = raw
    for enc in reversed(encodings):
        if enc == "identity":
            continue
        if enc in ("gzip", "x-gzip"):
            try:
                decoded = _bounded_decompress(
                    decoded,
                    wbits=16 + zlib.MAX_WBITS,
                    max_bytes=max_bytes,
                )
            except (zlib.error, EOFError, OSError) as exc:
                log.warning(
                    "Invalid gzip Content-Encoding from %s (%s); falling back to raw bytes.",
                    url,
                    exc,
                )
                return raw
        elif enc == "deflate":
            try:
                decoded = _bounded_decompress(
                    decoded,
                    wbits=zlib.MAX_WBITS,
                    max_bytes=max_bytes,
                )
            except (zlib.error, EOFError, OSError):
                try:
                    decoded = _bounded_decompress(
                        decoded,
                        wbits=-zlib.MAX_WBITS,
                        max_bytes=max_bytes,
                    )
                except (zlib.error, EOFError, OSError) as exc:
                    log.warning(
                        "Invalid deflate Content-Encoding from %s (%s); falling back to raw bytes.",
                        url,
                        exc,
                    )
                    return raw
        else:
            log.warning(
                "Unsupported Content-Encoding %r from %s; returning raw bytes.",
                enc,
                url,
            )
            return raw
    return decoded


def _strip_encoding_headers(headers: httpx.Headers, decoded_len: int) -> httpx.Headers:
    """Drop ``Content-Encoding``/``Content-Length`` so ``httpx.Response`` won't re-decode."""
    cleaned = headers.copy()
    cleaned.pop("content-encoding", None)
    cleaned.pop("content-length", None)
    cleaned["content-length"] = str(decoded_len)
    return cleaned


def _read_stream_raw_bytes(
    resp: httpx.Response,
    *,
    max_bytes: int,
    url: str,
    budget_check: Callable[[], None],
) -> bytes:
    """Read raw wire bytes from a streamed response while enforcing ``max_bytes``."""
    if resp.is_stream_consumed:
        buffered = getattr(resp, "_content", b"") or b""
        if len(buffered) > max_bytes:
            raise ValueError(f"Response from {url} exceeded max_bytes ({max_bytes})")
        return bytes(buffered)
    buf = bytearray()
    # chunk_size=None yields each wire chunk as received instead of coalescing
    # to 64 KiB, preserving per-chunk wall-clock budget checks (F11).
    for chunk in resp.iter_raw():
        budget_check()
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ValueError(f"Response from {url} exceeded max_bytes ({max_bytes})")
    return bytes(buf)


class CauseListPortalFetcher:
    """Official CAPTCHA-free daily cause-list crawler with ``robots.txt`` audit and fault isolation."""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 15.0,
        user_agent: str = DEFAULT_USER_AGENT,
        target_date: Date | None = None,
        max_pdfs_per_portal: int = 15,
        max_retries: int = 2,
        retry_backoff_s: float = 1.0,
        max_bytes: int = MAX_PORTAL_PDF_BYTES,
        max_feed_bytes: int = MAX_PORTAL_FEED_BYTES,
        max_feed_entries: int = MAX_PORTAL_FEED_ENTRIES,
        max_retry_sleep_s: float = MAX_RETRY_SLEEP_S,
        portal_budget_s: float = DEFAULT_PORTAL_BUDGET_S,
        run_budget_s: float = DEFAULT_RUN_BUDGET_S,
    ) -> None:
        self._transport = transport
        self.timeout_s = float(timeout_s)
        self.timeout = httpx.Timeout(
            connect=min(10.0, self.timeout_s),
            read=self.timeout_s,
            write=10.0,
            pool=10.0,
        )
        self.user_agent = user_agent
        self.target_date = target_date or Date.today()
        self.max_pdfs_per_portal = max(1, int(max_pdfs_per_portal))
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))
        self.max_bytes = max(1, int(max_bytes))
        # Feed parsing bounds (F16). Kept configurable so tests can exercise
        # the caps without building multi-megabyte fixtures.
        self.max_feed_bytes = max(1, int(max_feed_bytes))
        self.max_feed_entries = max(1, int(max_feed_entries))
        self.max_retry_sleep_s = max(0.0, float(max_retry_sleep_s))
        self.portal_budget_s = max(1.0, float(portal_budget_s))
        self.run_budget_s = max(1.0, float(run_budget_s))
        self._deadline: float | None = None
        self._robots_cache: dict[str, RobotFileParser | _DisallowAllRobots | None] = {}
        self.robots_audited: dict[str, str] = {}

    def _remaining_budget(self) -> float | None:
        if self._deadline is None:
            return None
        return self._deadline - time.monotonic()

    def _raise_if_budget_exceeded(self) -> None:
        """Abort the current portal once its/run wall-clock budget is spent (F11)."""
        remaining = self._remaining_budget()
        if remaining is not None and remaining <= 0:
            raise _PortalBudgetExceeded("portal wall-clock budget exceeded")

    def _request_headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.user_agent,
            "Accept-Encoding": "identity",
        }

    def _fetch_robots_body(
        self,
        client: httpx.Client,
        robots_url: str,
        *,
        max_bytes: int = MAX_ROBOTS_BYTES,
    ) -> tuple[int, bytes]:
        """Stream ``robots.txt`` with a hard cap on wire and decoded body bytes."""
        with client.stream("GET", robots_url, headers=self._request_headers()) as resp:
            if resp.status_code != 200:
                return resp.status_code, b""
            cl_raw = (resp.headers.get("Content-Length") or "").strip()
            if cl_raw.isdigit() and int(cl_raw) > max_bytes:
                raise ValueError(f"robots.txt from {robots_url} exceeded {max_bytes} bytes")
            raw = _read_stream_raw_bytes(
                resp,
                max_bytes=max_bytes,
                url=robots_url,
                budget_check=self._raise_if_budget_exceeded,
            )
            decoded = _decode_response_bytes(
                raw,
                resp.headers.get("Content-Encoding"),
                max_bytes=max_bytes,
                url=robots_url,
            )
            return resp.status_code, decoded

    def _audit_robots(self, client: httpx.Client, url: str) -> bool:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if not host:
            return False

        if host not in self._robots_cache:
            robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
            try:
                status, body = self._fetch_robots_body(client, robots_url)
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError) as exc:
                # Fail closed for this host: an unreachable or malformed
                # robots.txt must not silently authorise crawling. The rest of
                # the portals are still processed.
                self._robots_cache[host] = _DisallowAllRobots()
                self.robots_audited[host] = f"error:{type(exc).__name__}"
            else:
                if status == 200:
                    rp = RobotFileParser()
                    rp.set_url(robots_url)
                    rp.parse(body.decode("utf-8", errors="replace").splitlines())
                    self._robots_cache[host] = rp
                    self.robots_audited[host] = "200"
                elif status in (404, 410):
                    self._robots_cache[host] = None
                    self.robots_audited[host] = str(status)
                elif status in (401, 403):
                    self._robots_cache[host] = _DisallowAllRobots()
                    self.robots_audited[host] = str(status)
                else:
                    self._robots_cache[host] = _DisallowAllRobots()
                    self.robots_audited[host] = str(status)

        policy = self._robots_cache[host]
        if policy is None:
            return True
        return bool(policy.can_fetch(self.user_agent, url))

    def _stream_checked_once(
        self,
        client: httpx.Client,
        url: str,
        *,
        initial_host: str,
        max_bytes: int,
    ) -> httpx.Response:
        current = _validate_portal_url(url, initial_host=initial_host)
        for _ in range(4):
            self._raise_if_budget_exceeded()
            if not self._audit_robots(client, current):
                cur_host = (urlsplit(current).hostname or "").lower()
                policy_status = self.robots_audited.get(cur_host, "unknown")
                raise PermissionError(
                    f"Disallowed by robots.txt (policy={policy_status}): {current}"
                )
            with client.stream("GET", current, headers=self._request_headers()) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location")
                    if not loc:
                        raise ValueError(f"Redirect missing Location for {current}")
                    current = _validate_portal_url(urljoin(current, loc), initial_host=initial_host)
                    continue
                resp.raise_for_status()
                cl_raw = (resp.headers.get("Content-Length") or "").strip()
                if cl_raw.isdigit() and int(cl_raw) > max_bytes:
                    raise ValueError(f"Response from {current} exceeded max_bytes ({max_bytes})")
                raw = _read_stream_raw_bytes(
                    resp,
                    max_bytes=max_bytes,
                    url=current,
                    budget_check=self._raise_if_budget_exceeded,
                )
                decoded = _decode_response_bytes(
                    raw,
                    resp.headers.get("Content-Encoding"),
                    max_bytes=max_bytes,
                    url=current,
                )
                return httpx.Response(
                    status_code=resp.status_code,
                    headers=_strip_encoding_headers(resp.headers, len(decoded)),
                    content=decoded,
                    request=resp.request,
                )
        raise ValueError(f"Exceeded max redirects for {url}")

    def _fetch_checked(
        self,
        client: httpx.Client,
        url: str,
        *,
        initial_host: str,
        max_bytes: int | None = None,
    ) -> httpx.Response:
        cap = self.max_bytes if max_bytes is None else max_bytes
        retryable_excs = (
            httpx.TimeoutException,
            httpx.RemoteProtocolError,
            httpx.ReadError,
            httpx.ConnectError,
        )
        for attempt in range(self.max_retries + 1):
            try:
                return self._stream_checked_once(
                    client,
                    url,
                    initial_host=initial_host,
                    max_bytes=cap,
                )
            except (PermissionError, ValueError, ssl.SSLError, httpx.InvalidURL):
                raise
            except retryable_excs as exc:
                if _is_permanent_connect_error(exc) or attempt >= self.max_retries:
                    raise
                delay = self.retry_backoff_s * (2**attempt) * (1.0 + random.uniform(0.0, 0.25))
                self._sleep_within_budget(delay)
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if (status != 429 and not (500 <= status < 600)) or attempt >= self.max_retries:
                    raise
                delay = self.retry_backoff_s * (2**attempt) * (1.0 + random.uniform(0.0, 0.25))
                ra = (exc.response.headers.get("Retry-After") or "").strip()
                if ra:
                    try:
                        # Upstream-supplied Retry-After is untrusted: cap it so one
                        # hostile portal cannot consume the whole job budget.
                        delay = max(delay, min(float(ra), self.max_retry_sleep_s))
                    except ValueError:
                        pass
                self._sleep_within_budget(delay)
        raise RuntimeError(f"Unreachable retry loop exit for {url!r}")  # pragma: no cover

    def _sleep_within_budget(self, delay: float) -> None:
        """Sleep for ``delay`` capped by the retry cap and remaining portal budget."""
        capped = min(max(0.0, float(delay)), self.max_retry_sleep_s)
        remaining = self._remaining_budget()
        if remaining is not None:
            if remaining <= 0:
                raise _PortalBudgetExceeded("portal wall-clock budget exceeded")
            capped = min(capped, remaining)
        if capped > 0:
            time.sleep(capped)
        if remaining is not None and time.monotonic() >= (self._deadline or 0.0):
            raise _PortalBudgetExceeded("portal wall-clock budget exceeded")

    def _fetch_portal(
        self,
        client: httpx.Client,
        portal: CauseListPortalSpec,
    ) -> list[CauseListEntry]:
        from nyaya.storage.cause_list_store import parse_cause_list_feed

        _validate_portal_url(portal.url)
        self._raise_if_budget_exceeded()
        initial_host = (urlsplit(portal.url).hostname or "").lower()
        resp = self._fetch_checked(client, portal.url, initial_host=initial_host)

        content_type = (resp.headers.get("content-type") or "").lower()
        raw_bytes = resp.content
        if "application/pdf" in content_type or raw_bytes.startswith(b"%PDF-"):
            if len(raw_bytes) > MAX_PORTAL_PDF_BYTES:
                raise ValueError(f"PDF from {portal.url} exceeded {MAX_PORTAL_PDF_BYTES} bytes.")
            self._raise_if_budget_exceeded()
            extracted = extract_pdf_bytes(raw_bytes)
            self._raise_if_budget_exceeded()
            entries = parse_cause_list_pdf_text(
                extracted.full_text,
                court=portal.court,
                cause_list_date=self.target_date,
                bench=portal.default_bench,
                source_url=portal.url,
                max_entries=self.max_feed_entries,
                budget_check=self._raise_if_budget_exceeded,
            )
            self._raise_if_budget_exceeded()
            return _bound_feed_entries(entries, max_entries=self.max_feed_entries)

        if len(raw_bytes) > self.max_feed_bytes:
            # Reject an oversized HTML/JSON feed *before* parsing it (F16).
            raise ValueError(
                f"Cause-list feed from {portal.url} exceeded {self.max_feed_bytes} bytes."
            )
        html = resp.text
        self._raise_if_budget_exceeded()
        feed_payload = _bound_feed_payload(
            html,
            max_entries=self.max_feed_entries,
            max_bytes=self.max_feed_bytes,
        )
        entries = parse_cause_list_feed(
            feed_payload,
            court=portal.court,
            cause_list_date=self.target_date,
            bench=portal.default_bench,
            source_url=portal.url,
            max_entries=self.max_feed_entries,
        )
        self._raise_if_budget_exceeded()
        entries = _bound_feed_entries(entries, max_entries=self.max_feed_entries)

        pdf_links = _extract_pdf_links(html, portal.url, max_links=self.max_pdfs_per_portal)
        for pdf_url in pdf_links:
            self._raise_if_budget_exceeded()
            try:
                pdf_resp = self._fetch_checked(client, pdf_url, initial_host=initial_host)
                pdf_bytes = pdf_resp.content
                if len(pdf_bytes) > MAX_PORTAL_PDF_BYTES:
                    log.warning("Skipping oversized cause-list PDF %s (%d bytes)", pdf_url, len(pdf_bytes))
                    continue
                if not pdf_bytes.startswith(b"%PDF-"):
                    log.warning("Skipping non-PDF response from %s", pdf_url)
                    continue
                self._raise_if_budget_exceeded()
                extracted = extract_pdf_bytes(pdf_bytes)
                self._raise_if_budget_exceeded()
                entries.extend(
                    parse_cause_list_pdf_text(
                        extracted.full_text,
                        court=portal.court,
                        cause_list_date=self.target_date,
                        bench=portal.default_bench,
                        source_url=pdf_url,
                        max_entries=max(0, self.max_feed_entries - len(entries)),
                        budget_check=self._raise_if_budget_exceeded,
                    )
                )
                self._raise_if_budget_exceeded()
            except (
                httpx.HTTPError,
                httpx.InvalidURL,
                ssl.SSLError,
                OSError,
                ValueError,
                TypeError,
                PermissionError,
                PdfExtractionError,
            ) as exc:
                log.warning(
                    "Sub-PDF fetch/parse failed for %s (%s): %s",
                    portal.court,
                    pdf_url,
                    exc,
                )
            if len(entries) >= self.max_feed_entries:
                break

        return _bound_feed_entries(entries, max_entries=self.max_feed_entries)

    def sync_all(
        self,
        work_dir: Path | str,
        *,
        fixture: bool = False,
        dry_run: bool = False,
        portals: Sequence[CauseListPortalSpec] | None = None,
    ) -> CauseListSyncSummary:
        """Fetch daily cause lists from official portals with per-portal fault isolation."""
        wdir = Path(work_dir)
        out_path = wdir / "raw" / "cause_lists" / "cause_lists.jsonl"

        all_entries: list[CauseListEntry] = []
        by_forum: dict[str, int] = {}
        errors: dict[str, str] = {}

        if fixture:
            all_entries = _fixture_entries(self.target_date)
        else:
            target_portals = tuple(portals) if portals is not None else CAUSE_LIST_PORTALS
            run_deadline = time.monotonic() + self.run_budget_s
            client_kwargs: dict[str, Any] = {
                "transport": self._transport,
                "timeout": self.timeout,
                "follow_redirects": False,
            }
            if self._transport is None:
                ssl_ctx = ssl.create_default_context()
                legacy_opt = getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0)
                if legacy_opt:
                    ssl_ctx.options |= legacy_opt
                client_kwargs["verify"] = ssl_ctx
            with httpx.Client(**client_kwargs) as client:
                for portal in target_portals:
                    now = time.monotonic()
                    if now >= run_deadline:
                        log.warning(
                            "Cause-list run wall-clock budget exhausted before portal %s; skipping.",
                            portal.court,
                        )
                        errors[portal.court] = "run wall-clock budget exceeded"
                        continue
                    self._deadline = min(now + self.portal_budget_s, run_deadline)
                    try:
                        portal_entries = self._fetch_portal(client, portal)
                        all_entries.extend(portal_entries)
                        by_forum[portal.court] = by_forum.get(portal.court, 0) + len(portal_entries)
                    except _PortalBudgetExceeded as exc:
                        log.warning(
                            "Cause-list portal %s (%s) exceeded its wall-clock budget, continuing: %s",
                            portal.court,
                            portal.url,
                            exc,
                        )
                        errors[portal.court] = str(exc)
                    except ssl.SSLError as exc:
                        if _is_legacy_renegotiation_error(exc):
                            log.warning(
                                "Legacy TLS renegotiation rejected on cause-list portal %s (%s): %s",
                                portal.court,
                                portal.url,
                                exc,
                            )
                        else:
                            log.warning(
                                "Cause-list portal %s (%s) TLS failure, continuing: %s",
                                portal.court,
                                portal.url,
                                exc,
                            )
                        errors[portal.court] = str(exc)
                    except httpx.HTTPStatusError as exc:
                        status = exc.response.status_code
                        if status == 404:
                            detail = (
                                f"HTTP 404 Not Found for {portal.url} "
                                "(portal path may have moved)"
                            )
                            log.warning(
                                "Cause-list portal %s returned %s; continuing.",
                                portal.court,
                                detail,
                            )
                            errors[portal.court] = detail
                        else:
                            log.warning(
                                "Cause-list portal %s (%s) failed with HTTP %d, continuing: %s",
                                portal.court,
                                portal.url,
                                status,
                                exc,
                            )
                            errors[portal.court] = str(exc)
                    except (
                        httpx.HTTPError,
                        httpx.InvalidURL,
                        OSError,
                        ValueError,
                        TypeError,
                        PermissionError,
                        PdfExtractionError,
                    ) as exc:
                        log.warning(
                            "Cause-list portal %s (%s) failed, continuing: %s",
                            portal.court,
                            portal.url,
                            exc,
                        )
                        errors[portal.court] = str(exc)
                    finally:
                        self._deadline = None

        if fixture:
            for entry in all_entries:
                by_forum[entry.court] = by_forum.get(entry.court, 0) + 1

        if not dry_run:
            if not all_entries and out_path.is_file() and out_path.stat().st_size > 0:
                log.warning(
                    "Refusing to overwrite non-empty %s with 0 entries after portal failures.",
                    out_path,
                )
            else:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                lines: list[str] = []
                for entry in all_entries:
                    try:
                        record = _scrub_surrogates(entry.model_dump(mode="json"))
                        lines.append(json.dumps(record, ensure_ascii=False))
                    except (TypeError, ValueError, UnicodeError) as exc:
                        # One poisoned entry must not abort the whole refresh.
                        log.warning(
                            "Skipping unserializable cause-list entry for %s: %s",
                            entry.court,
                            exc,
                        )
                payload = ("\n".join(lines) + "\n") if lines else ""
                tmp_path = out_path.with_suffix(".jsonl.tmp")
                try:
                    tmp_path.write_text(payload, encoding="utf-8")
                    tmp_path.replace(out_path)
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise

        return CauseListSyncSummary(
            total_entries=len(all_entries),
            by_forum=by_forum,
            errors=errors,
            output_path=out_path,
            robots_audited=dict(self.robots_audited),
        )


def _count_jsonl_entries(jsonl_path: Path) -> int:
    if not jsonl_path.is_file():
        return 0
    count = 0
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            count += 1
    return count


def _resolve_bucket_client_from_env() -> Boto3BucketUploadClient:
    import os

    endpoint = os.environ.get("NYAYA_BUCKET_ENDPOINT", "").strip()
    bucket_name = os.environ.get("NYAYA_BUCKET_NAME", "").strip()
    access_key = os.environ.get("NYAYA_BUCKET_ACCESS_KEY_ID", "").strip()
    secret_key = os.environ.get("NYAYA_BUCKET_SECRET_ACCESS_KEY", "").strip()
    region = (os.environ.get("NYAYA_BUCKET_REGION") or "auto").strip() or "auto"
    if not (endpoint and bucket_name and access_key and secret_key):
        raise RuntimeError(
            "Missing NYAYA_BUCKET_* credentials for cause-list bucket publish."
        )
    return Boto3BucketUploadClient(
        endpoint_url=endpoint,
        bucket_name=bucket_name,
        access_key_id=access_key,
        secret_access_key=secret_key,
        region_name=region,
    )


def publish_cause_lists_to_bucket(
    jsonl_path: Path | str,
    *,
    bucket_client: UploadClient | None = None,
    snapshot_date: Date | str | None = None,
    dry_run: bool = False,
) -> CauseListPublishResult:
    """Upload daily cause-list JSONL to ``releases/cause-lists/<YYYY-MM-DD>.jsonl`` and
    ``current/cause_lists.jsonl``. Refuses to overwrite ``current/cause_lists.jsonl``
    if ``total_entries == 0`` (preserving previous valid snapshot on holidays/weekends).
    """
    path = Path(jsonl_path)
    total_entries = _count_jsonl_entries(path)
    if total_entries == 0:
        log.warning(
            "Refusing to overwrite current/cause_lists.jsonl: 0 entries in %s "
            "(preserving previous valid snapshot).",
            path,
        )
        return CauseListPublishResult(
            published=False,
            total_entries=0,
            uploaded_keys=[],
            skipped_reason="zero_entries",
            dry_run=dry_run,
        )

    date_str = (
        snapshot_date.isoformat()
        if isinstance(snapshot_date, Date)
        else (str(snapshot_date).strip()[:10] if snapshot_date else Date.today().isoformat())
    )
    release_key = f"releases/cause-lists/{date_str}.jsonl"
    current_key = "current/cause_lists.jsonl"

    if dry_run:
        return CauseListPublishResult(
            published=False,
            total_entries=total_entries,
            uploaded_keys=[release_key, current_key],
            skipped_reason="dry_run",
            dry_run=True,
        )

    client = bucket_client if bucket_client is not None else _resolve_bucket_client_from_env()
    payload = path.read_bytes()
    client.upload_bytes(release_key, payload, content_type="application/x-ndjson")
    client.upload_bytes(current_key, payload, content_type="application/x-ndjson")

    return CauseListPublishResult(
        published=True,
        total_entries=total_entries,
        uploaded_keys=[release_key, current_key],
        dry_run=False,
    )
