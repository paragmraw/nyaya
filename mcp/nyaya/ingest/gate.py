"""Automated Legal Integrity Gate (`gate.py`) enforcing all 8 hard-fail suites & 12 invariants
before any Nyaya v2.0 corpus release can be published.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import lancedb

from ..sanitize import (
    BIDI_RE,
    UNICODE_TAG_RE,
    check_publication_ban,
)
from ..storage.manifest import (
    CorpusManifest,
    PartitionEntry,
    load_manifest,
    verify_partition_sha256,
)
from ..storage.pdf_fetcher import ALLOWED_PDF_BUCKETS
from .extract.pdf import extract_pdf_bytes
from .fetchers.official_statutes import (
    load_amendments_yaml,
    load_concordance_yaml,
    load_invalidations_yaml,
)
from .fetchers.tribunals_regulators import load_tax_concordance_yaml
from .lockfile import (
    DEFAULT_LOCKFILE_PATH,
    is_non_commercial_license,
    load_and_validate_lockfile,
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_UNESCAPED_CLOSING_FENCE_RE = re.compile(r"</corpus_text\b", re.IGNORECASE)
_HTML_OR_ERROR_PREFIX_RE = re.compile(
    r"^\s*(?:<html\b|<!DOCTYPE\b|\{\s*\"error\"|404\s+Not\s+Found)",
    re.IGNORECASE,
)
_COMMERCIAL_HEADNOTE_RE = re.compile(
    r"\b(?:SCC\s+OnLine\s*(?:Headnote|Editorial|Digest|Copyright|Summary|Disclaimer|:)|Manupatra|AIR\s+Headnote)\b",
    re.IGNORECASE,
)
_BANNED_LICENSE_RE = re.compile(
    r"^(?:GPL|AGPL|LGPL|CC-BY-ND|CC-BY-NC-ND|UNKNOWN|$)",
    re.IGNORECASE,
)

log = logging.getLogger("nyaya.ingest.gate")

_LANDMARK_SPECS: tuple[tuple[str, str], ...] = (
    ("AIR 1973 SC 1461", "sc:1973:kesavananda"),
    ("(2017) 10 SCC 1", "sc:2017:puttaswamy"),
)
_LANDMARK_MIN_CHARS = 500_000
_LANDMARK_MAX_PDF_BYTES = 200 * 1024 * 1024
_LANDMARK_MAX_PDF_PAGES = 2500
_RELEASE_PREFIX_RE = re.compile(r"^releases/[^/]+/")
ALL_LANCE_TABLES: frozenset[str] = frozenset(
    {
        "sc_chunks",
        "hc_hot_chunks",
        "state_acts_regulators",
        "core_provisions",
        "tribunal_chunks",
        "cad_debates",
    }
)
_CORE_LANCE_TABLES: frozenset[str] = frozenset(
    {
        "sc_chunks",
        "hc_hot_chunks",
        "state_acts_regulators",
        "core_provisions",
    }
)

# 1. Golden Constitutional Amendments (1st through 106th historical pins)
_GOLDEN_AMENDMENTS: dict[int, dict[str, Any]] = {
    1: {"year": 1951, "enacted_date": "1951-06-18", "required_articles": {"15", "19", "31A", "31B"}},
    24: {"year": 1971, "enacted_date": "1971-11-05", "required_articles": {"13", "368"}},
    42: {"year": 1976, "enacted_date": "1976-12-18", "required_articles": {"Preamble", "51A", "368"}},
    44: {"year": 1978, "enacted_date": "1979-04-30", "required_articles": {"300A", "352", "359"}},
    52: {"year": 1985, "enacted_date": "1985-02-15", "required_articles": {"102", "191", "Schedule 10"}},
    61: {"year": 1989, "enacted_date": "1989-03-28", "required_articles": {"326"}},
    73: {"year": 1992, "enacted_date": "1993-04-20", "required_articles": {"243", "Schedule 11"}},
    74: {"year": 1992, "enacted_date": "1993-04-20", "required_articles": {"243P", "Schedule 12"}},
    86: {"year": 2002, "enacted_date": "2002-12-12", "required_articles": {"21A", "45", "51A"}},
    97: {"year": 2011, "enacted_date": "2012-01-12", "status": "partially_struck_down"},
    99: {"year": 2014, "enacted_date": "2014-12-31", "status": "struck_down"},
    101: {"year": 2016, "enacted_date": "2016-09-08", "required_articles": {"246A", "269A", "279A"}},
    102: {"year": 2018, "enacted_date": "2018-08-11", "required_articles": {"338B", "342A"}},
    103: {"year": 2019, "enacted_date": "2019-01-12", "required_articles": {"15", "16"}},
    104: {"year": 2020, "enacted_date": "2020-01-21", "required_articles": {"334"}},
    105: {"year": 2021, "enacted_date": "2021-08-18", "required_articles": {"338B", "342A", "366"}},
    106: {
        "year": 2023,
        "enacted_date": "2023-09-28",
        "required_articles": {"239AA", "330A", "332A", "334A"},
    },
}

# 2. Golden Criminal Concordance Pairs (IPC<->BNS, CrPC<->BNSS, IEA<->BSA)
_GOLDEN_CONCORDANCE_PAIRS: tuple[tuple[str, str, str, set[str]], ...] = (
    # IPC -> BNS
    ("IPC", "302", "BNS", {"103", "103(1)"}),
    ("IPC", "304A", "BNS", {"106"}),
    ("IPC", "304B", "BNS", {"80"}),
    ("IPC", "307", "BNS", {"109"}),
    ("IPC", "354", "BNS", {"74"}),
    ("IPC", "354A", "BNS", {"75"}),
    ("IPC", "354D", "BNS", {"78"}),
    ("IPC", "375", "BNS", {"63"}),
    ("IPC", "376", "BNS", {"64"}),
    ("IPC", "377", "BNS", {"NONE"}),
    ("IPC", "378", "BNS", {"303"}),
    ("IPC", "379", "BNS", {"303(2)", "303"}),
    ("IPC", "406", "BNS", {"316(2)"}),
    ("IPC", "420", "BNS", {"318(4)"}),
    ("IPC", "498A", "BNS", {"85"}),
    ("IPC", "499", "BNS", {"356"}),
    ("IPC", "500", "BNS", {"356(2)", "356"}),
    ("IPC", "506", "BNS", {"351"}),
    ("IPC", "511", "BNS", {"62"}),
    ("IPC", "124A", "BNS", {"152"}),
    # CrPC -> BNSS
    ("CrPC", "41", "BNSS", {"35"}),
    ("CrPC", "41A", "BNSS", {"35"}),
    ("CrPC", "125", "BNSS", {"144"}),
    ("CrPC", "154", "BNSS", {"173"}),
    ("CrPC", "161", "BNSS", {"180"}),
    ("CrPC", "164", "BNSS", {"183"}),
    ("CrPC", "167", "BNSS", {"187"}),
    ("CrPC", "173", "BNSS", {"193"}),
    ("CrPC", "438", "BNSS", {"482"}),
    ("CrPC", "439", "BNSS", {"483"}),
    ("CrPC", "482", "BNSS", {"528"}),
    # IEA -> BSA
    ("IEA", "3", "BSA", {"2"}),
    ("IEA", "27", "BSA", {"23"}),
    ("IEA", "32", "BSA", {"26"}),
    ("IEA", "45", "BSA", {"39"}),
    ("IEA", "65A", "BSA", {"62"}),
    ("IEA", "65B", "BSA", {"63"}),
    ("IEA", "113B", "BSA", {"118"}),
    ("IEA", "114A", "BSA", {"120"}),
)

# 2b. Golden Tax Concordance Pairs (all 33 ITAct1961 <-> ITAct2025 mappings)
_GOLDEN_TAX_CONCORDANCE_PAIRS: tuple[tuple[str, str, str, set[str]], ...] = (
    ("ITAct1961", "4", "ITAct2025", {"4"}),
    ("ITAct1961", "5", "ITAct2025", {"5"}),
    ("ITAct1961", "6", "ITAct2025", {"6"}),
    ("ITAct1961", "10", "ITAct2025", {"11"}),
    ("ITAct1961", "14", "ITAct2025", {"13"}),
    ("ITAct1961", "15", "ITAct2025", {"15"}),
    ("ITAct1961", "16", "ITAct2025", {"19"}),
    ("ITAct1961", "17", "ITAct2025", {"17"}),
    ("ITAct1961", "22", "ITAct2025", {"20"}),
    ("ITAct1961", "23", "ITAct2025", {"21"}),
    ("ITAct1961", "24", "ITAct2025", {"22"}),
    ("ITAct1961", "28", "ITAct2025", {"26"}),
    ("ITAct1961", "32", "ITAct2025", {"33"}),
    ("ITAct1961", "37", "ITAct2025", {"34"}),
    ("ITAct1961", "43B", "ITAct2025", {"37"}),
    ("ITAct1961", "45", "ITAct2025", {"67"}),
    ("ITAct1961", "56", "ITAct2025", {"92"}),
    ("ITAct1961", "80C", "ITAct2025", {"123"}),
    ("ITAct1961", "80D", "ITAct2025", {"126"}),
    ("ITAct1961", "80G", "ITAct2025", {"133"}),
    ("ITAct1961", "139", "ITAct2025", {"263"}),
    ("ITAct1961", "142", "ITAct2025", {"268"}),
    ("ITAct1961", "143", "ITAct2025", {"270"}),
    ("ITAct1961", "144", "ITAct2025", {"271"}),
    ("ITAct1961", "147", "ITAct2025", {"279"}),
    ("ITAct1961", "148", "ITAct2025", {"280"}),
    ("ITAct1961", "192", "ITAct2025", {"392"}),
    ("ITAct1961", "194C", "ITAct2025", {"393(1)"}),
    ("ITAct1961", "194J", "ITAct2025", {"393(1)"}),
    ("ITAct1961", "246A", "ITAct2025", {"357"}),
    ("ITAct1961", "253", "ITAct2025", {"362"}),
    ("ITAct1961", "270A", "ITAct2025", {"439"}),
    ("ITAct1961", "271AAC", "ITAct2025", {"443"}),
)

# 3. Golden Judicial Invalidations
_GOLDEN_INVALIDATIONS: tuple[tuple[str, str], ...] = (
    ("ipc-1860:303", "struck_down"),
    ("ipc-1860:377", "read_down"),
    ("ipc-1860:497", "struck_down"),
    ("ipc-1860:124A", "kept_in_abeyance"),
    ("it-act-2000:66A", "struck_down"),
    ("constitution:amend:99", "struck_down"),
    ("constitution:amend:97", "partially_struck_down"),
)


@dataclass
class GateSuiteResult:
    """Result of executing a single Legal Integrity Gate suite."""

    rule_id: str
    passed: bool
    errors: list[str] = field(default_factory=list)


@dataclass
class GateReport:
    """Aggregate report across all Legal Integrity Gate suites."""

    passed: bool
    checked_at: str
    results: list[GateSuiteResult] = field(default_factory=list)
    artifact_sha256s: dict[str, str] = field(default_factory=dict)
    landmark_char_lengths: dict[str, int] = field(default_factory=dict)
    strict_landmarks: bool = False
    delta_mode: bool = False

    @property
    def all_errors(self) -> list[str]:
        return [f"[{r.rule_id}] {err}" for r in self.results for err in r.errors]

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "passed": self.passed,
            "checked_at": self.checked_at,
            "strict_landmarks": self.strict_landmarks,
            "delta_mode": self.delta_mode,
            "artifact_sha256s": self.artifact_sha256s,
            "suites": [
                {"rule_id": r.rule_id, "passed": r.passed, "errors": r.errors}
                for r in self.results
            ],
        }
        if self.landmark_char_lengths:
            payload["landmark_char_lengths"] = dict(self.landmark_char_lengths)
        return payload


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_amendments(amendments: Sequence[Mapping[str, Any]] | None = None) -> GateSuiteResult:
    """Suite 1: Verify Amendments 1–106 contiguity and historical accuracy."""
    rows = list(amendments) if amendments is not None else load_amendments_yaml()
    errors: list[str] = []

    if len(rows) < 106:
        errors.append(f"Expected >= 106 amendments, found {len(rows)}.")

    by_num: dict[int, Mapping[str, Any]] = {}
    for r in rows:
        num = int(r.get("number") or 0)
        by_num[num] = r

    missing = [n for n in range(1, 107) if n not in by_num]
    if missing:
        errors.append(f"Missing contiguous amendment numbers: {missing}")

    for num, expected in _GOLDEN_AMENDMENTS.items():
        row = by_num.get(num)
        if row is None:
            errors.append(f"Golden amendment #{num} is missing.")
            continue
        actual_year = row.get("year")
        enacted = str(row.get("enacted_date") or "")
        if actual_year is not None and int(actual_year) != int(expected["year"]):
            errors.append(
                f"Amendment #{num} year corruption: expected {expected['year']}, got {actual_year}."
            )
        if "enacted_date" in expected and enacted != expected["enacted_date"]:
            errors.append(
                f"Amendment #{num} enacted_date corruption: expected {expected['enacted_date']}, got {enacted!r}."
            )
        if "status" in expected and str(row.get("status") or "in_force") != expected["status"]:
            errors.append(
                f"Amendment #{num} status mismatch: expected {expected['status']!r}, got {row.get('status')!r}."
            )
        if "required_articles" in expected:
            raw_arts = row.get("articles_affected") or []
            if isinstance(raw_arts, str):
                arts_set = {a.strip() for a in raw_arts.split(",") if a.strip()}
            else:
                arts_set = {str(a).strip() for a in raw_arts}
            req: set[str] = expected["required_articles"]
            if not req.issubset(arts_set):
                errors.append(
                    f"Amendment #{num} missing affected articles {sorted(req - arts_set)} (got {sorted(arts_set)})."
                )

    return GateSuiteResult(rule_id="GATE_AMENDMENTS", passed=not errors, errors=errors)


def check_concordance(
    mappings: Sequence[Mapping[str, Any]] | None = None,
    *,
    require_tax: bool | None = None,
) -> GateSuiteResult:
    """Suite 2: Verify IPC/CrPC/IEA <-> BNS/BNSS/BSA (39 golden pairs) and
    ITAct1961 <-> ITAct2025 (33 golden tax pairs) plus anti-collapse invariants.
    """
    rows: list[Mapping[str, Any]]
    if mappings is None:
        rows = [*load_concordance_yaml(), *load_tax_concordance_yaml()]
        check_tax = True if require_tax is None else require_tax
    else:
        rows = list(mappings)
        has_tax_rows = any(
            str(r.get("old_act") or "").strip().upper() == "ITACT1961"
            or str(r.get("new_act") or "").strip().upper() == "ITACT2025"
            for r in rows
        )
        check_tax = has_tax_rows if require_tax is None else require_tax

    errors: list[str] = []

    lookup: dict[tuple[str, str], Mapping[str, Any]] = {}
    bns_target_counts: Counter[str] = Counter()
    it2025_target_counts: Counter[str] = Counter()

    for r in rows:
        old_act = str(r.get("old_act") or "").strip().upper()
        if old_act == "EVIDENCEACT":
            old_act = "IEA"
        old_ref = str(r.get("old_ref") or "").strip().upper()
        lookup[(old_act, old_ref)] = r

        if old_act == "IPC":
            new_base = str(r.get("new_base_ref") or r.get("new_ref") or "").split("(", 1)[0].strip()
            if new_base and new_base != "NONE":
                bns_target_counts[new_base] += 1
        elif old_act == "ITACT1961":
            new_base = str(r.get("new_base_ref") or r.get("new_ref") or "").split("(", 1)[0].strip()
            if new_base and new_base != "NONE":
                it2025_target_counts[new_base] += 1

    # Anti-collapse invariant: no single BNS section mapped from > 12 IPC sections
    for bns_sec, cnt in bns_target_counts.items():
        if cnt > 12:
            errors.append(
                f"Concordance collapse detected: BNS s.{bns_sec} mapped from {cnt} IPC sections (> 12 max)."
            )

    # Anti-collapse invariant: no single ITAct2025 section mapped from > 12 ITAct1961 sections
    for tax_sec, cnt in it2025_target_counts.items():
        if cnt > 12:
            errors.append(
                f"Tax concordance collapse detected: ITAct2025 s.{tax_sec} mapped from {cnt} ITAct1961 sections (> 12 max)."
            )

    pairs_to_check = (
        (*_GOLDEN_CONCORDANCE_PAIRS, *_GOLDEN_TAX_CONCORDANCE_PAIRS)
        if check_tax
        else _GOLDEN_CONCORDANCE_PAIRS
    )

    for old_act, old_ref, expected_new_act, allowed_new_refs in pairs_to_check:
        row = lookup.get((old_act.upper(), old_ref.upper()))
        if row is None:
            errors.append(f"Missing golden concordance pair {old_act} {old_ref} -> {expected_new_act}.")
            continue
        actual_new_ref = str(row.get("new_ref") or "NONE").strip()
        if actual_new_ref not in allowed_new_refs:
            errors.append(
                f"Corrupted concordance {old_act} {old_ref}: expected {expected_new_act} "
                f"{sorted(allowed_new_refs)}, got {actual_new_ref!r}."
            )
        actual_new_act = str(row.get("new_act") or "").strip().upper()
        if actual_new_act and actual_new_ref != "NONE" and actual_new_act != expected_new_act.upper():
            errors.append(
                f"Corrupted concordance {old_act} {old_ref}: expected new_act {expected_new_act!r}, "
                f"got {row.get('new_act')!r}."
            )
        if old_act == "IPC" and old_ref == "377":
            if str(row.get("mapping_type") or "") != "omitted":
                errors.append("IPC 377 must have mapping_type='omitted'.")
        if old_act == "IPC" and old_ref == "124A":
            delta_text = f"{row.get('scope_note', '')} {row.get('substantive_delta', '')}"
            if "modified_scope" not in delta_text:
                errors.append("IPC 124A -> BNS 152 must carry 'modified_scope' annotation.")

    return GateSuiteResult(rule_id="GATE_CONCORDANCE", passed=not errors, errors=errors)


def check_invalidations(invalidations: Sequence[Mapping[str, Any]] | None = None) -> GateSuiteResult:
    """Suite 3: Verify landmark judicial invalidations (struck-down / read-down / abeyance)."""
    rows = list(invalidations) if invalidations is not None else load_invalidations_yaml()
    errors: list[str] = []

    by_doc: dict[str, Mapping[str, Any]] = {
        str(r.get("target_doc_id") or ""): r for r in rows
    }
    for doc_id, expected_effect in _GOLDEN_INVALIDATIONS:
        row = by_doc.get(doc_id)
        if row is None:
            errors.append(f"Missing mandatory judicial invalidation for {doc_id!r}.")
            continue
        actual_effect = str(row.get("effect") or "")
        if actual_effect != expected_effect:
            errors.append(
                f"Invalidation effect mismatch for {doc_id!r}: expected {expected_effect!r}, got {actual_effect!r}."
            )

    return GateSuiteResult(rule_id="GATE_INVALIDATIONS", passed=not errors, errors=errors)


def check_coverage_and_non_truncation(
    *,
    sqlite_path: Path | None = None,
    landmark_char_lengths: Mapping[str, int] | None = None,
    strict_landmarks: bool = False,
    require_sqlite: bool = False,
) -> GateSuiteResult:
    """Suite 4: Verify SQLite table row counts, FTS5 sync, citation graph edges, and non-truncation."""
    errors: list[str] = []

    if landmark_char_lengths is not None or strict_landmarks:
        lengths = dict(landmark_char_lengths or {})
        for cite, _ in _LANDMARK_SPECS:
            char_len = lengths.get(cite, 0)
            if char_len < _LANDMARK_MIN_CHARS:
                errors.append(
                    f"Landmark judgment {cite!r} text length ({char_len} chars) < 500,000-char non-truncation floor."
                )

    if require_sqlite and (sqlite_path is None or not sqlite_path.is_file()):
        errors.append(f"Required SQLite core database is missing: {sqlite_path}")
        return GateSuiteResult(rule_id="GATE_COVERAGE", passed=False, errors=errors)

    if sqlite_path is not None and sqlite_path.is_file():
        con = sqlite3.connect(sqlite_path)
        try:
            for tbl in (
                "sources",
                "acts",
                "provisions",
                "provision_amendments",
                "concordance",
                "judicial_invalidations",
                "judgments_meta",
                "citation_edges",
                "courts",
            ):
                cnt = int(con.execute(f"SELECT count(*) FROM {tbl}").fetchone()[0])
                if cnt <= 0:
                    errors.append(f"SQLite table {tbl!r} is empty (count={cnt}).")

            prov_cnt = int(con.execute("SELECT count(*) FROM provisions").fetchone()[0])
            prov_fts_cnt = int(con.execute("SELECT count(*) FROM provisions_fts").fetchone()[0])
            if prov_cnt != prov_fts_cnt:
                errors.append(
                    f"FTS5 sync mismatch: provisions={prov_cnt} vs provisions_fts={prov_fts_cnt}."
                )

            j_cnt = int(con.execute("SELECT count(*) FROM judgments_meta").fetchone()[0])
            j_fts_cnt = int(con.execute("SELECT count(*) FROM judgments_meta_fts").fetchone()[0])
            if j_cnt != j_fts_cnt:
                errors.append(
                    f"FTS5 sync mismatch: judgments_meta={j_cnt} vs judgments_meta_fts={j_fts_cnt}."
                )

            bad_edges = int(
                con.execute(
                    "SELECT count(*) FROM citation_edges "
                    "WHERE trim(from_id) = '' OR trim(to_id) = '' OR from_id = to_id"
                ).fetchone()[0]
            )
            if bad_edges > 0:
                errors.append(f"Found {bad_edges} invalid self-loop or empty citation_edges.")
        finally:
            con.close()

    return GateSuiteResult(rule_id="GATE_COVERAGE", passed=not errors, errors=errors)


def check_extraction_quality(
    *,
    texts: Sequence[Mapping[str, Any]] | None = None,
) -> GateSuiteResult:
    """Suite 5: Verify 0 HTML/error placeholders, printable ratio >= 0.90, and non-empty text_sha256."""
    errors: list[str] = []
    for item in texts or []:
        doc_id = str(item.get("doc_id") or item.get("case_id") or "<unknown>")
        text = str(item.get("text") or "")
        sha = str(item.get("text_sha256") or "").strip()
        if not sha:
            errors.append(f"Record {doc_id!r} has empty text_sha256.")
        if _HTML_OR_ERROR_PREFIX_RE.search(text):
            errors.append(f"Record {doc_id!r} starts with HTML/404/JSON error placeholder.")
        if text:
            printable = sum(1 for ch in text if ch.isprintable() or ch in "\n\r\t")
            ratio = printable / len(text)
            if ratio < 0.90:
                errors.append(
                    f"Record {doc_id!r} printable char ratio ({ratio:.2f}) < 0.90 threshold."
                )

    return GateSuiteResult(rule_id="GATE_EXTRACTION_QUALITY", passed=not errors, errors=errors)


def _resolve_local_partition_file(base_dir: Path, s3_key: str) -> Path:
    clean_key = s3_key.lstrip("/")
    pfile = base_dir / clean_key
    if pfile.is_file():
        return pfile
    stripped = _RELEASE_PREFIX_RE.sub("", clean_key)
    if stripped != clean_key:
        cand = base_dir / stripped
        if cand.is_file():
            return cand
    return pfile


def _check_licensing_record(rec: Mapping[str, Any], errors: list[str]) -> None:
    doc_id = str(rec.get("doc_id") or rec.get("case_id") or "<unknown>")
    terms = str(rec.get("terms_status") or "").strip().lower()
    lic = str(rec.get("license_spdx") or "").strip()
    src_id = str(rec.get("source_id") or "").strip().lower()
    src_url = str(rec.get("source_url") or "").strip()
    sha = str(rec.get("text_sha256") or "").strip()
    comm_safe = bool(rec.get("commercial_safe", True))
    text = str(rec.get("text") or "")

    if terms == "red":
        errors.append(f"Record {doc_id!r} carries prohibited terms_status='red'.")
    if _BANNED_LICENSE_RE.match(lic):
        errors.append(f"Record {doc_id!r} carries banned/unknown license_spdx={lic!r}.")
    if not src_id or not src_url or not sha:
        errors.append(f"Record {doc_id!r} is missing mandatory provenance (source_id/source_url/text_sha256).")
    if (
        src_id in ("ddl_81m", "ddl_district", "ddl-district", "ildc", "ildc_research", "ildc-research")
        or is_non_commercial_license(lic)
        or terms == "non_commercial_only"
    ) and comm_safe:
        errors.append(
            f"Non-commercial record {doc_id!r} (source={src_id}, license={lic}) illegally marked commercial_safe=True."
        )
    if _COMMERCIAL_HEADNOTE_RE.search(text):
        errors.append(
            f"Record {doc_id!r} contains proprietary reporter headnote signature (EBC v. Modak violation)."
        )


def check_licensing_and_provenance(
    *,
    records: Sequence[Mapping[str, Any]] | None = None,
    manifest_path: Path | None = None,
    lockfile_path: Path = DEFAULT_LOCKFILE_PATH,
    require_manifest: bool = False,
    precomputed_shas: dict[str, str] | None = None,
) -> GateSuiteResult:
    """Suite 6: Verify 0 terms_status='red' or copyleft SPDX, NC datasets marked commercial_safe=False,
    0 commercial headnote leaks, and manifest.json SHA-256 partition integrity.
    """
    errors: list[str] = []
    try:
        load_and_validate_lockfile(lockfile_path)
    except Exception as exc:
        errors.append(f"Lockfile validation failed: {exc}")

    for rec in records or []:
        _check_licensing_record(rec, errors)

    if require_manifest and (manifest_path is None or not manifest_path.is_file()):
        errors.append(f"Required corpus manifest.json is missing: {manifest_path}")
    elif manifest_path is not None and manifest_path.is_file():
        manifest = load_manifest(manifest_path)
        base_dir = manifest_path.parent
        for ds_name, ds in manifest.datasets.items():
            if ds_name == "district_court" and ds.commercial_safe:
                errors.append("Dataset 'district_court' in manifest.json must have commercial_safe=False.")
            for part in ds.partitions:
                pfile = _resolve_local_partition_file(base_dir, part.s3_key)
                if not pfile.is_file():
                    errors.append(f"Manifest partition file missing: {pfile}")
                elif not part.sha256 or not part.sha256.strip():
                    errors.append(f"Manifest partition missing SHA-256 checksum for {part.s3_key}")
                elif precomputed_shas is not None:
                    actual_sha = _sha256_file(pfile)
                    precomputed_shas[part.s3_key] = actual_sha
                    if actual_sha.lower() != part.sha256.strip().lower():
                        errors.append(f"Manifest partition SHA-256 mismatch for {part.s3_key}")
                elif not verify_partition_sha256(pfile, part.sha256):
                    errors.append(f"Manifest partition SHA-256 mismatch for {part.s3_key}")

    return GateSuiteResult(rule_id="GATE_LICENSING", passed=not errors, errors=errors)


def _iter_record_text_values(rec: Mapping[str, Any]) -> Any:
    """Yield every text-bearing value in a record, including metadata columns.

    Scanning the whole row (not only the ``text`` column) closes the gap where
    attacker-controlled titles, court/bench/judge names, parties or citation
    excerpts reached a served tier without passing the OWASP/ban suites.
    """
    for key, value in rec.items():
        if value is None:
            continue
        if isinstance(value, str):
            yield key, value
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, str):
                    yield key, item
        elif isinstance(value, (int, float, bool)):
            continue
        else:
            yield key, str(value)


def check_statutory_exclusions(
    *,
    records: Sequence[Mapping[str, Any]] | None = None,
) -> GateSuiteResult:
    """Suite 7a: Verify 0 published rows trigger sealed/in-camera/s.228A publication bans."""
    errors: list[str] = []
    for rec in records or []:
        doc_id = str(rec.get("doc_id") or rec.get("case_id") or "<unknown>")
        for field_name, value in _iter_record_text_values(rec):
            ban = check_publication_ban(value, metadata=rec)
            if ban.blocked:
                errors.append(
                    f"Record {doc_id!r} field {field_name!r} violates statutory publication "
                    f"exclusion ({ban.statute}: {ban.reason})."
                )
                break
    return GateSuiteResult(rule_id="GATE_STATUTORY_EXCLUSIONS", passed=not errors, errors=errors)


def check_owasp_llm01(
    *,
    records: Sequence[Mapping[str, Any]] | None = None,
) -> GateSuiteResult:
    """Suite 7b: Verify 0 indexed chunks or metadata fields contain raw C0/C1 controls,
    BiDi overrides, Unicode Tag smuggling (`U+E0000-U+E007F`), or unescaped
    `</corpus_text>` closing tags.
    """
    errors: list[str] = []
    for rec in records or []:
        doc_id = str(rec.get("doc_id") or rec.get("case_id") or "<unknown>")
        for field_name, text in _iter_record_text_values(rec):
            if _CONTROL_CHAR_RE.search(text):
                errors.append(
                    f"Record {doc_id!r} field {field_name!r} contains raw C0/C1 control characters."
                )
            if BIDI_RE.search(text):
                errors.append(
                    f"Record {doc_id!r} field {field_name!r} contains raw Unicode BiDi override characters."
                )
            if UNICODE_TAG_RE.search(text):
                errors.append(
                    f"Record {doc_id!r} field {field_name!r} contains Unicode Tag "
                    "(U+E0000-U+E007F) smuggling characters."
                )
            if _UNESCAPED_CLOSING_FENCE_RE.search(text):
                errors.append(
                    f"Record {doc_id!r} field {field_name!r} contains unescaped "
                    "</corpus_text> closing tag."
                )
    return GateSuiteResult(rule_id="GATE_OWASP_LLM01", passed=not errors, errors=errors)


def check_lance_tables(
    lancedb_dir: Path,
    *,
    expected_tables: set[str] | frozenset[str] | None = None,
    delta_mode: bool = False,
    require_all_non_empty: bool = True,
) -> GateSuiteResult:
    """Verify LanceDB directory, expected tables, non-zero row counts, and FTS indexes."""
    errors: list[str] = []
    if not lancedb_dir.is_dir():
        return GateSuiteResult(
            rule_id="GATE_LANCE",
            passed=False,
            errors=[f"Required LanceDB directory is missing: {lancedb_dir}"],
        )

    if expected_tables is not None:
        req_tables = set(expected_tables)
    elif delta_mode:
        req_tables = {"sc_chunks", "hc_hot_chunks"}
    else:
        req_tables = set(ALL_LANCE_TABLES)

    try:
        db: Any = lancedb.connect(str(lancedb_dir))
        if hasattr(db, "list_tables"):
            res = db.list_tables()
            existing = set(getattr(res, "tables", res))
        else:
            existing = set(db.table_names())
    except Exception as exc:
        return GateSuiteResult(
            rule_id="GATE_LANCE",
            passed=False,
            errors=[f"Failed to connect to LanceDB {lancedb_dir}: {exc}"],
        )

    missing = sorted(req_tables - existing)
    if missing:
        errors.append(f"Missing required LanceDB tables: {missing}")

    for tname in sorted(req_tables & existing):
        try:
            tbl: Any = db.open_table(tname)
            cnt = int(tbl.count_rows())
        except Exception as exc:
            errors.append(f"Failed to inspect LanceDB table {tname!r}: {exc}")
            continue

        must_non_empty = require_all_non_empty or (tname in _CORE_LANCE_TABLES)
        if must_non_empty and cnt <= 0:
            errors.append(f"LanceDB table {tname!r} is empty (count={cnt}).")

        if cnt > 0 and hasattr(tbl, "list_indices"):
            try:
                indices = list(tbl.list_indices())
            except Exception as exc:
                errors.append(f"Failed to list indices for LanceDB table {tname!r}: {exc}")
                continue
            has_fts = any(
                str(getattr(idx, "index_type", "")).upper() == "FTS"
                or "fts" in str(getattr(idx, "name", "")).lower()
                for idx in indices
            )
            if not has_fts:
                errors.append(
                    f"LanceDB table {tname!r} has {cnt} rows but is missing an FTS index."
                )

    return GateSuiteResult(rule_id="GATE_LANCE", passed=not errors, errors=errors)


_HC_PART_RE = re.compile(r"court=([^/]+)/decade=([^/.]+)")
_DC_PART_RE = re.compile(r"state=([^/]+)/year=([^/.]+)")


def _partition_logical_key(part: PartitionEntry) -> tuple[Any, ...]:
    rel_key = _RELEASE_PREFIX_RE.sub("", part.s3_key.lstrip("/"))
    hc_match = _HC_PART_RE.search(rel_key)
    if hc_match or (part.court_code and part.court_code != "SCI"):
        court = part.court_code or (hc_match.group(1) if hc_match else "")
        decade = (
            hc_match.group(2)
            if hc_match
            else (f"{(int(part.year_min) // 10) * 10}s" if part.year_min else "unknown")
        )
        return ("hc", court, decade)
    dc_match = _DC_PART_RE.search(rel_key)
    if part.state_code or dc_match:
        state = part.state_code or (dc_match.group(1) if dc_match else "")
        yr = dc_match.group(2) if dc_match else str(part.year_min or part.year_max or "unknown")
        return ("dc", state, yr)
    if part.forum_code:
        return ("tribunal", part.forum_code)
    if part.regulator_code:
        return ("regulator", part.regulator_code)
    if part.court_code == "SCI" or "parquet/supreme_court/" in rel_key:
        return ("sc", Path(rel_key).name)
    return ("__s3_key__", rel_key)


def _dataset_row_total(ds: Any) -> int:
    part_sum = sum(int(p.rows or 0) for p in ds.partitions)
    return max(int(ds.row_count or 0), part_sum)


def check_baseline_regression(
    *,
    manifest_path: Path | None,
    baseline_manifest: CorpusManifest | Path,
    lancedb_dir: Path | None = None,
    delta_mode: bool = False,
    min_retention_ratio: float = 0.90,
    allow_regression: bool = False,
) -> GateSuiteResult:
    """Verify candidate (or simulated delta-merged) corpus does not regress vs baseline."""
    if allow_regression:
        return GateSuiteResult(rule_id="GATE_ANTI_REGRESSION", passed=True, errors=[])

    errors: list[str] = []
    try:
        baseline = (
            baseline_manifest
            if isinstance(baseline_manifest, CorpusManifest)
            else load_manifest(Path(baseline_manifest))
        )
    except Exception as exc:
        return GateSuiteResult(
            rule_id="GATE_ANTI_REGRESSION",
            passed=False,
            errors=[f"Failed to load baseline_manifest: {exc}"],
        )

    if manifest_path is None or not manifest_path.is_file():
        return GateSuiteResult(
            rule_id="GATE_ANTI_REGRESSION",
            passed=False,
            errors=[f"Cannot verify anti-regression: missing candidate manifest {manifest_path}"],
        )

    candidate = load_manifest(manifest_path)
    ratio = max(0.0, float(min_retention_ratio))

    if not delta_mode:
        for ds_name, base_ds in baseline.datasets.items():
            base_rows = _dataset_row_total(base_ds)
            if base_rows <= 0:
                continue
            cand_ds = candidate.datasets.get(ds_name)
            if cand_ds is None:
                errors.append(
                    f"Baseline dataset {ds_name!r} (rows={base_rows}) is missing from candidate manifest."
                )
                continue
            cand_rows = _dataset_row_total(cand_ds)
            min_allowed = int(base_rows * ratio)
            if cand_rows < min_allowed:
                errors.append(
                    f"Dataset {ds_name!r} regressed from {base_rows} to {cand_rows} rows "
                    f"(< {ratio:.0%} retention floor of {min_allowed})."
                )

        if baseline.lancedb_tables and lancedb_dir is not None and lancedb_dir.is_dir():
            try:
                db: Any = lancedb.connect(str(lancedb_dir))
                res = db.list_tables() if hasattr(db, "list_tables") else db.table_names()
                existing = set(getattr(res, "tables", res))
                for tname in sorted(baseline.lancedb_tables):
                    if tname not in existing:
                        errors.append(f"Baseline LanceDB table {tname!r} missing in full mode.")
                    else:
                        cnt = int(db.open_table(tname).count_rows())
                        if cnt <= 0:
                            errors.append(f"Baseline LanceDB table {tname!r} is empty in full mode.")
            except Exception as exc:
                errors.append(f"Failed to verify baseline LanceDB tables: {exc}")
    else:
        for ds_name, cand_ds in candidate.datasets.items():
            base_ds_opt = baseline.datasets.get(ds_name)
            if base_ds_opt is None:
                continue
            base_by_key = {_partition_logical_key(p): p for p in base_ds_opt.partitions}
            cand_by_key = {_partition_logical_key(p): p for p in cand_ds.partitions}

            overlap_base_rows = sum(
                int(base_by_key[k].rows or 0) for k in cand_by_key if k in base_by_key
            )
            overlap_cand_rows = sum(
                int(cand_by_key[k].rows or 0) for k in cand_by_key if k in base_by_key
            )
            if overlap_base_rows > 0 and overlap_cand_rows < int(overlap_base_rows * ratio):
                errors.append(
                    f"Delta dataset {ds_name!r} overlapping partitions regressed from "
                    f"{overlap_base_rows} to {overlap_cand_rows} rows (< {ratio:.0%} floor)."
                )

            merged_by_key = dict(base_by_key)
            merged_by_key.update(cand_by_key)
            merged_rows = sum(int(p.rows or 0) for p in merged_by_key.values())
            base_rows = _dataset_row_total(base_ds_opt)
            if base_rows > 0 and merged_rows < int(base_rows * ratio):
                errors.append(
                    f"Delta-merged dataset {ds_name!r} regressed from {base_rows} to {merged_rows} rows "
                    f"(< {ratio:.0%} retention floor)."
                )

    return GateSuiteResult(rule_id="GATE_ANTI_REGRESSION", passed=not errors, errors=errors)


def collect_artifact_sha256s(
    data_dir: Path,
    *,
    precomputed_shas: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Compute SHA-256 checksums for `nyaya-core.sqlite`, `manifest.json`, Parquet partitions, and `lancedb/`."""
    checksums: dict[str, str] = {}
    sqlite_path = data_dir / "nyaya-core.sqlite"
    if sqlite_path.is_file():
        checksums["nyaya-core.sqlite"] = _sha256_file(sqlite_path)
    manifest_path = data_dir / "manifest.json"
    if manifest_path.is_file():
        checksums["manifest.json"] = _sha256_file(manifest_path)
        manifest = load_manifest(manifest_path)
        for ds in manifest.datasets.values():
            for part in ds.partitions:
                if precomputed_shas is not None and part.s3_key in precomputed_shas:
                    checksums[part.s3_key] = precomputed_shas[part.s3_key]
                    continue
                pfile = _resolve_local_partition_file(data_dir, part.s3_key)
                if pfile.is_file():
                    checksums[part.s3_key] = _sha256_file(pfile)
    lancedb_dir = data_dir / "lancedb"
    if lancedb_dir.is_dir():
        for fpath in sorted(p for p in lancedb_dir.rglob("*") if p.is_file()):
            rel = f"lancedb/{fpath.relative_to(lancedb_dir).as_posix()}"
            checksums[rel] = _sha256_file(fpath)
    return checksums


def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _resolve_landmark_pdf_url(
    pdf_s3_bucket: str | None,
    pdf_s3_key: str | None,
    source_url: str | None,
) -> str | None:
    bucket = (pdf_s3_bucket or "").strip()
    key = (pdf_s3_key or "").strip()
    if bucket and key:
        if bucket not in ALLOWED_PDF_BUCKETS:
            return None
        if any(bad in key for bad in ("..", "%", "?", "#", "\\", "//")):
            return None
        clean_key = key.lstrip("/")
        if not clean_key:
            return None
        return f"https://{bucket}.s3.ap-south-1.amazonaws.com/{clean_key}"

    raw_url = (source_url or "").strip()
    if not raw_url:
        return None
    parsed = urlsplit(raw_url)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
    ):
        return None
    host = parsed.hostname.lower()
    suffix = ".s3.ap-south-1.amazonaws.com"
    if not host.endswith(suffix):
        return None
    host_bucket = host[: -len(suffix)]
    if host_bucket not in ALLOWED_PDF_BUCKETS:
        return None
    if not parsed.path.lower().endswith(".pdf"):
        return None
    if any(bad in parsed.path for bad in ("..", "%", "\\", "//")):
        return None
    return raw_url


def _fetch_s3_pdf_bytes(url: str) -> bytes:
    timeout = httpx.Timeout(connect=15.0, read=60.0, write=15.0, pool=15.0)
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            with httpx.Client(follow_redirects=False, timeout=timeout) as client:
                with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    cl_raw = resp.headers.get("Content-Length")
                    if cl_raw is not None:
                        try:
                            cl_int = int(cl_raw)
                        except ValueError:
                            cl_int = -1
                        if cl_int > _LANDMARK_MAX_PDF_BYTES:
                            raise ValueError(
                                f"Landmark PDF Content-Length {cl_int} exceeds 200 MiB cap."
                            )
                    buf = bytearray()
                    for chunk in resp.iter_bytes(65_536):
                        if not chunk:
                            continue
                        buf.extend(chunk)
                        if len(buf) > _LANDMARK_MAX_PDF_BYTES:
                            raise ValueError("Streamed landmark PDF exceeds 200 MiB size limit.")
                    return bytes(buf)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if code != 429 and code < 500:
                raise
            last_exc = exc
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_exc = exc

        if attempt < 2:
            delay = (0.5 * (2**attempt)) + random.uniform(0.0, 0.25)
            time.sleep(delay)

    assert last_exc is not None
    raise last_exc


def _measure_lancedb_landmarks_and_urls(
    lancedb_dir: Path,
) -> tuple[dict[str, int], dict[str, list[str]]]:
    lengths: dict[str, int] = {cite: 0 for cite, _ in _LANDMARK_SPECS}
    urls: dict[str, list[str]] = {cite: [] for cite, _ in _LANDMARK_SPECS}
    if not lancedb_dir.is_dir():
        return lengths, urls
    try:
        db: Any = lancedb.connect(str(lancedb_dir))
        if hasattr(db, "list_tables"):
            res = db.list_tables()
            table_names = set(getattr(res, "tables", res))
        else:
            table_names = set(db.table_names())
        if "sc_chunks" not in table_names:
            return lengths, urls

        tbl: Any = db.open_table("sc_chunks")
        schema_cols = set(tbl.schema.names)
        if "text" not in schema_cols:
            return lengths, urls

        select_cols = [
            c
            for c in ("case_id", "air_citation", "scc_citation", "text", "source_url")
            if c in schema_cols
        ]
        for cite, default_case_id in _LANDMARK_SPECS:
            clauses: list[str] = []
            if "case_id" in schema_cols:
                clauses.append(f"case_id = {_sql_str(default_case_id)}")
            if "air_citation" in schema_cols:
                clauses.append(f"air_citation = {_sql_str(cite)}")
            if "scc_citation" in schema_cols:
                clauses.append(f"scc_citation = {_sql_str(cite)}")
            if not clauses:
                continue

            rows: list[dict[str, Any]] = (
                tbl.search()
                .where(" OR ".join(clauses))
                .select(select_cols)
                .limit(1_000_000)
                .to_list()
            )
            by_case: dict[str, int] = {}
            seen_urls: set[str] = set()
            for row in rows:
                cid = str(row.get("case_id") or default_case_id)
                by_case[cid] = by_case.get(cid, 0) + len(str(row.get("text") or ""))
                src_u = str(row.get("source_url") or "").strip()
                if src_u and src_u not in seen_urls:
                    seen_urls.add(src_u)
                    urls[cite].append(src_u)
            if by_case:
                lengths[cite] = max(lengths[cite], max(by_case.values()))
    except Exception as exc:
        log.warning("Failed to measure landmark lengths from LanceDB %s: %s", lancedb_dir, exc)
    return lengths, urls


def _measure_lancedb_landmark_lengths(lancedb_dir: Path) -> dict[str, int]:
    lengths, _ = _measure_lancedb_landmarks_and_urls(lancedb_dir)
    return lengths


def collect_landmark_char_lengths(
    data_dir: Path,
    *,
    fetch_s3_pdfs: bool = True,
    pdf_bytes_loader: Callable[[str], bytes] | None = None,
) -> dict[str, int]:
    """Measure landmark judgment character lengths from local LanceDB/SQLite and S3 PDFs."""
    root = Path(data_dir)
    lengths, lance_urls = _measure_lancedb_landmarks_and_urls(root / "lancedb")
    loader = pdf_bytes_loader or _fetch_s3_pdf_bytes

    sqlite_path = root / "nyaya-core.sqlite"
    if sqlite_path.is_file():
        con = sqlite3.connect(sqlite_path)
        con.row_factory = sqlite3.Row
        try:
            cols = {
                str(r["name"])
                for r in con.execute("PRAGMA table_info(judgments_meta)").fetchall()
            }
            if cols:
                where_parts: list[str] = []
                has_case_id = "case_id" in cols
                has_air = "air_citation" in cols
                has_scc = "scc_citation" in cols
                if has_case_id:
                    where_parts.append("case_id = ?")
                if has_air:
                    where_parts.append("lower(coalesce(air_citation, '')) = lower(?)")
                if has_scc:
                    where_parts.append("lower(coalesce(scc_citation, '')) = lower(?)")
                select_fields: list[str] = []
                if "snippet" in cols:
                    select_fields.append("snippet")
                for col_name in ("pdf_s3_bucket", "pdf_s3_key", "source_url"):
                    if col_name in cols:
                        select_fields.append(col_name)
                if where_parts and select_fields:
                    query = (
                        f"SELECT {', '.join(select_fields)} FROM judgments_meta "
                        f"WHERE {' OR '.join(where_parts)}"
                    )
                    for cite, default_case_id in _LANDMARK_SPECS:
                        params: list[str] = []
                        if has_case_id:
                            params.append(default_case_id)
                        if has_air:
                            params.append(cite)
                        if has_scc:
                            params.append(cite)
                        rows = con.execute(query, params).fetchall()

                        if "snippet" in cols:
                            for row in rows:
                                snip_len = len(str(row["snippet"] or ""))
                                if snip_len > lengths[cite]:
                                    lengths[cite] = snip_len

                        if lengths[cite] >= _LANDMARK_MIN_CHARS or not fetch_s3_pdfs:
                            continue

                        for row in rows:
                            bucket = row["pdf_s3_bucket"] if "pdf_s3_bucket" in cols else None
                            key = row["pdf_s3_key"] if "pdf_s3_key" in cols else None
                            src_url = row["source_url"] if "source_url" in cols else None
                            pdf_url = _resolve_landmark_pdf_url(bucket, key, src_url)
                            if pdf_url is None:
                                continue
                            try:
                                pdf_bytes = loader(pdf_url)
                                extracted = extract_pdf_bytes(
                                    pdf_bytes,
                                    max_bytes=_LANDMARK_MAX_PDF_BYTES,
                                    max_pages=_LANDMARK_MAX_PDF_PAGES,
                                )
                                lengths[cite] = max(lengths[cite], len(extracted.full_text))
                            except Exception as exc:
                                log.warning(
                                    "Failed to fetch/extract landmark PDF for %s from %s: %s",
                                    cite,
                                    pdf_url,
                                    exc,
                                )
                            if lengths[cite] >= _LANDMARK_MIN_CHARS:
                                break
        finally:
            con.close()

    if fetch_s3_pdfs:
        for cite, _ in _LANDMARK_SPECS:
            if lengths[cite] >= _LANDMARK_MIN_CHARS:
                continue
            for src_url in lance_urls.get(cite, ()):
                pdf_url = _resolve_landmark_pdf_url(None, None, src_url)
                if pdf_url is None:
                    continue
                try:
                    pdf_bytes = loader(pdf_url)
                    extracted = extract_pdf_bytes(
                        pdf_bytes,
                        max_bytes=_LANDMARK_MAX_PDF_BYTES,
                        max_pages=_LANDMARK_MAX_PDF_PAGES,
                    )
                    lengths[cite] = max(lengths[cite], len(extracted.full_text))
                except Exception as exc:
                    log.warning(
                        "Failed to fetch/extract LanceDB landmark PDF for %s from %s: %s",
                        cite,
                        pdf_url,
                        exc,
                    )
                if lengths[cite] >= _LANDMARK_MIN_CHARS:
                    break

    return lengths


def _iter_sqlite_record_batches(
    con: sqlite3.Connection,
    batch_size: int = 2000,
) -> Any:
    for sql in (
        "SELECT p.doc_id, p.text, p.text_sha256, p.source_id, p.source_url, p.commercial_safe, "
        "s.license_spdx, s.terms_status "
        "FROM provisions p JOIN sources s ON p.source_id = s.source_id",
        "SELECT jm.case_id AS doc_id, jm.title AS text, jm.text_sha256, jm.source_id, "
        "jm.source_url, jm.commercial_safe, s.license_spdx, s.terms_status "
        "FROM judgments_meta jm JOIN sources s ON jm.source_id = s.source_id",
    ):
        cur = con.execute(sql)
        while True:
            rows = cur.fetchmany(batch_size)
            if not rows:
                break
            yield [dict(r) for r in rows]


_METADATA_SCAN_QUERIES: tuple[str, ...] = (
    "SELECT act_id AS doc_id, short_name, full_name, act_number FROM acts",
    "SELECT doc_id, title, chapter_title, part FROM provisions",
    "SELECT case_id AS doc_id, court_name, bench, cnr, neutral_citation, air_citation, "
    "scc_citation, scr_citation, title, petitioner, respondent, judge_coram, author_judge, "
    "disposal_nature, case_type, acts_cited_json, pdf_s3_bucket, pdf_s3_key, source_url "
    "FROM judgments_meta",
    "SELECT from_id AS doc_id, para_ref, quoting_excerpt FROM citation_edges",
    "SELECT court AS doc_id, court, case_number, cnr, item_number, parties, purpose, bench, "
    "judge, advocates, source_url FROM cause_lists",
)


def _iter_sqlite_metadata_batches(
    con: sqlite3.Connection,
    batch_size: int = 2000,
) -> Any:
    """Yield metadata-column batches from every text-bearing SQLite table."""
    for sql in _METADATA_SCAN_QUERIES:
        try:
            cur = con.execute(sql)
        except sqlite3.OperationalError:
            continue
        while True:
            rows = cur.fetchmany(batch_size)
            if not rows:
                break
            yield [dict(r) for r in rows]


def run_quality_gate(
    data_dir: Path | str | None = None,
    *,
    strict_landmarks: bool = False,
    landmark_char_lengths: Mapping[str, int] | None = None,
    fetch_s3_landmarks: bool = True,
    write_gate_pass: bool = True,
    baseline_manifest: CorpusManifest | Path | None = None,
    delta_mode: bool = False,
    expected_lance_tables: set[str] | None = None,
    min_retention_ratio: float = 0.90,
    allow_regression: bool = False,
) -> GateReport:
    """Run all Legal Integrity Gate suites against `data_dir` (and checked-in YAML tables).

    When `passed` is True and `data_dir` is supplied with `write_gate_pass=True`,
    writes signed `gate-pass.json` binding exact artifact SHA-256 digests.
    Unlinks any stale `gate-pass.json` whenever the gate fails.
    """
    root = Path(data_dir) if data_dir is not None else None
    sqlite_path = (root / "nyaya-core.sqlite") if root is not None else None
    manifest_path = (root / "manifest.json") if root is not None else None
    lancedb_dir = (root / "lancedb") if root is not None else None

    resolved_landmark_lengths: dict[str, int] | None = (
        dict(landmark_char_lengths) if landmark_char_lengths is not None else None
    )
    if strict_landmarks and resolved_landmark_lengths is None and root is not None:
        resolved_landmark_lengths = collect_landmark_char_lengths(
            root,
            fetch_s3_pdfs=fetch_s3_landmarks,
        )

    db_amendments: list[dict[str, Any]] | None = None
    db_concordance: list[dict[str, Any]] | None = None
    db_invalidations: list[dict[str, Any]] | None = None

    quality_errors: list[str] = []
    licensing_record_errors: list[str] = []
    exclusion_errors: list[str] = []
    owasp_errors: list[str] = []

    if sqlite_path is not None and sqlite_path.is_file():
        con = sqlite3.connect(sqlite_path)
        con.row_factory = sqlite3.Row
        try:
            for batch in _iter_sqlite_record_batches(con, batch_size=2000):
                q_res = check_extraction_quality(texts=batch)
                if not q_res.passed:
                    quality_errors.extend(q_res.errors)
                for rec in batch:
                    _check_licensing_record(rec, licensing_record_errors)
                ex_res = check_statutory_exclusions(records=batch)
                if not ex_res.passed:
                    exclusion_errors.extend(ex_res.errors)
                ow_res = check_owasp_llm01(records=batch)
                if not ow_res.passed:
                    owasp_errors.extend(ow_res.errors)

            for batch in _iter_sqlite_metadata_batches(con, batch_size=2000):
                ex_res = check_statutory_exclusions(records=batch)
                if not ex_res.passed:
                    exclusion_errors.extend(ex_res.errors)
                ow_res = check_owasp_llm01(records=batch)
                if not ow_res.passed:
                    owasp_errors.extend(ow_res.errors)

            inval_by_amend_no: dict[int, str] = {}
            for r in con.execute("SELECT target_doc_id, effect FROM judicial_invalidations").fetchall():
                tdoc = str(r["target_doc_id"])
                if tdoc.startswith("constitution:amend:"):
                    num_str = tdoc.rsplit(":", 1)[-1]
                    if num_str.isdigit():
                        inval_by_amend_no[int(num_str)] = str(r["effect"])

            amend_rows = con.execute(
                "SELECT amendment_no, enacted_date, articles_affected FROM provision_amendments "
                "WHERE target_act_id = 'constitution' AND amendment_no IS NOT NULL"
            ).fetchall()
            if not delta_mode or len(amend_rows) >= 106:
                db_amendments = [
                    {
                        "number": int(ar["amendment_no"]),
                        "year": int(str(ar["enacted_date"])[:4])
                        if int(ar["amendment_no"]) not in {2, 3, 25, 30, 32, 35, 43, 44, 46, 51, 54, 61, 62, 63, 73, 74, 75, 79, 84, 85, 88, 91, 92, 93, 95, 97, 98, 104}
                        else None,
                        "enacted_date": str(ar["enacted_date"]),
                        "status": inval_by_amend_no.get(int(ar["amendment_no"]), "in_force"),
                        "articles_affected": [
                            x.strip()
                            for x in str(ar["articles_affected"] or "").split(",")
                            if x.strip()
                        ],
                    }
                    for ar in amend_rows
                ]

            conc_rows = con.execute(
                "SELECT ao.short_name AS old_act, po.ref AS old_ref, "
                "an.short_name AS new_act, pn.ref AS new_ref, "
                "c.mapping_type, c.substantive_delta "
                "FROM concordance c "
                "JOIN provisions po ON c.old_doc_id = po.doc_id "
                "JOIN acts ao ON po.act_id = ao.act_id "
                "LEFT JOIN provisions pn ON c.new_doc_id = pn.doc_id "
                "LEFT JOIN acts an ON pn.act_id = an.act_id"
            ).fetchall()
            if not delta_mode or conc_rows:
                db_concordance = [
                    {
                        "old_act": "IEA" if str(cr["old_act"]) == "EvidenceAct" else str(cr["old_act"]),
                        "old_ref": str(cr["old_ref"]),
                        "new_act": str(
                            cr["new_act"]
                            or ("ITAct2025" if str(cr["old_act"]).upper() == "ITACT1961" else "BNS")
                        ),
                        "new_ref": str(cr["new_ref"] or "NONE"),
                        "new_base_ref": str(cr["new_ref"] or "NONE").split("(", 1)[0],
                        "mapping_type": str(cr["mapping_type"]),
                        "substantive_delta": str(cr["substantive_delta"]),
                    }
                    for cr in conc_rows
                ]

            inv_rows = con.execute(
                "SELECT target_doc_id, effect FROM judicial_invalidations"
            ).fetchall()
            if not delta_mode or inv_rows:
                db_invalidations = [dict(ir) for ir in inv_rows]
        finally:
            con.close()

    precomputed_shas: dict[str, str] = {}
    licensing_suite = check_licensing_and_provenance(
        records=(),
        manifest_path=manifest_path,
        require_manifest=(root is not None),
        precomputed_shas=precomputed_shas,
    )
    if licensing_record_errors:
        licensing_suite = GateSuiteResult(
            rule_id="GATE_LICENSING",
            passed=False,
            errors=[*licensing_record_errors, *licensing_suite.errors],
        )

    suites: list[GateSuiteResult] = [
        check_amendments(db_amendments),
        check_concordance(
            db_concordance,
            require_tax=(db_concordance is None or not delta_mode),
        ),
        check_invalidations(db_invalidations),
        check_coverage_and_non_truncation(
            sqlite_path=sqlite_path,
            landmark_char_lengths=resolved_landmark_lengths,
            strict_landmarks=strict_landmarks,
            require_sqlite=(root is not None and not delta_mode),
        ),
        GateSuiteResult(
            rule_id="GATE_EXTRACTION_QUALITY",
            passed=not quality_errors,
            errors=quality_errors,
        ),
        licensing_suite,
        GateSuiteResult(
            rule_id="GATE_STATUTORY_EXCLUSIONS",
            passed=not exclusion_errors,
            errors=exclusion_errors,
        ),
        GateSuiteResult(
            rule_id="GATE_OWASP_LLM01",
            passed=not owasp_errors,
            errors=owasp_errors,
        ),
    ]

    if root is not None and lancedb_dir is not None:
        suites.append(
            check_lance_tables(
                lancedb_dir,
                expected_tables=expected_lance_tables,
                delta_mode=delta_mode,
                require_all_non_empty=(
                    strict_landmarks or delta_mode or expected_lance_tables is not None
                ),
            )
        )

    if root is not None and baseline_manifest is not None:
        suites.append(
            check_baseline_regression(
                manifest_path=manifest_path,
                baseline_manifest=baseline_manifest,
                lancedb_dir=lancedb_dir,
                delta_mode=delta_mode,
                min_retention_ratio=min_retention_ratio,
                allow_regression=allow_regression,
            )
        )

    all_passed = all(s.passed for s in suites)
    checked_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    artifact_shas = (
        collect_artifact_sha256s(root, precomputed_shas=precomputed_shas)
        if root is not None
        else {}
    )

    report = GateReport(
        passed=all_passed,
        checked_at=checked_at,
        results=suites,
        artifact_sha256s=artifact_shas,
        landmark_char_lengths=resolved_landmark_lengths or {},
        strict_landmarks=strict_landmarks,
        delta_mode=delta_mode,
    )

    if root is not None:
        gate_pass_path = root / "gate-pass.json"
        if all_passed and write_gate_pass:
            root.mkdir(parents=True, exist_ok=True)
            gate_pass_path.write_text(
                json.dumps(report.to_dict(), indent=2),
                encoding="utf-8",
            )
        elif not all_passed:
            gate_pass_path.unlink(missing_ok=True)

    return report
