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
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date as Date
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from ...models import CauseListEntry
from ..extract.pdf import PdfExtractionError, extract_pdf_bytes
from ..lockfile import _BANNED_URI_SUBSTRINGS
from ..publish import Boto3BucketUploadClient, UploadClient

log = logging.getLogger("nyaya.ingest.cause_lists")

DEFAULT_USER_AGENT = "NyayaMCP-CauseListBot/2.1 (+https://github.com/paragmraw/nyaya)"
MAX_PORTAL_PDF_BYTES = 50 * 1024 * 1024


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
    clean = url.strip()
    lower = clean.lower()
    for banned in _BANNED_URI_SUBSTRINGS:
        if banned in lower:
            raise ValueError(f"Cause-list URL {clean!r} contains banned upstream {banned!r}.")
    parsed = urlsplit(clean)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError(f"Cause-list URL {clean!r} must use HTTPS with a valid host.")
    host = parsed.hostname.lower()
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
    r"Appeal|Petition|Application)\s*(?:No\.?\s*)?[A-Za-z0-9./()-]*\d+[/\s-]+\d{4}\b",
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
) -> list[CauseListEntry]:
    """Parse extracted cause-list PDF text into structured ``CauseListEntry`` items."""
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
        if current.get("case_number") or current.get("parties"):
            adv_raw = current.get("advocates") or []
            entries.append(
                CauseListEntry(
                    court=court,
                    cause_list_date=resolved_date,
                    bench=current.get("bench"),
                    judge=current.get("judge"),
                    item_number=current.get("item_number"),
                    case_number=current.get("case_number"),
                    cnr=None,
                    parties=current.get("parties"),
                    advocates=adv_raw,
                    purpose=current.get("purpose"),
                    source_url=source_url,
                )
            )
        current = None

    for raw_line in text.splitlines():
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
        self._robots_cache: dict[str, RobotFileParser | _DisallowAllRobots | None] = {}
        self.robots_audited: dict[str, str] = {}

    def _audit_robots(self, client: httpx.Client, url: str) -> bool:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if not host:
            return False

        if host not in self._robots_cache:
            robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
            resp = client.get(robots_url, headers={"User-Agent": self.user_agent})
            if resp.status_code == 200:
                rp = RobotFileParser()
                rp.set_url(robots_url)
                rp.parse(resp.text.splitlines())
                self._robots_cache[host] = rp
                self.robots_audited[host] = "200"
            elif resp.status_code in (404, 410):
                self._robots_cache[host] = None
                self.robots_audited[host] = str(resp.status_code)
            elif resp.status_code in (401, 403):
                self._robots_cache[host] = _DisallowAllRobots()
                self.robots_audited[host] = str(resp.status_code)
            else:
                self._robots_cache[host] = None
                self.robots_audited[host] = str(resp.status_code)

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
            if not self._audit_robots(client, current):
                raise PermissionError(f"Disallowed by robots.txt: {current}")
            with client.stream("GET", current, headers={"User-Agent": self.user_agent}) as resp:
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
                buf = bytearray()
                for chunk in resp.iter_bytes(chunk_size=65536):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise ValueError(f"Response from {current} exceeded max_bytes ({max_bytes})")
                return httpx.Response(
                    status_code=resp.status_code,
                    headers=resp.headers,
                    content=bytes(buf),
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
            except (PermissionError, ValueError, ssl.SSLError):
                raise
            except retryable_excs as exc:
                if _is_permanent_connect_error(exc) or attempt >= self.max_retries:
                    raise
                delay = self.retry_backoff_s * (2**attempt) * (1.0 + random.uniform(0.0, 0.25))
                if delay > 0:
                    time.sleep(delay)
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if (status != 429 and not (500 <= status < 600)) or attempt >= self.max_retries:
                    raise
                delay = self.retry_backoff_s * (2**attempt) * (1.0 + random.uniform(0.0, 0.25))
                ra = (exc.response.headers.get("Retry-After") or "").strip()
                if ra:
                    try:
                        delay = max(delay, min(float(ra), 60.0))
                    except ValueError:
                        pass
                if delay > 0:
                    time.sleep(delay)
        raise RuntimeError(f"Unreachable retry loop exit for {url!r}")  # pragma: no cover

    def _fetch_portal(
        self,
        client: httpx.Client,
        portal: CauseListPortalSpec,
    ) -> list[CauseListEntry]:
        from nyaya.storage.cause_list_store import parse_cause_list_feed

        _validate_portal_url(portal.url)
        initial_host = (urlsplit(portal.url).hostname or "").lower()
        resp = self._fetch_checked(client, portal.url, initial_host=initial_host)

        content_type = (resp.headers.get("content-type") or "").lower()
        raw_bytes = resp.content
        if "application/pdf" in content_type or raw_bytes.startswith(b"%PDF-"):
            if len(raw_bytes) > MAX_PORTAL_PDF_BYTES:
                raise ValueError(f"PDF from {portal.url} exceeded {MAX_PORTAL_PDF_BYTES} bytes.")
            extracted = extract_pdf_bytes(raw_bytes)
            return parse_cause_list_pdf_text(
                extracted.full_text,
                court=portal.court,
                cause_list_date=self.target_date,
                bench=portal.default_bench,
                source_url=portal.url,
            )

        html = resp.text
        entries = parse_cause_list_feed(
            html,
            court=portal.court,
            cause_list_date=self.target_date,
            bench=portal.default_bench,
            source_url=portal.url,
        )

        pdf_links = _extract_pdf_links(html, portal.url, max_links=self.max_pdfs_per_portal)
        for pdf_url in pdf_links:
            try:
                pdf_resp = self._fetch_checked(client, pdf_url, initial_host=initial_host)
                pdf_bytes = pdf_resp.content
                if len(pdf_bytes) > MAX_PORTAL_PDF_BYTES:
                    log.warning("Skipping oversized cause-list PDF %s (%d bytes)", pdf_url, len(pdf_bytes))
                    continue
                if not pdf_bytes.startswith(b"%PDF-"):
                    log.warning("Skipping non-PDF response from %s", pdf_url)
                    continue
                extracted = extract_pdf_bytes(pdf_bytes)
                entries.extend(
                    parse_cause_list_pdf_text(
                        extracted.full_text,
                        court=portal.court,
                        cause_list_date=self.target_date,
                        bench=portal.default_bench,
                        source_url=pdf_url,
                    )
                )
            except (httpx.HTTPError, ssl.SSLError, OSError, ValueError, PermissionError, PdfExtractionError) as exc:
                log.warning(
                    "Sub-PDF fetch/parse failed for %s (%s): %s",
                    portal.court,
                    pdf_url,
                    exc,
                )

        return entries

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
                    try:
                        portal_entries = self._fetch_portal(client, portal)
                        all_entries.extend(portal_entries)
                        by_forum[portal.court] = by_forum.get(portal.court, 0) + len(portal_entries)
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
                    except (
                        httpx.HTTPError,
                        OSError,
                        ValueError,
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
                lines = [json.dumps(e.model_dump(mode="json"), ensure_ascii=False) for e in all_entries]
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
