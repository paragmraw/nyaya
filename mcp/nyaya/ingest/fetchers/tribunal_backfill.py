"""Tribunal Backfill & Non-Commercial Academic Enrichment Fetcher (Task 3.1).

Supports:
- NCLAT official CAPTCHA-free daily orders and judgments (`nclat.nic.in/daily-order`,
  `nclat.nic.in/judgement-data`, direct `efiling.nclat.gov.in/upload/...` &
  `nclat.nic.in/sites/default/files/...` PDFs) with `robots.txt` auditing & `pypdfium2`.
- Ungated HuggingFace decisions (`overthelex/indian-court-decisions`, `CC-BY-4.0`).
- Non-commercial academic packs (`Exploration-Lab/IL-TUR` under `CC-BY-NC-SA-4.0`
  strictly marked `commercial_safe=False` / `source_id="ildc"`, and
  `L-NLProc/NyayaAnumana-*` under `Apache-2.0` when accessible/with `HF_TOKEN`).
- OpenNyAI legal NLP enrichment (`opennyaiorg/InLegalNER`, `InJudgements_dataset`,
  `InRhetoricalRoles`, plus `Legal-NLP-EkStep` GitHub public mirrors) producing
  `work_dir/raw/opennyai_legal_nlp/enrichment.jsonl` for `loader.py`.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import random
import re
import socket
import ssl
import tempfile
import time
import zipfile
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date as Date
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import duckdb
import httpx

from ...limits import MAX_URL_LENGTH
from ..extract.normalize import normalize_legal_record
from ..extract.pdf import PdfExtractionError, extract_pdf_bytes
from ..lockfile import (
    _BANNED_URI_SUBSTRINGS,
    DEFAULT_LOCKFILE_PATH,
    Lockfile,
    load_and_validate_lockfile,
)
from .official_statutes import load_courts_yaml
from .tribunals_regulators import normalize_tribunal_order_record

log = logging.getLogger("nyaya.ingest.tribunal_backfill")

DEFAULT_USER_AGENT = "NyayaMCP-TribunalBackfill/2.1 (+https://github.com/paragmraw/nyaya)"
MAX_DOWNLOAD_BYTES = 250 * 1024 * 1024
MAX_PDF_BYTES = 50 * 1024 * 1024
MAX_ROBOTS_BYTES = 512 * 1024
MAX_RETRY_SLEEP_S = 10.0
# Caps for decompressing nested .zip datasets (e.g. NyayaAnumana) in memory.
MAX_ARCHIVE_MEMBERS = 500
MAX_ARCHIVE_MEMBER_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_ARCHIVE_RATIO = 250.0


def safe_int(value: Any) -> int | None:
    """Coerce an untrusted scalar to ``int`` without raising.

    ``int()`` raises ``TypeError`` for lists/dicts and ``ValueError`` for
    non-numeric strings; a single bad upstream row must never abort a sync.
    """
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


def _scrub_surrogates(value: Any) -> Any:
    """Replace lone UTF-16 surrogates so UTF-8 JSONL encoding cannot fail."""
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

NCLAT_DAILY_ORDER_URL = "https://nclat.nic.in/daily-order"
NCLAT_JUDGEMENT_DATA_URL = "https://nclat.nic.in/judgement-data"
NCLAT_DEFAULT_URLS: tuple[str, ...] = (NCLAT_DAILY_ORDER_URL, NCLAT_JUDGEMENT_DATA_URL)

OVERTHELEX_DATASET_ID = "overthelex/indian-court-decisions"
ILTUR_DATASET_ID = "Exploration-Lab/IL-TUR"
ILTUR_PREFIXES: tuple[str, ...] = ("bail/", "lmt/", "lsi/", "ner/", "lner/", "pcr/", "sar/", "rr/")
NYAYAANUMANA_DATASET_IDS: tuple[str, ...] = (
    "L-NLProc/NyayaAnumana-Classification-Data",
    "L-NLProc/NyayaAnumana-Explanation-Data",
)
OPENNYAI_HF_DATASETS: tuple[tuple[str, str, str], ...] = (
    ("opennyaiorg/InLegalNER", "MIT", "ner"),
    ("opennyaiorg/InJudgements_dataset", "Apache-2.0", "judgments"),
    ("opennyaiorg/InRhetoricalRoles", "MIT", "rhetorical_roles"),
)
OPENNYAI_GITHUB_MIRRORS: tuple[tuple[str, str, str], ...] = (
    (
        "https://raw.githubusercontent.com/Legal-NLP-EkStep/legal_NER/main/"
        "training/Combined_Data_Judgement_Preamble_spacy_format/labels/ner.json",
        "MIT",
        "ner",
    ),
    (
        "https://raw.githubusercontent.com/Legal-NLP-EkStep/judgment_extractive_summarizer/main/"
        "sample_rhetorical_output.json",
        "MIT",
        "rhetorical_roles",
    ),
)

_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {
        "nclat.nic.in",
        "www.nclat.nic.in",
        "efiling.nclat.gov.in",
        "huggingface.co",
        "cdn-lfs.hf.co",
        "cdn-lfs-us-1.hf.co",
        "cas-bridge.xethub.hf.co",
        "datasets-server.huggingface.co",
        "github.com",
        "raw.githubusercontent.com",
        "api.github.com",
    }
)
_NCLAT_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {"nclat.nic.in", "www.nclat.nic.in", "efiling.nclat.gov.in"}
)
_HF_AUTH_HOSTS: frozenset[str] = frozenset({"huggingface.co"})

_PARTIES_SPLIT_RE = re.compile(r"\s+(?:v\.|vs\.?|versus)\s+", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b((?:19|20)\d{2})[-/](\d{1,2})[-/](\d{1,2})\b")
_DMY_DATE_RE = re.compile(r"\b(\d{1,2})[-/.](\d{1,2})[-/.]((?:19|20)\d{2})\b")
_CIT_NORM_RE = re.compile(r"\s+")
_TITLE_CLEAN_RE = re.compile(r"[^a-z0-9\s]+")
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")


@dataclass
class BackfillSyncResult:
    """Result summary for any TribunalBackfillFetcher sync stage."""

    stage: str
    record_count: int = 0
    output_path: Path | None = None
    dry_run: bool = False
    fixture: bool = False
    by_category: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    robots_audited: dict[str, str] = field(default_factory=dict)
    iltur_count: int = 0
    nyayaanumana_count: int = 0


class _DisallowAllRobots:
    """Sentinel robots policy when a host returns 401/403 for robots.txt."""

    def can_fetch(self, user_agent: str, url: str) -> bool:
        _ = (user_agent, url)
        return False


class _HtmlTableAndLinkParser(HTMLParser):
    """Stdlib HTML parser extracting table rows (cell text + href) and standalone links."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_table = False
        self._in_row = False
        self._in_cell = False
        self._in_a = False
        self._cur_table: list[list[tuple[str, str | None]]] = []
        self._cur_row: list[tuple[str, str | None]] = []
        self._cur_cell_text: list[str] = []
        self._cur_cell_href: str | None = None
        self._a_href: str | None = None
        self._a_text: list[str] = []
        self.tables: list[list[list[tuple[str, str | None]]]] = []
        self.links: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v.strip() if v else "") for k, v in attrs}
        if t == "table":
            self._in_table = True
            self._cur_table = []
        elif t == "tr" and self._in_table:
            self._in_row = True
            self._cur_row = []
        elif t in ("th", "td") and self._in_row:
            self._in_cell = True
            self._cur_cell_text = []
            self._cur_cell_href = None
        elif t == "a":
            href = attr_map.get("href") or None
            if href and self._in_cell and self._cur_cell_href is None:
                self._cur_cell_href = href
            if href:
                self._in_a = True
                self._a_href = href
                self._a_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "a" and self._in_a:
            if self._a_href:
                self.links.append((self._a_href, " ".join("".join(self._a_text).split())))
            self._in_a = False
            self._a_href = None
        elif t in ("th", "td") and self._in_cell:
            txt = " ".join("".join(self._cur_cell_text).split())
            self._cur_row.append((txt, self._cur_cell_href))
            self._in_cell = False
        elif t == "tr" and self._in_row:
            if self._cur_row:
                self._cur_table.append(self._cur_row)
            self._in_row = False
        elif t == "table" and self._in_table:
            if self._cur_table:
                self.tables.append(self._cur_table)
            self._in_table = False

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cur_cell_text.append(data)
        if self._in_a:
            self._a_text.append(data)


def _validate_url(url: str, *, allowed_hosts: frozenset[str] = _ALLOWED_HOSTS) -> str:
    clean = (url or "").strip()
    if not clean:
        raise ValueError("URL is empty.")
    if len(clean) > MAX_URL_LENGTH:
        raise ValueError(f"URL too long ({len(clean)} chars; max {MAX_URL_LENGTH}).")
    if any(
        ord(ch) < 0x21 or ord(ch) == 0x7F or 0xD800 <= ord(ch) <= 0xDFFF
        for ch in clean
    ):
        raise ValueError(f"URL {clean!r} contains non-printable characters.")
    lower = clean.lower()
    for banned in _BANNED_URI_SUBSTRINGS:
        if banned in lower:
            raise ValueError(f"URL {clean!r} contains banned upstream {banned!r}.")
    try:
        parsed = urlsplit(clean)
        parsed.port  # validate non-numeric / out-of-range ports
        host = parsed.hostname
    except ValueError as exc:
        raise ValueError(f"URL {clean!r} has an invalid host/port: {exc}") from exc
    if parsed.scheme.lower() != "https" or not host:
        raise ValueError(f"URL {clean!r} must use HTTPS with a valid host.")
    if parsed.username or parsed.password:
        raise ValueError(f"URL {clean!r} must not contain userinfo.")
    host = host.lower()
    if len(host) > 253 or any(len(label) > 63 for label in host.split(".")):
        raise ValueError(f"URL {clean!r} has an invalid host name.")
    if host not in allowed_hosts:
        raise ValueError(f"Host {host!r} is not in TribunalBackfillFetcher allowlist.")
    return clean


def _parse_order_date(raw_date: str | None) -> str | None:
    text = (raw_date or "").strip()
    if not text:
        return None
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
    return None


def _split_parties(title: str) -> tuple[str | None, str | None]:
    parts = _PARTIES_SPLIT_RE.split(title.strip(), maxsplit=1)
    if len(parts) == 2:
        pet = parts[0].strip(" ,-") or None
        resp = parts[1].strip(" ,-") or None
        return pet, resp
    return None, None


def _match_header_role(header: str) -> str:
    h = header.strip().lower()
    if "case no" in h or "appeal" in h or "company appeal" in h:
        return "case_number"
    if "date" in h:
        return "decision_date"
    if "party" in h or "parties" in h or "title" in h:
        return "title"
    if "section" in h or "act" in h:
        return "act"
    if "court" in h or "bench" in h:
        return "bench"
    if "judge" in h or "order passed by" in h or "coram" in h:
        return "judge"
    if "download" in h or "view" in h or "order" in h:
        return "download"
    if "remark" in h or "status" in h or "disposal" in h:
        return "disposal_nature"
    return "other"


def parse_nclat_orders_html(
    html: str,
    *,
    base_url: str = NCLAT_DAILY_ORDER_URL,
    listing_kind: str = "daily_order",
) -> list[dict[str, Any]]:
    """Parse NCLAT `/daily-order` or `/judgement-data` HTML tables & PDF links."""
    parser = _HtmlTableAndLinkParser()
    parser.feed(html or "")
    records: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    for table in parser.tables:
        if len(table) < 2:
            continue
        header_roles = [_match_header_role(cell_text) for cell_text, _ in table[0]]
        for row in table[1:]:
            if not row:
                continue
            mapped: dict[str, str] = {}
            pdf_href: str | None = None
            for idx, (cell_text, cell_href) in enumerate(row):
                role = header_roles[idx] if idx < len(header_roles) else "other"
                if cell_href and (role == "download" or ".pdf" in cell_href.lower()):
                    pdf_href = cell_href
                if role not in ("other", "download") and cell_text and cell_text.upper() != "NULL":
                    mapped[role] = cell_text

            if not pdf_href:
                continue
            abs_pdf = urljoin(base_url, pdf_href)
            try:
                _validate_url(abs_pdf, allowed_hosts=_NCLAT_ALLOWED_HOSTS)
            except ValueError as exc:
                log.warning("Skipping disallowed NCLAT link %r: %s", abs_pdf, exc)
                continue

            case_no = mapped.get("case_number", "").strip()
            title = mapped.get("title") or case_no or Path(urlsplit(abs_pdf).path).stem
            decision_date = _parse_order_date(mapped.get("decision_date"))
            dedupe_key = (case_no or title, abs_pdf)
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)

            pet, resp = _split_parties(title)
            slug = re.sub(r"[^a-z0-9]+", "-", (case_no or title).lower()).strip("-") or "order"
            year_part = decision_date[:4] if decision_date else "unknown"
            records.append(
                {
                    "case_id": f"trib:nclat:{year_part}:{slug}",
                    "case_number": case_no or None,
                    "title": title,
                    "petitioner": pet,
                    "respondent": resp,
                    "decision_date": decision_date,
                    "bench": mapped.get("bench") or None,
                    "judge": mapped.get("judge") or None,
                    "act": mapped.get("act") or None,
                    "disposal_nature": mapped.get("disposal_nature") or None,
                    "case_type": "Judgment" if listing_kind == "judgment" else "Daily Order",
                    "pdf_url": abs_pdf,
                    "source_url": abs_pdf,
                    "source_id": "nclat_orders",
                    "license_spdx": "IN-S52-1-q",
                    "terms_status": "cleared",
                    "commercial_safe": True,
                }
            )

    if records:
        return records

    # Fallback: standalone direct PDF links (`efiling.nclat.gov.in/upload/...` or `/sites/default/files/...`)
    for href, label in parser.links:
        if ".pdf" not in href.lower():
            continue
        abs_pdf = urljoin(base_url, href)
        try:
            _validate_url(abs_pdf, allowed_hosts=_NCLAT_ALLOWED_HOSTS)
        except ValueError:
            continue
        if ("", abs_pdf) in seen_keys:
            continue
        seen_keys.add(("", abs_pdf))
        title = label or Path(urlsplit(abs_pdf).path).stem
        records.append(
            {
                "case_id": f"trib:nclat:{re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-') or 'order'}",
                "title": title,
                "case_type": "Judgment" if listing_kind == "judgment" else "Daily Order",
                "pdf_url": abs_pdf,
                "source_url": abs_pdf,
                "source_id": "nclat_orders",
                "license_spdx": "IN-S52-1-q",
                "terms_status": "cleared",
                "commercial_safe": True,
            }
        )
    return records


def normalize_case_match_key(
    *,
    title: str | None = None,
    year: int | str | None = None,
    citation: str | None = None,
) -> str:
    """Build a canonical lookup key from citation or `(normalized_title, year)`."""
    cit = _CIT_NORM_RE.sub(" ", (citation or "").strip()).upper()
    if cit:
        return f"cit:{cit}"
    raw_title = (title or "").lower()
    raw_title = re.sub(r"\(retd\.?\)|\(dead\)|through\s+lrs?", " ", raw_title)
    norm_title = _CIT_NORM_RE.sub(" ", _TITLE_CLEAN_RE.sub(" ", raw_title)).strip()
    yr = str(year).strip() if year is not None and str(year).strip() else ""
    return f"title:{norm_title}|year:{yr}" if yr else f"title:{norm_title}"


def load_opennyai_enrichment_map(path: Path | str) -> dict[str, dict[str, Any]]:
    """Load `enrichment.jsonl` into a lookup keyed by citation, exact `(title, year)`, and title."""
    p = Path(path)
    if not p.is_file():
        return {}
    lookup: dict[str, dict[str, Any]] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        rec = json.loads(stripped)
        if not isinstance(rec, dict):
            continue
        for key in (
            str(rec.get("match_key") or "").strip(),
            normalize_case_match_key(citation=rec.get("citation")) if rec.get("citation") else "",
            normalize_case_match_key(title=rec.get("title"), year=rec.get("year"))
            if rec.get("title")
            else "",
            normalize_case_match_key(title=rec.get("title")) if rec.get("title") else "",
        ):
            if key and key not in lookup:
                lookup[key] = rec
    return lookup


def _write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".part")
    try:
        with tmp_path.open("w", encoding="utf-8") as fh:
            for row in rows:
                try:
                    clean = _scrub_surrogates(dict(row))
                    line = json.dumps(clean, ensure_ascii=False, default=str)
                    # Final guard: replace any unencodable code point rather than
                    # aborting the whole file.
                    line = line.encode("utf-8", errors="replace").decode("utf-8")
                except (TypeError, ValueError, UnicodeError) as exc:
                    log.warning("Skipping unserializable row for %s: %s", path.name, exc)
                    continue
                fh.write(line + "\n")
        tmp_path.replace(path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def _read_parquet_bytes(payload: bytes) -> list[dict[str, Any]]:
    with tempfile.NamedTemporaryFile(suffix=".parquet", delete=False) as tmp:
        tmp.write(payload)
        tmp_path = Path(tmp.name)
    con = duckdb.connect(":memory:")
    try:
        escaped = str(tmp_path).replace("'", "''")
        cur = con.execute(f"SELECT * FROM read_parquet('{escaped}')")
        cols = [desc[0] for desc in (cur.description or ())]
        return [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
    finally:
        con.close()
        tmp_path.unlink(missing_ok=True)


def _decode_structured_payload(filename: str, payload: bytes) -> list[dict[str, Any]]:
    lower = filename.lower()
    if lower.endswith(".parquet"):
        return _read_parquet_bytes(payload)
    if lower.endswith(".jsonl"):
        out: list[dict[str, Any]] = []
        for line in payload.decode("utf-8", errors="replace").splitlines():
            s = line.strip()
            if s:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    out.append(obj)
        return out
    if lower.endswith(".json"):
        parsed = json.loads(payload.decode("utf-8", errors="replace"))
        if isinstance(parsed, list):
            return [dict(x) for x in parsed if isinstance(x, dict)]
        if isinstance(parsed, dict):
            for key in ("rows", "records", "data", "items", "cases"):
                val = parsed.get(key)
                if isinstance(val, list):
                    return [dict(x) for x in val if isinstance(x, dict)]
            return [parsed]
        return []
    if lower.endswith(".csv"):
        reader = csv.DictReader(io.StringIO(payload.decode("utf-8", errors="replace")))
        return [dict(r) for r in reader]
    if lower.endswith(".zip"):
        zip_out: list[dict[str, Any]] = []
        total_bytes = 0
        member_count = 0
        with zipfile.ZipFile(io.BytesIO(payload), "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                member_count += 1
                if member_count > MAX_ARCHIVE_MEMBERS:
                    raise ValueError(
                        f"Nested zip has too many members (> {MAX_ARCHIVE_MEMBERS})"
                    )
                rel = Path(member.filename)
                if rel.is_absolute() or ".." in rel.parts:
                    raise ValueError(f"Unsafe zip member path {member.filename!r}")
                if rel.suffix.lower() not in {".parquet", ".json", ".jsonl", ".csv"}:
                    continue
                declared = int(member.file_size)
                if declared > MAX_ARCHIVE_MEMBER_BYTES:
                    raise ValueError(
                        f"Nested zip member {member.filename!r} declares {declared} "
                        f"uncompressed bytes (> {MAX_ARCHIVE_MEMBER_BYTES})"
                    )
                if declared > 0:
                    compress_size = int(member.compress_size)
                    if compress_size <= 0 or declared / compress_size > MAX_ARCHIVE_RATIO:
                        raise ValueError(
                            f"Nested zip member {member.filename!r} exceeds compression "
                            f"ratio cap ({MAX_ARCHIVE_RATIO})"
                        )
                if total_bytes + declared > MAX_ARCHIVE_TOTAL_BYTES:
                    raise ValueError(
                        "Nested zip exceeds total uncompressed byte cap "
                        f"({MAX_ARCHIVE_TOTAL_BYTES})"
                    )
                buf = bytearray()
                with zf.open(member, "r") as src:
                    while chunk := src.read(65536):
                        buf.extend(chunk)
                        if len(buf) > MAX_ARCHIVE_MEMBER_BYTES:
                            raise ValueError(
                                f"Nested zip member {member.filename!r} exceeded "
                                f"per-member uncompressed cap ({MAX_ARCHIVE_MEMBER_BYTES})"
                            )
                        if total_bytes + len(buf) > MAX_ARCHIVE_TOTAL_BYTES:
                            raise ValueError(
                                "Nested zip exceeded total uncompressed byte cap "
                                f"({MAX_ARCHIVE_TOTAL_BYTES})"
                            )
                total_bytes += len(buf)
                zip_out.extend(_decode_structured_payload(rel.name, bytes(buf)))
        return zip_out
    return []


def _build_tribunal_alias_map() -> dict[str, str]:
    aliases: dict[str, str] = {}
    for entry in load_courts_yaml():
        if entry.get("tier") != "tribunal":
            continue
        code = str(entry.get("court_code") or "").strip().upper()
        name = str(entry.get("court_name") or "").strip().lower()
        if code:
            aliases[code.lower()] = code
        if name:
            aliases[name] = code
        for alias in entry.get("aliases") or []:
            a = str(alias).strip().lower()
            if a:
                aliases[a] = code
    return aliases


def _extract_ner_and_roles(raw_rows: Sequence[Mapping[str, Any]], *, kind: str, source_dataset: str, license_spdx: str, source_url: str) -> list[dict[str, Any]]:
    """Aggregate LabelStudio / HF OpenNyAI NER, rhetorical roles & outcome metadata per case."""
    by_key: dict[str, dict[str, Any]] = {}

    for idx, row in enumerate(raw_rows, start=1):
        raw_data = row.get("data")
        data_obj: Mapping[str, Any] = raw_data if isinstance(raw_data, Mapping) else {}
        text = str(row.get("text") or data_obj.get("text") or "").strip()
        title = str(row.get("case_title") or row.get("title") or data_obj.get("title") or "").strip()
        citation = str(row.get("citation") or data_obj.get("citation") or "").strip() or None
        year = row.get("year") or data_obj.get("year")
        if year is None and text:
            m_yr = _YEAR_RE.search(text)
            year = int(m_yr.group(1)) if m_yr else None
        if not title and text:
            first_line = text.splitlines()[0][:140].strip()
            if " v. " in first_line.lower() or " vs " in first_line.lower():
                title = re.split(r"\(\d{4}\)", first_line, maxsplit=1)[0].strip()
            else:
                title = f"opennyai:{source_dataset}:{row.get('id') or idx}"

        match_key = normalize_case_match_key(title=title, year=year, citation=citation)
        bucket = by_key.setdefault(
            match_key,
            {
                "match_key": match_key,
                "normalized_title": normalize_case_match_key(title=title).removeprefix("title:"),
                "title": title,
                "year": safe_int(year),
                "citation": citation,
                "ner_entities": defaultdict(list),
                "rhetorical_roles": defaultdict(list),
                "outcome": None,
                "source_dataset": source_dataset,
                "source_url": source_url,
                "license_spdx": license_spdx,
                "terms_status": "cleared" if license_spdx in ("MIT", "Apache-2.0") else "attribution_required",
                "commercial_safe": True,
            },
        )
        if row.get("outcome") or row.get("label"):
            bucket["outcome"] = str(row.get("outcome") or row.get("label")).strip()

        # Direct dict fields (`ner_entities`, `rhetorical_roles`)
        raw_ner = row.get("ner_entities")
        if isinstance(raw_ner, Mapping):
            for ent_lbl, vals in raw_ner.items():
                for v in (vals if isinstance(vals, list) else [vals]):
                    if str(v).strip() and str(v).strip() not in bucket["ner_entities"][str(ent_lbl)]:
                        bucket["ner_entities"][str(ent_lbl)].append(str(v).strip())
        raw_rr = row.get("rhetorical_roles")
        if isinstance(raw_rr, Mapping):
            for role_lbl, vals in raw_rr.items():
                for v in (vals if isinstance(vals, list) else [vals]):
                    if str(v).strip():
                        bucket["rhetorical_roles"][str(role_lbl)].append(str(v).strip())

        # LabelStudio `annotations` format used in EkStep / OpenNyAI JSONs
        raw_anns = row.get("annotations")
        anns: list[Any] = raw_anns if isinstance(raw_anns, list) else []
        for ann in anns:
            if not isinstance(ann, Mapping):
                continue
            raw_res = ann.get("result")
            results: list[Any] = raw_res if isinstance(raw_res, list) else []
            for item in results:
                if not isinstance(item, Mapping):
                    continue
                raw_val = item.get("value")
                val: Mapping[str, Any] = raw_val if isinstance(raw_val, Mapping) else {}
                snippet = str(val.get("text") or "").strip()
                raw_labels = val.get("labels")
                labels: list[Any] = raw_labels if isinstance(raw_labels, list) else []
                for lbl in labels:
                    lbl_s = str(lbl).strip()
                    if not lbl_s or not snippet:
                        continue
                    target = bucket["rhetorical_roles"] if kind == "rhetorical_roles" else bucket["ner_entities"]
                    if snippet not in target[lbl_s]:
                        target[lbl_s].append(snippet)

    out: list[dict[str, Any]] = []
    for entry in by_key.values():
        entry["ner_entities"] = dict(entry["ner_entities"])
        entry["rhetorical_roles"] = dict(entry["rhetorical_roles"])
        out.append(entry)
    return out


def _is_permanent_connect_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (socket.gaierror, ssl.SSLCertVerificationError)):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _hf_dataset_id_from_uri(uri: str) -> str | None:
    """Extract ``owner/name`` from a ``huggingface.co/datasets/...`` URI."""
    marker = "/datasets/"
    path = urlsplit(uri).path
    idx = path.find(marker)
    if idx < 0:
        return None
    parts = [part for part in path[idx + len(marker) :].split("/") if part]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return None


def _github_repo_key(url: str) -> str:
    """Return ``github:owner/repo`` for a raw.githubusercontent.com URL."""
    segments = [seg for seg in urlsplit(url).path.split("/") if seg]
    if len(segments) < 2:
        return "github:unknown"
    return f"github:{segments[0]}/{segments[1]}"


class TribunalBackfillFetcher:
    """Fault-isolated fetcher for NCLAT orders, overthelex, IL-TUR/NyayaAnumana, and OpenNyAI."""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 15.0,
        user_agent: str = DEFAULT_USER_AGENT,
        hf_token: str | None = None,
        max_pdfs: int = 25,
        max_retries: int = 2,
        retry_backoff_s: float = 1.0,
        lockfile: Lockfile | Path | str | None = None,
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
        self.hf_token = hf_token if hf_token is not None else (os.environ.get("HF_TOKEN") or "")
        self.max_pdfs = max(1, int(max_pdfs))
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))
        self._robots_cache: dict[str, RobotFileParser | _DisallowAllRobots | None] = {}
        self.robots_audited: dict[str, str] = {}
        # The lockfile is the trust root for immutable revisions and per-file
        # digests. An explicit lockfile always enforces; otherwise enforce for
        # real network transports and skip for test doubles (MockTransport).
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
        self._dataset_revisions_cache: dict[str, str] | None = None
        self._file_pins_cache: dict[str, str] | None = None

    def _revision_map(self) -> dict[str, str]:
        if self._dataset_revisions_cache is None:
            revisions: dict[str, str] = {}
            if self._lockfile is not None:
                for src in self._lockfile.sources:
                    if src.revision:
                        dataset = _hf_dataset_id_from_uri(src.uri)
                        if dataset:
                            revisions.setdefault(dataset, src.revision)
                    for key, value in src.dataset_revisions.items():
                        if key and value:
                            revisions[key] = value
            self._dataset_revisions_cache = revisions
        return self._dataset_revisions_cache

    def _file_pin_map(self) -> dict[str, str]:
        if self._file_pins_cache is None:
            pins: dict[str, str] = {}
            if self._lockfile is not None:
                for src in self._lockfile.sources:
                    for key, value in src.file_sha256.items():
                        if key and value:
                            pins[key] = value
            self._file_pins_cache = pins
        return self._file_pins_cache

    def _revision_for(self, dataset_id: str) -> str | None:
        """Return the pinned immutable revision, or ``None`` when not enforcing."""
        if not self._pins_enforced:
            return None
        revision = self._revision_map().get(dataset_id)
        if not revision:
            raise ValueError(
                f"No immutable revision pinned for {dataset_id!r} in sources.lock.yaml; "
                "refusing to fetch the mutable 'main' branch."
            )
        return revision

    def _hf_url(self, dataset_id: str, rel_path: str) -> str:
        revision = self._revision_for(dataset_id)
        ref = revision or "main"
        return f"https://huggingface.co/datasets/{dataset_id}/resolve/{ref}/{rel_path}"

    def _pinned_github_url(self, url: str) -> str:
        if not self._pins_enforced:
            return url
        parsed = urlsplit(url)
        segments = [seg for seg in parsed.path.split("/") if seg]
        if len(segments) < 3:
            raise ValueError(f"Malformed GitHub raw URL {url!r}")
        repo_key = f"github:{segments[0]}/{segments[1]}"
        revision = self._revision_map().get(repo_key)
        if not revision:
            raise ValueError(
                f"No immutable commit pinned for {repo_key!r} in sources.lock.yaml; "
                "refusing to fetch the mutable 'main' branch."
            )
        new_path = "/" + "/".join([segments[0], segments[1], revision, *segments[3:]])
        return urlunsplit((parsed.scheme, parsed.netloc, new_path, parsed.query, parsed.fragment))

    def _pinned_sha_for(self, dataset_id: str, rel_path: str) -> str | None:
        if not self._pins_enforced:
            return None
        pins = self._file_pin_map()
        candidates = (
            f"{dataset_id}/{rel_path}",
            rel_path,
            Path(rel_path).name,
        )
        for key in candidates:
            value = pins.get(key)
            if value:
                return value
        return None

    def _verify_content_pin(
        self, dataset_id: str, rel_path: str, content: bytes
    ) -> None:
        expected = self._pinned_sha_for(dataset_id, rel_path)
        if not expected:
            return
        actual = hashlib.sha256(content).hexdigest()
        if actual.lower() != expected.strip().lower():
            raise ValueError(
                f"SHA-256 mismatch for {dataset_id}/{rel_path}: "
                f"expected {expected}, got {actual}"
            )

    def _client(self) -> httpx.Client:
        return httpx.Client(
            timeout=self.timeout,
            follow_redirects=False,
            transport=self._transport,
        )

    def _audit_robots(self, client: httpx.Client, url: str) -> bool:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        if host not in self._robots_cache:
            robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
            try:
                status, body = self._fetch_robots_body(client, robots_url)
                if status == 200:
                    rp = RobotFileParser()
                    rp.set_url(robots_url)
                    rp.parse(body.decode("utf-8", errors="replace").splitlines())
                    self._robots_cache[host] = rp
                    self.robots_audited[host] = "200"
                elif status in (401, 403):
                    self._robots_cache[host] = _DisallowAllRobots()
                    self.robots_audited[host] = str(status)
                elif status in (404, 410):
                    # No robots.txt is the standard "no restrictions" case.
                    self._robots_cache[host] = None
                    self.robots_audited[host] = str(status)
                else:
                    self._robots_cache[host] = _DisallowAllRobots()
                    self.robots_audited[host] = str(status)
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError) as exc:
                self._robots_cache[host] = _DisallowAllRobots()
                self.robots_audited[host] = f"error:{type(exc).__name__}"

        policy = self._robots_cache[host]
        return True if policy is None else bool(policy.can_fetch(self.user_agent, url))

    def _fetch_robots_body(
        self,
        client: httpx.Client,
        robots_url: str,
        *,
        max_bytes: int = MAX_ROBOTS_BYTES,
    ) -> tuple[int, bytes]:
        """Stream ``robots.txt`` with a hard cap on decoded body bytes."""
        with client.stream("GET", robots_url, headers={"User-Agent": self.user_agent}) as resp:
            if resp.status_code != 200:
                return resp.status_code, b""
            cl_raw = (resp.headers.get("Content-Length") or "").strip()
            if cl_raw.isdigit() and int(cl_raw) > max_bytes:
                raise ValueError(f"robots.txt from {robots_url} exceeded {max_bytes} bytes")
            buf = bytearray()
            for chunk in resp.iter_bytes(chunk_size=65536):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError(f"robots.txt from {robots_url} exceeded {max_bytes} bytes")
            return resp.status_code, bytes(buf)

    def _stream_checked_once(
        self,
        client: httpx.Client,
        url: str,
        *,
        allowed_hosts: frozenset[str],
        check_robots: bool,
        max_bytes: int,
    ) -> httpx.Response:
        current = _validate_url(url, allowed_hosts=allowed_hosts)
        for _ in range(5):
            if check_robots and not self._audit_robots(client, current):
                raise PermissionError(f"Disallowed by robots.txt: {current}")
            host = (urlsplit(current).hostname or "").lower()
            headers = {"User-Agent": self.user_agent}
            if self.hf_token and host in _HF_AUTH_HOSTS:
                headers["Authorization"] = f"Bearer {self.hf_token}"
            with client.stream("GET", current, headers=headers) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location")
                    if not loc:
                        raise ValueError(f"Redirect missing Location for {current}")
                    current = _validate_url(urljoin(current, loc), allowed_hosts=allowed_hosts)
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

    def _get_checked(
        self,
        client: httpx.Client,
        url: str,
        *,
        allowed_hosts: frozenset[str] = _ALLOWED_HOSTS,
        check_robots: bool = False,
        max_bytes: int = MAX_DOWNLOAD_BYTES,
    ) -> httpx.Response:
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
                    allowed_hosts=allowed_hosts,
                    check_robots=check_robots,
                    max_bytes=max_bytes,
                )
            except (PermissionError, ValueError, ssl.SSLError, httpx.InvalidURL):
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
                        # Untrusted Retry-After is capped so a hostile upstream
                        # cannot stall the whole sync.
                        delay = max(delay, min(float(ra), MAX_RETRY_SLEEP_S))
                    except ValueError:
                        pass
                if delay > 0:
                    time.sleep(delay)
        raise RuntimeError(f"Unreachable retry loop exit for {url!r}")  # pragma: no cover

    def _list_hf_files(self, client: httpx.Client, dataset_id: str) -> list[str]:
        api_url = f"https://huggingface.co/api/datasets/{dataset_id}"
        resp = self._get_checked(client, api_url)
        payload = resp.json()
        siblings = payload.get("siblings") if isinstance(payload, dict) else None
        if not isinstance(siblings, list):
            return []
        return [str(s["rfilename"]) for s in siblings if isinstance(s, dict) and s.get("rfilename")]

    # ------------------------------------------------------------------
    # 1. NCLAT CAPTCHA-free daily orders & judgments
    # ------------------------------------------------------------------
    def sync_nclat_orders(
        self,
        work_dir: Path | str,
        *,
        urls: Sequence[str] | None = None,
        extract_pdfs: bool = True,
        max_pdfs: int | None = None,
        dry_run: bool = False,
        fixture: bool = False,
    ) -> BackfillSyncResult:
        out_path = Path(work_dir) / "raw" / "nclat_orders" / "nclat_orders.jsonl"
        if dry_run:
            return BackfillSyncResult(stage="nclat_orders", output_path=out_path, dry_run=True)

        if fixture:
            raw_rows = [
                {
                    "case_id": "trib:nclat:2025:412",
                    "case_number": "Comp. App. (AT) (Ins) No. 412/2025",
                    "title": "Omega Lenders v. Sigma Infra Pvt Ltd",
                    "petitioner": "Omega Lenders",
                    "respondent": "Sigma Infra Pvt Ltd",
                    "decision_date": "2025-11-10",
                    "bench": "Principal Bench",
                    "judge": "Justice Ashok Bhushan",
                    "act": "Insolvency and Bankruptcy Code, 2016",
                    "text": "1. Appeal under Section 61 IBC dismissed upholding CoC commercial wisdom.",
                    "pdf_url": "https://efiling.nclat.gov.in/upload/order_412_2025.pdf",
                    "source_url": "https://nclat.nic.in/daily-order",
                    "source_id": "nclat_orders",
                    "license_spdx": "IN-S52-1-q",
                    "terms_status": "cleared",
                    "commercial_safe": True,
                }
            ]
            norm_rows = [normalize_tribunal_order_record(r, forum_code="NCLAT") for r in raw_rows]
            for norm, raw in zip(norm_rows, raw_rows, strict=True):
                norm["pdf_url"] = raw["pdf_url"]
            _write_jsonl(out_path, norm_rows)
            return BackfillSyncResult(
                stage="nclat_orders",
                record_count=len(norm_rows),
                output_path=out_path,
                fixture=True,
                by_category={"NCLAT": len(norm_rows)},
            )

        target_urls = list(urls) if urls is not None else list(NCLAT_DEFAULT_URLS)
        pdf_budget = self.max_pdfs if max_pdfs is None else max(0, int(max_pdfs))
        errors: dict[str, str] = {}
        parsed_rows: list[dict[str, Any]] = []

        with self._client() as client:
            for listing_url in target_urls:
                kind = "judgment" if "judgement" in listing_url.lower() else "daily_order"
                try:
                    resp = self._get_checked(
                        client,
                        listing_url,
                        allowed_hosts=_NCLAT_ALLOWED_HOSTS,
                        check_robots=True,
                    )
                    parsed_rows.extend(
                        parse_nclat_orders_html(resp.text, base_url=listing_url, listing_kind=kind)
                    )
                except (httpx.HTTPError, httpx.InvalidURL, PermissionError, ValueError, TypeError, OSError) as exc:
                    log.warning("NCLAT listing %s skipped: %s", listing_url, exc)
                    errors[listing_url] = str(exc)

            pdf_extracted = 0
            normalized: list[dict[str, Any]] = []
            for row in parsed_rows:
                pdf_url = str(row.get("pdf_url") or "")
                extracted_text = ""
                if extract_pdfs and pdf_url and pdf_extracted < pdf_budget:
                    try:
                        pdf_resp = self._get_checked(
                            client,
                            pdf_url,
                            allowed_hosts=_NCLAT_ALLOWED_HOSTS,
                            check_robots=True,
                            max_bytes=MAX_PDF_BYTES,
                        )
                        pdf_extracted += 1
                        if pdf_resp.content.startswith(b"%PDF-"):
                            pdf_res = extract_pdf_bytes(pdf_resp.content)
                            extracted_text = pdf_res.full_text.strip()
                    except (
                        httpx.HTTPError,
                        httpx.InvalidURL,
                        PermissionError,
                        PdfExtractionError,
                        ValueError,
                        TypeError,
                        OSError,
                    ) as exc:
                        log.warning("NCLAT PDF %s failed: %s", pdf_url, exc)
                        errors[pdf_url] = str(exc)

                row_payload = dict(row)
                row_payload["text"] = extracted_text or (
                    f"{row.get('title', '')}. Case No: {row.get('case_number') or 'N/A'}. "
                    f"Bench: {row.get('bench') or 'NCLAT'}."
                )
                row_payload["source_id"] = "nclat_orders"
                row_payload["license_spdx"] = "IN-S52-1-q"
                row_payload["terms_status"] = "cleared"
                row_payload["commercial_safe"] = True
                norm = normalize_tribunal_order_record(row_payload, forum_code="NCLAT")
                if pdf_url:
                    norm["pdf_url"] = pdf_url
                if not norm["blocked_by_publication_ban"]:
                    normalized.append(norm)

        if normalized:
            _write_jsonl(out_path, normalized)
        return BackfillSyncResult(
            stage="nclat_orders",
            record_count=len(normalized),
            output_path=out_path if normalized else None,
            by_category={"NCLAT": len(normalized)},
            errors=errors,
            robots_audited=dict(self.robots_audited),
        )

    # ------------------------------------------------------------------
    # 2. Ungated HuggingFace decisions (`overthelex/indian-court-decisions`)
    # ------------------------------------------------------------------
    def sync_overthelex_decisions(
        self,
        work_dir: Path | str,
        *,
        split_files: Sequence[str] | None = None,
        max_rows_per_split: int | None = None,
        dry_run: bool = False,
        fixture: bool = False,
    ) -> BackfillSyncResult:
        out_path = Path(work_dir) / "raw" / "overthelex_decisions" / "overthelex_decisions.jsonl"
        if dry_run:
            return BackfillSyncResult(stage="overthelex_decisions", output_path=out_path, dry_run=True)

        if fixture:
            fixture_rows = [
                {
                    "case_id": "overthelex:sc:2024:1",
                    "tier": "sc",
                    "court_code": "SC",
                    "court_name": "Supreme Court of India",
                    "title": "Sample Appellant v. Union of India",
                    "year": 2024,
                    "decision_date": "2024-04-02",
                    "text": "1. Sample overthelex CC-BY-4.0 Supreme Court decision.",
                },
                {
                    "case_id": "overthelex:nclat:2024:2",
                    "tier": "tribunal",
                    "forum_code": "NCLAT",
                    "court_code": "NCLAT",
                    "court_name": "National Company Law Appellate Tribunal",
                    "title": "Creditor v. Debtor Pvt Ltd",
                    "year": 2024,
                    "decision_date": "2024-05-09",
                    "text": "1. Sample overthelex CC-BY-4.0 NCLAT decision.",
                },
            ]
            normalized = [self._normalize_overthelex_row(r, split_path="fixture", trib_aliases=_build_tribunal_alias_map()) for r in fixture_rows]
            _write_jsonl(out_path, normalized)
            return BackfillSyncResult(
                stage="overthelex_decisions",
                record_count=len(normalized),
                output_path=out_path,
                fixture=True,
                by_category={"sc": 1, "tribunal": 1},
            )

        trib_aliases = _build_tribunal_alias_map()
        errors: dict[str, str] = {}
        normalized_all: list[dict[str, Any]] = []
        counts: dict[str, int] = defaultdict(int)

        with self._client() as client:
            if split_files is not None:
                files = list(split_files)
            else:
                try:
                    files = [
                        f
                        for f in self._list_hf_files(client, OVERTHELEX_DATASET_ID)
                        if f.lower().endswith((".parquet", ".json", ".jsonl"))
                    ]
                except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, OSError) as exc:
                    errors[OVERTHELEX_DATASET_ID] = str(exc)
                    return BackfillSyncResult(
                        stage="overthelex_decisions",
                        errors=errors,
                    )

            for rel_path in files:
                url = self._hf_url(OVERTHELEX_DATASET_ID, rel_path)
                try:
                    resp = self._get_checked(client, url)
                    self._verify_content_pin(OVERTHELEX_DATASET_ID, rel_path, resp.content)
                    rows = _decode_structured_payload(rel_path, resp.content)
                    if max_rows_per_split is not None:
                        rows = rows[: max(0, int(max_rows_per_split))]
                    for row in rows:
                        norm = self._normalize_overthelex_row(
                            row, split_path=rel_path, trib_aliases=trib_aliases, source_url=url
                        )
                        if not norm.get("blocked_by_publication_ban"):
                            normalized_all.append(norm)
                            counts[str(norm["tier"])] += 1
                except (
                    httpx.HTTPError,
                    httpx.InvalidURL,
                    ValueError,
                    TypeError,
                    OSError,
                    duckdb.Error,
                ) as exc:
                    log.warning("overthelex split %s failed: %s", rel_path, exc)
                    errors[rel_path] = str(exc)

        if normalized_all:
            _write_jsonl(out_path, normalized_all)
        return BackfillSyncResult(
            stage="overthelex_decisions",
            record_count=len(normalized_all),
            output_path=out_path if normalized_all else None,
            by_category=dict(counts),
            errors=errors,
        )

    @staticmethod
    def _normalize_overthelex_row(
        row: Mapping[str, Any],
        *,
        split_path: str,
        trib_aliases: Mapping[str, str],
        source_url: str = f"https://huggingface.co/datasets/{OVERTHELEX_DATASET_ID}",
    ) -> dict[str, Any]:
        cc = str(row.get("court_code") or "").strip().lower()
        cn = str(row.get("court_name") or "").strip().lower()
        sp = split_path.lower()
        forum = trib_aliases.get(cc) or trib_aliases.get(cn)
        if not forum and "tribunal" in sp:
            for alias, code in trib_aliases.items():
                if alias in sp:
                    forum = code
                    break

        text_raw = str(row.get("full_text") or row.get("text") or "").strip()
        if forum:
            payload = dict(row)
            payload["text"] = text_raw or str(row.get("title") or "")
            payload["source_url"] = str(row.get("source_url") or source_url)
            payload["source_id"] = "overthelex_indian_court_decisions"
            payload["license_spdx"] = "CC-BY-4.0"
            payload["terms_status"] = "attribution_required"
            payload["commercial_safe"] = True
            return normalize_tribunal_order_record(payload, forum_code=forum)

        tier = "sc" if ("supreme" in sp or cc in ("sc", "sci") or "supreme court" in cn) else "hc"
        case_id = str(row.get("case_id") or row.get("cnr") or "").strip()
        if not case_id:
            digest = hashlib.sha256(f"{split_path}:{row.get('title','')}:{text_raw[:80]}".encode()).hexdigest()[:12]
            case_id = f"overthelex:{tier}:{row.get('year') or '0'}:{digest}"
        title = str(row.get("title") or case_id).strip()
        norm_title = normalize_legal_record(title, doc_id=case_id, metadata=row)
        norm_text = normalize_legal_record(text_raw or title, doc_id=case_id, metadata=row)
        return {
            "case_id": case_id,
            "tier": tier,
            "cnr": row.get("cnr"),
            "court_code": str(row.get("court_code") or ("SC" if tier == "sc" else "HC")),
            "court_name": str(row.get("court_name") or ("Supreme Court of India" if tier == "sc" else "High Court")),
            "bench": row.get("bench"),
            "title": norm_title.cleaned_text,
            "petitioner": row.get("petitioner"),
            "respondent": row.get("respondent"),
            "judge": row.get("judge"),
            "decision_date": row.get("decision_date"),
            "year": safe_int(row.get("year")),
            "disposal_nature": row.get("disposal_nature_normalized") or row.get("disposal_nature"),
            "case_type": row.get("case_type"),
            "text": norm_text.cleaned_text,
            "text_sha256": norm_text.text_sha256,
            "source_id": "overthelex_indian_court_decisions",
            "source_url": str(row.get("source_url") or source_url),
            "license_spdx": "CC-BY-4.0",
            "terms_status": "attribution_required",
            "commercial_safe": True,
            "blocked_by_publication_ban": norm_title.blocked_by_publication_ban or norm_text.blocked_by_publication_ban,
        }

    # ------------------------------------------------------------------
    # 3. Non-Commercial Academic Pack (`IL-TUR` + `NyayaAnumana`)
    # ------------------------------------------------------------------
    def sync_iltur_and_nyayaanumana(
        self,
        work_dir: Path | str,
        *,
        iltur_splits: Sequence[str] = ILTUR_PREFIXES,
        max_rows_per_split: int | None = None,
        dry_run: bool = False,
        fixture: bool = False,
    ) -> BackfillSyncResult:
        base = Path(work_dir)
        iltur_out = base / "raw" / "ildc" / "iltur_ildc.jsonl"
        nyaya_out = base / "raw" / "nyayaanumana" / "nyayaanumana.jsonl"

        if dry_run:
            return BackfillSyncResult(stage="academic_pack", output_path=iltur_out, dry_run=True)

        if fixture:
            iltur_rows = [
                self._normalize_iltur_row(
                    {
                        "id": "iltur_bail_fixture_1",
                        "title": "Sample Petitioner v. State",
                        "text": "1. IL-TUR bail benchmark record under CC-BY-NC-SA-4.0.",
                        "year": 2021,
                    },
                    split_path="bail/dev_all-00000-of-00001.parquet",
                    idx=1,
                )
            ]
            nyaya_rows = [
                self._normalize_nyayaanumana_row(
                    {
                        "id": "nyayaanumana_fixture_1",
                        "title": "State v. Sample Accused",
                        "text": "1. NyayaAnumana legal judgment prediction record under Apache-2.0.",
                        "year": 2022,
                    },
                    dataset_id=NYAYAANUMANA_DATASET_IDS[0],
                    idx=1,
                )
            ]
            _write_jsonl(iltur_out, iltur_rows)
            _write_jsonl(nyaya_out, nyaya_rows)
            return BackfillSyncResult(
                stage="academic_pack",
                record_count=len(iltur_rows) + len(nyaya_rows),
                output_path=iltur_out,
                fixture=True,
                iltur_count=len(iltur_rows),
                nyayaanumana_count=len(nyaya_rows),
                by_category={"ildc_iltur": len(iltur_rows), "nyayaanumana": len(nyaya_rows)},
            )

        errors: dict[str, str] = {}
        iltur_rows = []
        nyaya_rows = []
        wanted_prefixes = tuple(p.lower() for p in iltur_splits)

        with self._client() as client:
            # 3a. Exploration-Lab/IL-TUR (CC-BY-NC-SA-4.0 -> commercial_safe=False, source_id="ildc")
            try:
                all_files = self._list_hf_files(client, ILTUR_DATASET_ID)
                target_files = [
                    f
                    for f in all_files
                    if f.lower().endswith((".parquet", ".json", ".jsonl"))
                    and f.lower().startswith(wanted_prefixes)
                ]
                for rel_path in target_files:
                    url = self._hf_url(ILTUR_DATASET_ID, rel_path)
                    try:
                        resp = self._get_checked(client, url)
                        self._verify_content_pin(ILTUR_DATASET_ID, rel_path, resp.content)
                        raw = _decode_structured_payload(rel_path, resp.content)
                        if max_rows_per_split is not None:
                            raw = raw[: max(0, int(max_rows_per_split))]
                        for idx, row in enumerate(raw, start=1):
                            norm = self._normalize_iltur_row(row, split_path=rel_path, idx=idx, source_url=url)
                            if not norm["blocked_by_publication_ban"]:
                                iltur_rows.append(norm)
                    except (
                        httpx.HTTPError,
                        httpx.InvalidURL,
                        ValueError,
                        TypeError,
                        OSError,
                        duckdb.Error,
                    ) as exc:
                        log.warning("IL-TUR split %s skipped (HF gated/unavailable): %s", rel_path, exc)
                        errors[f"{ILTUR_DATASET_ID}/{rel_path}"] = str(exc)
            except (
                httpx.HTTPError,
                httpx.InvalidURL,
                ValueError,
                TypeError,
                OSError,
            ) as exc:
                log.warning("IL-TUR listing failed: %s", exc)
                errors[ILTUR_DATASET_ID] = str(exc)

            # 3b. L-NLProc/NyayaAnumana-* (Apache-2.0)
            for ds_id in NYAYAANUMANA_DATASET_IDS:
                try:
                    files = [
                        f
                        for f in self._list_hf_files(client, ds_id)
                        if f.lower().endswith((".parquet", ".json", ".jsonl", ".csv", ".zip"))
                    ]
                    for rel_path in files:
                        url = self._hf_url(ds_id, rel_path)
                        try:
                            resp = self._get_checked(client, url)
                            self._verify_content_pin(ds_id, rel_path, resp.content)
                            raw = _decode_structured_payload(rel_path, resp.content)
                            if max_rows_per_split is not None:
                                raw = raw[: max(0, int(max_rows_per_split))]
                            for idx, row in enumerate(raw, start=1):
                                norm = self._normalize_nyayaanumana_row(
                                    row, dataset_id=ds_id, idx=idx, source_url=url
                                )
                                if not norm["blocked_by_publication_ban"]:
                                    nyaya_rows.append(norm)
                        except (
                            httpx.HTTPError,
                            httpx.InvalidURL,
                            ValueError,
                            TypeError,
                            OSError,
                            duckdb.Error,
                            zipfile.BadZipFile,
                        ) as exc:
                            log.warning("NyayaAnumana split %s/%s skipped: %s", ds_id, rel_path, exc)
                            errors[f"{ds_id}/{rel_path}"] = str(exc)
                except (
                    httpx.HTTPError,
                    httpx.InvalidURL,
                    ValueError,
                    TypeError,
                    OSError,
                ) as exc:
                    log.warning("NyayaAnumana %s skipped (HF gated/unavailable): %s", ds_id, exc)
                    errors[ds_id] = str(exc)

        if iltur_rows:
            _write_jsonl(iltur_out, iltur_rows)
        if nyaya_rows:
            _write_jsonl(nyaya_out, nyaya_rows)

        return BackfillSyncResult(
            stage="academic_pack",
            record_count=len(iltur_rows) + len(nyaya_rows),
            output_path=iltur_out if iltur_rows else (nyaya_out if nyaya_rows else None),
            iltur_count=len(iltur_rows),
            nyayaanumana_count=len(nyaya_rows),
            by_category={"ildc_iltur": len(iltur_rows), "nyayaanumana": len(nyaya_rows)},
            errors=errors,
        )

    @staticmethod
    def _normalize_iltur_row(
        row: Mapping[str, Any],
        *,
        split_path: str,
        idx: int,
        source_url: str = f"https://huggingface.co/datasets/{ILTUR_DATASET_ID}",
    ) -> dict[str, Any]:
        split_name = split_path.split("/", 1)[0] or "iltur"
        raw_id = str(row.get("case_id") or row.get("id") or f"{split_name}:{idx}").strip()
        case_id = raw_id if raw_id.startswith("ildc:") else f"ildc:iltur:{split_name}:{raw_id}"
        raw_text = str(row.get("text") or row.get("judgment_text") or row.get("facts") or row.get("summary") or "").strip()
        raw_title = str(row.get("title") or row.get("case_name") or case_id).strip()
        nt = normalize_legal_record(raw_title, doc_id=case_id, metadata=row)
        nx = normalize_legal_record(raw_text or raw_title, doc_id=case_id, metadata=row)
        return {
            "case_id": case_id,
            "split": split_name,
            "court_code": "SC",
            "court_name": "Supreme Court of India",
            "title": nt.cleaned_text,
            "year": safe_int(row.get("year")),
            "text": nx.cleaned_text,
            "text_sha256": nx.text_sha256,
            "source_id": "ildc",
            "source_url": source_url,
            "license_spdx": "CC-BY-NC-SA-4.0",
            "terms_status": "non_commercial_only",
            "commercial_safe": False,
            "blocked_by_publication_ban": nt.blocked_by_publication_ban or nx.blocked_by_publication_ban,
        }

    @staticmethod
    def _normalize_nyayaanumana_row(
        row: Mapping[str, Any],
        *,
        dataset_id: str,
        idx: int,
        source_url: str | None = None,
    ) -> dict[str, Any]:
        raw_id = str(row.get("case_id") or row.get("id") or f"nyaya:{idx}").strip()
        case_id = raw_id if raw_id.startswith("nyayaanumana:") else f"nyayaanumana:{raw_id}"
        raw_text = str(row.get("text") or row.get("explanation") or row.get("facts") or "").strip()
        raw_title = str(row.get("title") or row.get("case_name") or case_id).strip()
        nt = normalize_legal_record(raw_title, doc_id=case_id, metadata=row)
        nx = normalize_legal_record(raw_text or raw_title, doc_id=case_id, metadata=row)
        return {
            "case_id": case_id,
            "court_code": "SC",
            "court_name": "Supreme Court of India",
            "title": nt.cleaned_text,
            "year": safe_int(row.get("year")),
            "outcome": str(row.get("label") or row.get("outcome") or "").strip() or None,
            "text": nx.cleaned_text,
            "text_sha256": nx.text_sha256,
            "source_id": "nyayaanumana",
            "source_url": source_url or f"https://huggingface.co/datasets/{dataset_id}",
            "license_spdx": "Apache-2.0",
            "terms_status": "cleared",
            "commercial_safe": True,
            "blocked_by_publication_ban": nt.blocked_by_publication_ban or nx.blocked_by_publication_ban,
        }

    # ------------------------------------------------------------------
    # 4. OpenNyAI Legal NER / Rhetorical Roles / Outcomes enrichment
    # ------------------------------------------------------------------
    def sync_opennyai_enrichment(
        self,
        work_dir: Path | str,
        *,
        max_rows_per_source: int | None = None,
        dry_run: bool = False,
        fixture: bool = False,
    ) -> BackfillSyncResult:
        out_path = Path(work_dir) / "raw" / "opennyai_legal_nlp" / "enrichment.jsonl"
        if dry_run:
            return BackfillSyncResult(stage="opennyai_enrichment", output_path=out_path, dry_run=True)

        if fixture:
            rows = _extract_ner_and_roles(
                [
                    {
                        "case_title": "Justice K.S. Puttaswamy (Retd.) v. Union of India",
                        "year": 2017,
                        "citation": "(2017) 10 SCC 1",
                        "outcome": "Reference answered",
                        "ner_entities": {"PROVISION": ["Article 21"], "STATUTE": ["Constitution of India"]},
                        "rhetorical_roles": {"RATIO": ["Right to privacy is intrinsic to Article 21."]},
                    }
                ],
                kind="rhetorical_roles",
                source_dataset="opennyaiorg/InRhetoricalRoles",
                license_spdx="MIT",
                source_url="https://huggingface.co/datasets/opennyaiorg/InRhetoricalRoles",
            )
            _write_jsonl(out_path, rows)
            return BackfillSyncResult(
                stage="opennyai_enrichment",
                record_count=len(rows),
                output_path=out_path,
                fixture=True,
                by_category={"enrichment_records": len(rows)},
            )

        errors: dict[str, str] = {}
        merged: dict[str, dict[str, Any]] = {}
        hf_failed = False

        def _merge_batch(batch: Iterable[dict[str, Any]]) -> None:
            for item in batch:
                key = str(item["match_key"])
                existing = merged.get(key)
                if existing is None:
                    merged[key] = item
                    continue
                for ent_lbl, vals in item.get("ner_entities", {}).items():
                    cur = existing["ner_entities"].setdefault(ent_lbl, [])
                    for v in vals:
                        if v not in cur:
                            cur.append(v)
                for role_lbl, vals in item.get("rhetorical_roles", {}).items():
                    cur = existing["rhetorical_roles"].setdefault(role_lbl, [])
                    for v in vals:
                        if v not in cur:
                            cur.append(v)
                if not existing.get("outcome") and item.get("outcome"):
                    existing["outcome"] = item["outcome"]
                if not existing.get("citation") and item.get("citation"):
                    existing["citation"] = item["citation"]

        with self._client() as client:
            for ds_id, lic, kind in OPENNYAI_HF_DATASETS:
                try:
                    files = [
                        f
                        for f in self._list_hf_files(client, ds_id)
                        if f.lower().endswith((".parquet", ".json", ".jsonl"))
                    ]
                    for rel_path in files[:3]:
                        url = self._hf_url(ds_id, rel_path)
                        resp = self._get_checked(client, url)
                        self._verify_content_pin(ds_id, rel_path, resp.content)
                        raw = _decode_structured_payload(rel_path, resp.content)
                        if max_rows_per_source is not None:
                            raw = raw[: max(0, int(max_rows_per_source))]
                        _merge_batch(
                            _extract_ner_and_roles(
                                raw, kind=kind, source_dataset=ds_id, license_spdx=lic, source_url=url
                            )
                        )
                except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, OSError, duckdb.Error) as exc:
                    hf_failed = True
                    log.warning("OpenNyAI HF dataset %s unavailable (%s); using GitHub mirror fallback if needed", ds_id, exc)
                    errors[ds_id] = str(exc)

            if hf_failed or not merged:
                for gh_url, lic, kind in OPENNYAI_GITHUB_MIRRORS:
                    try:
                        pinned_url = self._pinned_github_url(gh_url)
                        resp = self._get_checked(client, pinned_url)
                        repo_key = _github_repo_key(gh_url)
                        rel_name = Path(urlsplit(gh_url).path).name
                        self._verify_content_pin(repo_key, rel_name, resp.content)
                        raw = _decode_structured_payload(Path(urlsplit(gh_url).path).name, resp.content)
                        if max_rows_per_source is not None:
                            raw = raw[: max(0, int(max_rows_per_source))]
                        _merge_batch(
                            _extract_ner_and_roles(
                                raw,
                                kind=kind,
                                source_dataset=f"github:{Path(urlsplit(gh_url).path).name}",
                                license_spdx=lic,
                                source_url=pinned_url,
                            )
                        )
                    except (
                        httpx.HTTPError,
                        httpx.InvalidURL,
                        ValueError,
                        TypeError,
                        OSError,
                    ) as exc:
                        log.warning("OpenNyAI GitHub mirror %s failed: %s", gh_url, exc)
                        errors[gh_url] = str(exc)

        final_rows = list(merged.values())
        if final_rows:
            _write_jsonl(out_path, final_rows)
        return BackfillSyncResult(
            stage="opennyai_enrichment",
            record_count=len(final_rows),
            output_path=out_path if final_rows else None,
            by_category={"enrichment_records": len(final_rows)},
            errors=errors,
        )
