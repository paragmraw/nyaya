"""Official 12-Volume Constituent Assembly Debates (CAD) fetcher, parser, and Draft-to-Final Article mapper.

Downloads public-domain Lok Sabha Secretariat / Parliament Digital Library (`eparlib.nic.in`)
Constituent Assembly Debates (167 sittings, 9 Dec 1946 – 24 Jan 1950) from verified Archive.org
items via `SafeHttpFetcher` while respecting `robots.txt`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date as Date
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from ...sanitize import escape_corpus_delimiters, normalize_metadata_text, strip_control_chars
from ..extract.pdf import extract_pdf_bytes
from ..lockfile import (
    DEFAULT_LOCKFILE_PATH,
    Lockfile,
    load_and_validate_lockfile,
    record_source_pin,
    source_pins_required,
    update_source_pins_requested,
)
from ..state import IngestState
from .http import SafeHttpFetcher, SecurityError

log = logging.getLogger("nyaya.ingest.cad_official")

CAD_SOURCE_ID = "cad_debates"
CAD_LICENSE_SPDX = "CC0-1.0"
CAD_DEFAULT_USER_AGENT = "NyayaMCP/2.1 (+https://github.com/nyaya-mcp)"

DEFAULT_CAD_ALLOWED_DOMAINS: tuple[str, ...] = (
    "archive.org",
    "eparlib.sansad.in",
    "eparlib.nic.in",
    "constitutionofindia.net",
)

# Verified Archive.org official Lok Sabha Secretariat (eparlib.nic.in) English volume items
# plus the complete 12-volume Lok Sabha CAD compilation (9 Dec 1946 - 24 Jan 1950).
ARCHIVE_CAD_EPARLIB_VOLUME_ITEMS: dict[str, str] = {
    "I": "eparlib.nic.in.760449",
    "II": "eparlib.nic.in.760458",
    "III": "eparlib.nic.in.760459",
    "IV": "eparlib.nic.in.760460",
    "V": "eparlib.nic.in.760461",
}
ARCHIVE_CAD_ALL_VOLUMES_ITEM = (
    "constituent-assembly-debates-9th-december-1946-24th-january-1950_202601"
)
ARCHIVE_CAD_ALL_VOLUMES_FALLBACK = "ConstituentAssemblyDebates9thDecember1946-24thJanuary1950"

# Canonical Draft Constitution (Feb 1948) -> Final Constitution of India (1950) Article mapping.
DRAFT_TO_FINAL_ARTICLE_MAP: dict[str, str] = {
    "1": "Article 1",
    "2": "Article 2",
    "3": "Article 3",
    "4": "Article 4",
    "5": "Article 5",
    "5A": "Article 6",
    "5AA": "Article 7",
    "5B": "Article 8",
    "5C": "Article 9",
    "6": "Article 10",
    "6A": "Article 11",
    "7": "Article 12",
    "8": "Article 13",
    "9": "Article 15",
    "10": "Article 16",
    "11": "Article 17",
    "12": "Article 18",
    "13": "Article 19",
    "14": "Article 20",
    "15": "Article 21",
    "15A": "Article 22",
    "17": "Article 23",
    "18": "Article 24",
    "19": "Article 25",
    "20": "Article 26",
    "21": "Article 27",
    "22": "Article 28",
    "23": "Article 29",
    "23A": "Article 30",
    "24": "Article 31",
    "25": "Article 32",
    "26": "Article 33",
    "27": "Article 34",
    "28": "Article 35",
    "29": "Article 37",
    "30": "Article 38",
    "31": "Article 39",
    "31A": "Article 40",
    "32": "Article 41",
    "33": "Article 42",
    "34": "Article 43",
    "35": "Article 44",
    "36": "Article 45",
    "37": "Article 46",
    "38": "Article 47",
    "38A": "Article 48",
    "39": "Article 49",
    "39A": "Article 50",
    "40": "Article 51",
    "41": "Article 52",
    "103": "Article 124",
    "112": "Article 136",
    "117": "Article 141",
    "118": "Article 142",
    "121": "Article 145",
    "202": "Article 226",
    "275": "Article 352",
    "278": "Article 356",
    "280": "Article 359",
    "282B": "Article 311",
    "304": "Article 368",
    "306A": "Article 370",
}

FINAL_TO_DRAFT_ARTICLES_MAP: dict[str, list[str]] = {}
for _draft_num, _final_art in DRAFT_TO_FINAL_ARTICLE_MAP.items():
    FINAL_TO_DRAFT_ARTICLES_MAP.setdefault(_final_art, []).append(f"Draft Article {_draft_num}")
# Draft Article 15 also contained the equality clause later split into Article 14.
FINAL_TO_DRAFT_ARTICLES_MAP.setdefault("Article 14", []).append("Draft Article 15")

_MONTHS: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

_SITTING_DATE_TEXT_RE = re.compile(
    r"(?im)^[ \t]*(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+)?"
    r"(\d{1,2})(?:st|nd|rd|th)?\s+"
    r"(January|February|March|April|May|June|July|August|September|October|November|December)"
    r",?\s*(194[6-9]|1950)\b[^\n]*$"
)
_SITTING_DATE_ISO_RE = re.compile(r"(?m)^[ \t]*(194[6-9]-\d{2}-\d{2}|1950-01-\d{2})\b[^\n]*$")

_SPEAKER_LINE_RE = re.compile(
    r"(?m)^[ \t]*"
    r"(?P<speaker>(?:The\s+Hon(?:'ble|ourable)\s+)?[A-Z][A-Za-z.'’\- ]{1,80}?"
    r"(?:\s*\([^)\n]{2,60}\))?)"
    r"\s*:\s*(?P<rest>.*)$"
)
_NON_SPEAKER_PREFIXES = (
    "article",
    "draft article",
    "clause",
    "section",
    "schedule",
    "part ",
    "chapter",
    "note",
    "pages",
    "volume",
    "amendment",
    "resolution",
    "motion",
    "sub-clause",
    "proviso",
    "explanation",
    "constitution reference",
    "http",
    "https",
)
_HONORIFIC_RE = re.compile(
    r"^(?:The\s+Hon(?:'ble|ourable)|Dr\.|Mr\.|Mrs\.|Ms\.|Shri|Smt\.|Shrimati|Pandit|Pt\.|"
    r"Sardar|Prof\.|Professor|Maulana|Acharya|Begum|Sir|Kazi|Chaudhri|Seth|Raja|Maharaja|"
    r"Babu|Lala|Giani|An\s+Hon(?:'ble|ourable)\s+Member|Another\s+Hon(?:'ble|ourable)\s+Member)\b"
)

_ARTICLE_MENTION_RE = re.compile(
    r"(?i)\b(?P<draft>draft\s+)?(?:art(?:icle)?\.?)\s+"
    r"(?P<num>\d{1,3}(?:\s*-\s*[A-Z]{1,2}|[A-Z]{1,2})?)\b"
)
_QUERY_FINAL_ARTICLE_RE = re.compile(
    r"(?i)\barticle\s+(\d{1,3}(?:-[A-Z]{1,2}|[A-Z]{1,2})?)\b"
)
_QUERY_DRAFT_ARTICLE_RE = re.compile(
    r"(?i)\bdraft\s+article\s+(\d{1,3}(?:-[A-Z]{1,2}|[A-Z]{1,2})?)\b"
)

# Canonical 12-volume date boundaries (inclusive) for Lok Sabha CAD edition.
_VOLUME_DATE_RANGES: tuple[tuple[str, str, str], ...] = (
    ("1946-12-09", "1946-12-31", "I"),
    ("1947-01-01", "1947-02-28", "II"),
    ("1947-04-01", "1947-05-31", "III"),
    ("1947-07-01", "1947-07-31", "IV"),
    ("1947-08-01", "1947-08-31", "V"),
    ("1948-01-01", "1948-02-29", "VI"),
    ("1948-11-01", "1949-01-31", "VII"),
    ("1949-05-01", "1949-06-30", "VIII"),
    ("1949-07-01", "1949-09-30", "IX"),
    ("1949-10-01", "1949-10-31", "X"),
    ("1949-11-01", "1949-11-30", "XI"),
    ("1949-12-01", "1950-12-31", "XII"),
)


@dataclass
class CadSyncResult:
    """Summary of syncing Constituent Assembly Debates Volumes I–XII."""

    output_path: Path
    record_count: int
    volumes: list[str]
    dry_run: bool = False
    fixture: bool = False


def normalize_article_number(raw: str) -> str:
    """Normalize an article identifier such as ``'Draft Article 306-A'`` to ``'306A'``."""
    cleaned = re.sub(r"(?i)^\s*(?:draft\s+)?(?:art(?:icle)?\.?)\s*", "", str(raw or "").strip())
    return re.sub(r"[\s\-]+", "", cleaned).upper()


def map_draft_article_to_final(draft_ref: str) -> str | None:
    """Map a Draft Constitution article number/reference to its final Constitution Article."""
    key = normalize_article_number(draft_ref)
    if not key:
        return None
    return DRAFT_TO_FINAL_ARTICLE_MAP.get(key)


def expand_cad_article_query(query: str) -> str:
    """Expand final or draft Constitution article mentions in a search query for FTS recall."""
    q = (query or "").strip()
    if not q:
        return q
    extras: list[str] = []
    seen = {q.lower()}

    for m in _QUERY_DRAFT_ARTICLE_RE.finditer(q):
        mapped = map_draft_article_to_final(m.group(1))
        if mapped and mapped.lower() not in seen:
            extras.append(mapped)
            seen.add(mapped.lower())

    for m in _QUERY_FINAL_ARTICLE_RE.finditer(q):
        # Skip if immediately preceded by 'draft '
        prefix = q[max(0, m.start() - 6) : m.start()].lower()
        if prefix.endswith("draft "):
            continue
        final_art = f"Article {normalize_article_number(m.group(1))}"
        for draft_label in FINAL_TO_DRAFT_ARTICLES_MAP.get(final_art, ()):
            if draft_label.lower() not in seen:
                extras.append(draft_label)
                seen.add(draft_label.lower())

    return f"{q} {' '.join(extras)}" if extras else q


def infer_cad_volume(sitting_date: str, default: str = "VII") -> str:
    """Infer CAD Roman volume (I–XII) from an ISO sitting date."""
    iso = (sitting_date or "").strip()[:10]
    for start, end, vol in _VOLUME_DATE_RANGES:
        if start <= iso <= end:
            return vol
    return default


def _parse_sitting_date_str(raw: str) -> str | None:
    m_iso = _SITTING_DATE_ISO_RE.match(raw.strip())
    if m_iso:
        return m_iso.group(1)
    m_txt = _SITTING_DATE_TEXT_RE.match(raw.strip())
    if not m_txt:
        return None
    day = int(m_txt.group(1))
    month = _MONTHS[m_txt.group(2).lower()]
    year = int(m_txt.group(3))
    try:
        return Date(year, month, day).isoformat()
    except ValueError:
        return None


def extract_cad_articles(text: str) -> tuple[list[str], list[str]]:
    """Return ``(final_articles_discussed, draft_articles_mentioned)`` from transcript text."""
    final_articles: list[str] = []
    draft_articles: list[str] = []
    seen_final: set[str] = set()
    seen_draft: set[str] = set()

    for m in _ARTICLE_MENTION_RE.finditer(text or ""):
        num_norm = normalize_article_number(m.group("num"))
        if not num_norm:
            continue
        num_match = re.match(r"^(\d+)", num_norm)
        if not num_match or not (1 <= int(num_match.group(1)) <= 395):
            continue
        if m.group("draft"):
            draft_label = f"Draft Article {num_norm}"
            if draft_label not in seen_draft:
                draft_articles.append(draft_label)
                seen_draft.add(draft_label)
            mapped = DRAFT_TO_FINAL_ARTICLE_MAP.get(num_norm)
            if mapped and mapped not in seen_final:
                final_articles.append(mapped)
                seen_final.add(mapped)
        else:
            final_label = f"Article {num_norm}"
            if final_label not in seen_final:
                final_articles.append(final_label)
                seen_final.add(final_label)

    return final_articles, draft_articles


def _is_plausible_speaker(candidate: str) -> bool:
    cleaned = re.sub(r"\s+", " ", candidate).strip()
    if len(cleaned) < 4 or len(cleaned) > 100:
        return False
    lower = cleaned.lower()
    if any(lower.startswith(prefix) for prefix in _NON_SPEAKER_PREFIXES):
        return False
    if _HONORIFIC_RE.match(cleaned):
        return True
    # Allow multi-word Proper Name with optional (Constituency) suffix
    base = re.sub(r"\s*\([^)]+\)\s*$", "", cleaned).strip()
    words = base.split()
    return 2 <= len(words) <= 6 and all(w[0].isupper() for w in words if w)


def _clean_cad_text(raw: str) -> str:
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    return escape_corpus_delimiters(strip_control_chars(normalized)).strip()


def _split_into_sittings(text: str, default_date: str = "1948-11-04") -> list[tuple[str, str]]:
    """Split transcript text into ``(iso_sitting_date, section_body)`` chunks."""
    markers: list[tuple[int, int, str]] = []
    for regex in (_SITTING_DATE_TEXT_RE, _SITTING_DATE_ISO_RE):
        for m in regex.finditer(text):
            iso = _parse_sitting_date_str(m.group(0))
            if iso:
                markers.append((m.start(), m.end(), iso))

    markers.sort(key=lambda item: item[0])
    if not markers:
        return [(default_date, text)]

    sittings: list[tuple[str, str]] = []
    if markers[0][0] > 0:
        preamble = text[: markers[0][0]].strip()
        if preamble and len(preamble) > 40:
            sittings.append((markers[0][2], preamble))

    for idx, (_start, end, iso) in enumerate(markers):
        next_start = markers[idx + 1][0] if idx + 1 < len(markers) else len(text)
        body = text[end:next_start].strip()
        if body:
            sittings.append((iso, body))
    return sittings


def _split_into_speaker_turns(body: str) -> list[tuple[str, str]]:
    """Split a sitting body into ``(speaker, speech_text)`` turns."""
    matches = [m for m in _SPEAKER_LINE_RE.finditer(body) if _is_plausible_speaker(m.group("speaker"))]
    if not matches:
        return [("Constituent Assembly", body.strip())] if body.strip() else []

    turns: list[tuple[str, str]] = []
    for idx, m in enumerate(matches):
        speaker = re.sub(r"\s+", " ", m.group("speaker")).strip()
        start = m.start("rest")
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        speech = body[start:end].strip()
        if speech:
            turns.append((speaker, speech))
    return turns


def parse_cad_transcript(
    raw_text: str,
    *,
    volume: str,
    source_url: str,
) -> list[dict[str, Any]]:
    """Parse raw Constituent Assembly Debates text into normalized speaker-turn records."""
    sanitized = _clean_cad_text(raw_text or "")
    if not sanitized:
        return []

    auto_volume = volume.strip().upper() in {"", "AUTO", "ALL", "1-12", "I-XII"}
    records: list[dict[str, Any]] = []
    turn_counter = 0

    for sitting_date, sitting_body in _split_into_sittings(sanitized):
        vol = infer_cad_volume(sitting_date) if auto_volume else volume.strip()
        vol_slug = re.sub(r"[^a-z0-9]+", "-", vol.lower()).strip("-") or "i"
        year = int(sitting_date[:4]) if sitting_date[:4].isdigit() else 1948

        for speaker, speech in _split_into_speaker_turns(sitting_body):
            turn_counter += 1
            final_articles, draft_articles = extract_cad_articles(speech)
            article_ref = ", ".join(final_articles) if final_articles else (
                ", ".join(draft_articles) if draft_articles else ""
            )

            missing_refs = [art for art in final_articles if art.lower() not in speech.lower()]
            enriched_text = speech
            if missing_refs:
                enriched_text = f"{speech}\n[Constitution Reference: {', '.join(missing_refs)}]"

            debate_id = f"cad:vol-{vol_slug}:{sitting_date}:{turn_counter:04d}"
            title = f"CAD Vol. {vol} ({sitting_date}) — {speaker}"
            if article_ref:
                title = f"{title} on {article_ref}"

            records.append(
                {
                    "debate_id": debate_id,
                    "volume": normalize_metadata_text(vol, max_chars=32),
                    "sitting_date": sitting_date,
                    "year": year,
                    "speaker": normalize_metadata_text(speaker, max_chars=256),
                    "article_ref": normalize_metadata_text(article_ref, max_chars=256),
                    "articles_discussed": final_articles,
                    "draft_articles": draft_articles,
                    "title": normalize_metadata_text(title, max_chars=512),
                    "text": enriched_text,
                    "source_id": CAD_SOURCE_ID,
                    "license_spdx": CAD_LICENSE_SPDX,
                    "commercial_safe": True,
                    "terms_status": "cleared",
                    "source_url": normalize_metadata_text(source_url, max_chars=2048),
                }
            )

    return records


def _fixture_volume_transcripts() -> tuple[tuple[str, str], ...]:
    """Representative multi-volume transcripts spanning all 12 CAD volumes (Dec 1946 – Jan 1950)."""
    return (
        (
            "I",
            "Monday, 9th December, 1946\n"
            "Dr. Sachchidananda Sinha: Honourable Members, as Provisional Chairman I welcome the Constituent Assembly to frame the Constitution of free India.\n"
            "Friday, 13th December, 1946\n"
            "Pandit Jawaharlal Nehru: Sir, I move the Objectives Resolution declaring India an Independent Sovereign Republic under Draft Article 1.\n",
        ),
        (
            "II",
            "Wednesday, 22nd January, 1947\n"
            "Pandit Jawaharlal Nehru: We adopt the Objectives Resolution guiding Draft Article 1 and the federal Union.\n",
        ),
        (
            "III",
            "Tuesday, 29th April, 1947\n"
            "Sardar Vallabhbhai Patel: Sir, untouchability in any form is abolished under Draft Article 11 and its practice in any form is forbidden.\n",
        ),
        (
            "IV",
            "Tuesday, 22nd July, 1947\n"
            "Pandit Jawaharlal Nehru: The Constituent Assembly adopts the National Flag of free India.\n",
        ),
        (
            "V",
            "Thursday, 14th August, 1947\n"
            "Mr. President: At the stroke of the midnight hour, India awakens to life and freedom.\n",
        ),
        (
            "VI",
            "Tuesday, 27th January, 1948\n"
            "Mr. President: The Assembly meets in special sitting to review representation of States under Draft Article 2.\n",
        ),
        (
            "VII",
            "Thursday, 4th November, 1948\n"
            "Dr. B.R. Ambedkar: Sir, I introduce the Draft Constitution. Constitutional morality is not a natural sentiment; it has to be cultivated.\n"
            "Tuesday, 30th November, 1948\n"
            "Dr. B.R. Ambedkar: Under Draft Article 10, equality of opportunity in public employment is balanced with reservation for backward classes.\n"
            "Wednesday, 1st December, 1948\n"
            "Dr. B.R. Ambedkar: Draft Article 13 guarantees freedom of speech and expression subject to reasonable restrictions.\n"
            "Monday, 6th December, 1948\n"
            "Dr. B.R. Ambedkar: In Draft Article 15, no person shall be deprived of his life or personal liberty except according to procedure established by law.\n"
            "Thursday, 9th December, 1948\n"
            "Dr. B.R. Ambedkar: Draft Article 25 is the very soul of the Constitution and the very heart of it, empowering the Supreme Court to issue writs.\n",
        ),
        (
            "VIII",
            "Monday, 23rd May, 1949\n"
            "Shri K.M. Munshi: Draft Article 112 confers special leave jurisdiction on the Supreme Court to do complete justice.\n",
        ),
        (
            "IX",
            "Wednesday, 3rd August, 1949\n"
            "Dr. B.R. Ambedkar: Under Draft Article 278, failure of constitutional machinery in States must remain a measure of last resort.\n"
            "Saturday, 17th September, 1949\n"
            "Dr. B.R. Ambedkar: Draft Article 304 sets out the procedure for Parliament to amend the Constitution.\n",
        ),
        (
            "X",
            "Monday, 17th October, 1949\n"
            "Shri N. Gopalaswami Ayyangar: Sir, I move Draft Article 306A making temporary and transitional provisions with respect to the State of Jammu and Kashmir.\n",
        ),
        (
            "XI",
            "Friday, 25th November, 1949\n"
            "Dr. B.R. Ambedkar: On 26th January 1950, we are going to enter into a life of contradictions with political equality.\n",
        ),
        (
            "XII",
            "Tuesday, 24th January, 1950\n"
            "Mr. President: Members of the Constituent Assembly sign the authenticated Constitution of India.\n",
        ),
    )


def _write_jsonl(path: Path, records: Sequence[Mapping[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".part")
    try:
        with tmp_path.open("w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(dict(rec), ensure_ascii=False) + "\n")
        tmp_path.replace(path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


class CadOfficialFetcher:
    """Fetches and parses the 12-volume Constituent Assembly Debates from Archive.org (`eparlib`)."""

    def __init__(
        self,
        *,
        http_fetcher: SafeHttpFetcher | None = None,
        volume_items: Mapping[str, str] | None = None,
        all_volumes_item: str | None = ARCHIVE_CAD_ALL_VOLUMES_ITEM,
        user_agent: str = CAD_DEFAULT_USER_AGENT,
        lockfile: Lockfile | Path | str | None = None,
        state: IngestState | None = None,
    ) -> None:
        self.http_fetcher = http_fetcher or SafeHttpFetcher(
            allowed_domains=DEFAULT_CAD_ALLOWED_DOMAINS,
            max_bytes=250 * 1024 * 1024,
        )
        self.volume_items: dict[str, str] = (
            dict(volume_items)
            if volume_items is not None
            else dict(ARCHIVE_CAD_EPARLIB_VOLUME_ITEMS)
        )
        self.all_volumes_item = all_volumes_item if volume_items is None else None
        self.user_agent = user_agent
        self._robots_cache: dict[str, RobotFileParser | None] = {}
        self.state = state
        self.lockfile: Lockfile | None
        self._lockfile_path: Path | None
        if isinstance(lockfile, Lockfile):
            self.lockfile = lockfile
            self._lockfile_path = None
        else:
            resolved_path = (
                Path(lockfile) if lockfile is not None else DEFAULT_LOCKFILE_PATH
            )
            try:
                self.lockfile = load_and_validate_lockfile(resolved_path)
            except (FileNotFoundError, ValueError):
                self.lockfile = None
                self._lockfile_path = None
            else:
                self._lockfile_path = resolved_path

    def _is_archive_subdomain(self, host: str) -> bool:
        return (
            host == "archive.org" or host.endswith(".archive.org")
        ) and self.http_fetcher.allows_domain("archive.org")

    def _fetcher_for_url(self, url: str) -> SafeHttpFetcher:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if host in self.http_fetcher.allowed_domains:
            return self.http_fetcher
        if self._is_archive_subdomain(host):
            return SafeHttpFetcher(
                allowed_domains=self.http_fetcher.allowed_domains | {host},
                max_bytes=self.http_fetcher.max_bytes,
                max_redirects=self.http_fetcher.max_redirects,
                timeout_s=self.http_fetcher.timeout_s,
                max_retries=self.http_fetcher.max_retries,
                retry_backoff_s=self.http_fetcher.retry_backoff_s,
                request_deadline_s=self.http_fetcher.request_deadline_s,
                retry_budget_s=self.http_fetcher.retry_budget_s,
                max_retry_sleep_s=self.http_fetcher.max_retry_sleep_s,
                transport=self.http_fetcher._transport,
            )
        return self.http_fetcher

    def _cad_source_entry(self) -> Any | None:
        if self.lockfile is None:
            return None
        try:
            return self.lockfile.get_source(CAD_SOURCE_ID)
        except KeyError:
            return None

    def _pin_for_transcript(self, item_id: str, fname: str) -> str | None:
        """Return the configured sha256 pin for ``item_id``'s transcript file."""
        entry = self._cad_source_entry()
        if entry is None:
            return None
        for key in (f"{item_id}/{fname}", fname):
            value = entry.file_sha256.get(key)
            if value:
                return value
        return entry.sha256

    def _record_transcript_pin(self, item_id: str, fname: str, digest: str) -> None:
        """Persist a freshly observed transcript digest (explicit --update-pins only)."""
        pin_key = f"{item_id}/{fname}"
        if self.state is not None:
            self.state.record_artifact_watermark(CAD_SOURCE_ID, pin_key, sha256=digest)
        if self._lockfile_path is not None:
            record_source_pin(
                self._lockfile_path,
                CAD_SOURCE_ID,
                file_sha256={pin_key: digest},
            )
        entry = self._cad_source_entry()
        if entry is not None:
            entry.file_sha256[pin_key] = digest

    def _assert_item_id_pinned(self, item_id: str, *, update_pins: bool) -> None:
        """Fail closed on an unpinned Archive.org item id in pin-required mode."""
        entry = self._cad_source_entry()
        if entry is None or not entry.archive_item_ids:
            return
        if item_id in entry.archive_item_ids.values():
            return
        if source_pins_required() and not update_source_pins_requested(update_pins):
            raise SecurityError(
                f"Archive.org item {item_id!r} for CAD is not in the pinned "
                "archive_item_ids map in sources.lock.yaml; refusing because "
                "NYAYA_REQUIRE_SOURCE_PINS is set."
            )

    def ensure_robots_allowed(self, url: str) -> None:
        """Verify ``robots.txt`` permits fetching ``url`` before making the request."""
        parsed = urlsplit(url)
        if parsed.scheme != "https":
            raise SecurityError(f"Disallowed non-HTTPS URL scheme in {url!r}")
        host = (parsed.hostname or "").lower()
        fetcher = self._fetcher_for_url(url)
        fetcher._validate_url(url)

        if host not in self._robots_cache:
            robots_url = f"https://{host}/robots.txt"
            try:
                raw_robots = fetcher.fetch_bytes(robots_url, max_bytes=512 * 1024)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (404, 410):
                    self._robots_cache[host] = None
                elif exc.response.status_code in (401, 403):
                    raise SecurityError(
                        f"robots.txt denied access on {host}: HTTP {exc.response.status_code}"
                    ) from exc
                else:
                    raise
            else:
                rp = RobotFileParser()
                rp.parse(raw_robots.decode("utf-8", errors="replace").splitlines())
                self._robots_cache[host] = rp

        cached_rp = self._robots_cache.get(host)
        if cached_rp is not None and not cached_rp.can_fetch(self.user_agent, url):
            raise SecurityError(f"Blocked by robots.txt on {host}: {url}")

    def _fetch_json(self, url: str) -> dict[str, Any]:
        self.ensure_robots_allowed(url)
        raw = self._fetcher_for_url(url).fetch_bytes(url)
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"Expected JSON object from {url}, got {type(payload).__name__}")
        return payload

    @staticmethod
    def _select_transcript_file(files: Sequence[Mapping[str, Any]]) -> tuple[str, str] | None:
        names = [str(f.get("name") or "").strip() for f in files if f.get("name")]
        djvu_txts = [
            n
            for n in names
            if n.lower().endswith("_djvu.txt") and "_hocr" not in n.lower()
        ]
        if djvu_txts:
            return djvu_txts[0], "txt"

        plain_txts = [
            n
            for n in names
            if n.lower().endswith(".txt") and not n.lower().endswith("_searchtext.txt")
        ]
        if plain_txts:
            return plain_txts[0], "txt"

        json_files = [
            n
            for n in names
            if n.lower().endswith((".jsonl", ".json"))
            and not n.lower().endswith(("_page_numbers.json", "_files.json", "_meta.json"))
        ]
        if json_files:
            return json_files[0], "json"

        pdfs = [n for n in names if n.lower().endswith(".pdf")]
        if pdfs:
            return pdfs[0], "pdf"
        return None

    def fetch_volume_records(
        self,
        volume: str,
        item_id: str,
        *,
        update_pins: bool = False,
    ) -> list[dict[str, Any]]:
        """Query ``archive.org/metadata/<item_id>``, download transcript, and parse speaker turns."""
        self._assert_item_id_pinned(item_id, update_pins=update_pins)
        meta_url = f"https://archive.org/metadata/{quote(item_id, safe='')}"
        meta = self._fetch_json(meta_url)

        server = str(meta.get("server") or "").strip()
        item_dir = str(meta.get("dir") or "").strip()
        raw_files = meta.get("files")
        files: list[Mapping[str, Any]] = (
            [f for f in raw_files if isinstance(f, Mapping)]
            if isinstance(raw_files, list)
            else []
        )

        selected = self._select_transcript_file(files)
        if selected is None:
            raise ValueError(f"No supported transcript file (_djvu.txt/.txt/.json/.pdf) in {item_id}")
        fname, kind = selected

        if server:
            self._fetcher_for_url(f"https://{server}/")._validate_url(f"https://{server}/")
            clean_dir = item_dir if item_dir.startswith("/") else f"/{item_dir}"
            file_url = f"https://{server}{clean_dir.rstrip('/')}/{quote(fname, safe='/')}"
        else:
            file_url = f"https://archive.org/download/{quote(item_id, safe='')}/{quote(fname, safe='/')}"

        expected_sha = self._pin_for_transcript(item_id, fname)
        if (
            expected_sha is None
            and source_pins_required()
            and not update_source_pins_requested(update_pins)
        ):
            raise SecurityError(
                f"CAD transcript {item_id}/{fname} has no sha256 pin in "
                "sources.lock.yaml; refusing mutable Archive.org content because "
                "NYAYA_REQUIRE_SOURCE_PINS is set. Record a trusted digest with "
                "--update-pins (or NYAYA_UPDATE_SOURCE_PINS=1)."
            )

        self.ensure_robots_allowed(file_url)
        raw_bytes = self._fetcher_for_url(file_url).fetch_bytes(
            file_url, expected_sha256=expected_sha
        )
        if expected_sha is None:
            # Only an explicit --update-pins run may record a new digest.
            digest = hashlib.sha256(raw_bytes).hexdigest()
            if update_source_pins_requested(update_pins):
                self._record_transcript_pin(item_id, fname, digest)
        details_url = f"https://archive.org/details/{item_id}"

        if kind == "txt":
            text = raw_bytes.decode("utf-8", errors="replace")
            return parse_cad_transcript(text, volume=volume, source_url=details_url)

        if kind == "pdf":
            pdf_res = extract_pdf_bytes(
                raw_bytes,
                max_bytes=100 * 1024 * 1024,
                max_pages=1200,
            )
            return parse_cad_transcript(pdf_res.full_text, volume=volume, source_url=details_url)

        # JSON / JSONL mirror
        decoded = raw_bytes.decode("utf-8", errors="replace").strip()
        if not decoded:
            return []
        raw_items: list[dict[str, Any]]
        if fname.lower().endswith(".jsonl"):
            raw_items = [
                json.loads(line)
                for line in decoded.splitlines()
                if line.strip()
            ]
        elif decoded.startswith("["):
            parsed = json.loads(decoded)
            raw_items = (
                [dict(r) for r in parsed if isinstance(r, dict)]
                if isinstance(parsed, list)
                else []
            )
        elif decoded.startswith("{"):
            try:
                parsed = json.loads(decoded)
                if isinstance(parsed, dict) and isinstance(parsed.get("debates"), list):
                    raw_items = [dict(r) for r in parsed["debates"] if isinstance(r, dict)]
                elif isinstance(parsed, dict):
                    raw_items = [dict(parsed)]
                else:
                    raw_items = []
            except json.JSONDecodeError:
                raw_items = [
                    json.loads(line)
                    for line in decoded.splitlines()
                    if line.strip()
                ]
        else:
            raw_items = [
                json.loads(line)
                for line in decoded.splitlines()
                if line.strip()
            ]
        out: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_items, start=1):
            text = _clean_cad_text(str(item.get("text") or item.get("speech") or ""))
            if not text:
                continue
            sdate = str(item.get("sitting_date") or item.get("date") or "1948-11-04")
            vol = str(item.get("volume") or (infer_cad_volume(sdate) if volume == "AUTO" else volume))
            speaker = str(item.get("speaker") or "Constituent Assembly").strip()
            final_arts, _ = extract_cad_articles(text)
            art_ref = str(item.get("article_ref") or ", ".join(final_arts)).strip()
            out.append(
                {
                    "debate_id": str(item.get("debate_id") or f"cad:vol-{vol.lower()}:{sdate}:{idx:04d}"),
                    "volume": normalize_metadata_text(vol, max_chars=32),
                    "sitting_date": sdate,
                    "year": int(item.get("year") or (sdate[:4] if sdate[:4].isdigit() else 1948)),
                    "speaker": normalize_metadata_text(speaker, max_chars=256),
                    "article_ref": normalize_metadata_text(art_ref, max_chars=256),
                    "articles_discussed": list(item.get("articles_discussed") or final_arts),
                    "title": normalize_metadata_text(
                        item.get("title") or f"CAD Vol. {vol} ({sdate}) — {speaker}",
                        max_chars=512,
                    ),
                    "text": text,
                    "source_id": CAD_SOURCE_ID,
                    "license_spdx": CAD_LICENSE_SPDX,
                    "commercial_safe": True,
                    "terms_status": "cleared",
                    "source_url": normalize_metadata_text(
                        item.get("source_url") or details_url, max_chars=2048
                    ),
                }
            )
        return out

    def sync_all_volumes(
        self,
        work_dir: Path | str,
        *,
        fixture: bool = False,
        dry_run: bool = False,
        update_pins: bool = False,
    ) -> CadSyncResult:
        """Download/parse all 12 CAD volumes and save ``work_dir/raw/cad_debates/cad_volumes_1_12.jsonl``."""
        output_path = Path(work_dir) / "raw" / "cad_debates" / "cad_volumes_1_12.jsonl"
        if dry_run:
            return CadSyncResult(
                output_path=output_path,
                record_count=0,
                volumes=[],
                dry_run=True,
                fixture=fixture,
            )

        records: list[dict[str, Any]] = []
        if fixture:
            for vol, transcript in _fixture_volume_transcripts():
                records.extend(
                    parse_cad_transcript(
                        transcript,
                        volume=vol,
                        source_url="https://archive.org/details/eparlib.nic.in.760449",
                    )
                )
        else:
            seen_vols: set[str] = set()
            for vol, item_id in self.volume_items.items():
                try:
                    vol_recs = self.fetch_volume_records(
                        vol, item_id, update_pins=update_pins
                    )
                except SecurityError:
                    raise
                except Exception as exc:
                    log.warning("Failed fetching CAD volume %s (%s): %s", vol, item_id, exc)
                    continue
                records.extend(vol_recs)
                seen_vols.add(vol)

            if self.all_volumes_item:
                for candidate_id in (self.all_volumes_item, ARCHIVE_CAD_ALL_VOLUMES_FALLBACK):
                    try:
                        all_recs = self.fetch_volume_records(
                            "AUTO", candidate_id, update_pins=update_pins
                        )
                    except SecurityError:
                        raise
                    except Exception as exc:
                        log.warning("Failed fetching combined CAD item %s: %s", candidate_id, exc)
                        continue
                    for rec in all_recs:
                        if rec["volume"] not in seen_vols:
                            records.append(rec)
                    if all_recs:
                        break

        if not records and output_path.is_file() and output_path.stat().st_size > 0:
            log.warning(
                "Refusing to overwrite non-empty %s with 0 CAD records after fetch failure.",
                output_path,
            )
        elif records:
            _write_jsonl(output_path, records)

        volumes = sorted({str(r["volume"]) for r in records if r.get("volume")})
        return CadSyncResult(
            output_path=output_path,
            record_count=len(records),
            volumes=volumes,
            dry_run=False,
            fixture=fixture,
        )
