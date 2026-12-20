"""Shared Indian legal citation parser, court canonicalizer, and verifier.

Single source of truth imported by MCP tools (``verify_citations``,
``get_provision``, ``get_judgment``), ingestion citation edge extraction, and
the native MCP preview agent.
"""

from __future__ import annotations

import bisect
import json
import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

from .limits import MAX_CHAIN_REFS, MAX_PARSED_CITATIONS, MAX_TOOL_PAYLOAD_CHARS
from .sanitize import BIDI_RE, strip_control_chars

log = logging.getLogger("nyaya.citations")

CitationKind = Literal[
    "cnr",
    "sc_neutral",
    "hc_neutral",
    "air",
    "scc",
    "scr",
    "other_reporter",
    "constitution_article",
    "constitution_schedule",
    "cpc_order_rule",
    "statute_section",
    "regulation_clause",
    "constitution_amendment",
]

CITATION_MARKER_RE = re.compile(
    r"\[\[act:\s{0,16}([^,\]]{0,512})\s{0,16},"
    r"\s{0,16}ref:\s{0,16}([^\]]{0,2048})\s{0,16}\]\]"
)

# Bound marker verification so an attacker-influenced model answer cannot force
# unbounded scanning or per-marker candidate parsing.
_MAX_MARKER_ANSWER_CHARS = MAX_TOOL_PAYLOAD_CHARS
_MAX_INLINE_MARKERS = 1000


class ParsedCitation(BaseModel):
    raw_text: str
    span: tuple[int, int] | None = None
    kind: CitationKind
    canonical_key: str
    act_or_court: str | None = None
    base_ref: str
    sub_ref: str | None = None
    components: dict[str, str | int | None] = Field(default_factory=dict)


# Static built-in alias table so standalone callers work without SQLite.
_DEFAULT_ALIAS_MAP: dict[str, str] = {
    "ipc": "IPC",
    "indian penal code": "IPC",
    "penal code": "IPC",
    "bns": "BNS",
    "bharatiya nyaya sanhita": "BNS",
    "nyaya sanhita": "BNS",
    "crpc": "CrPC",
    "code of criminal procedure": "CrPC",
    "criminal procedure code": "CrPC",
    "bnss": "BNSS",
    "bharatiya nagarik suraksha sanhita": "BNSS",
    "nagarik suraksha sanhita": "BNSS",
    "iea": "EvidenceAct",
    "indian evidence act": "EvidenceAct",
    "evidence act": "EvidenceAct",
    "evidenceact": "EvidenceAct",
    "bsa": "BSA",
    "bharatiya sakshya adhiniyam": "BSA",
    "sakshya adhiniyam": "BSA",
    "cpc": "CPC",
    "code of civil procedure": "CPC",
    "civil procedure code": "CPC",
    "constitution": "Constitution",
    "the constitution": "Constitution",
    "constitution of india": "Constitution",
    "it act": "ITAct",
    "itact": "ITAct",
    "information technology act": "ITAct",
    "companies": "CompaniesAct2013",
    "companies act": "CompaniesAct2013",
    "companies act 2013": "CompaniesAct2013",
    "companiesact2013": "CompaniesAct2013",
    "ica": "ContractAct",
    "contract act": "ContractAct",
    "indian contract act": "ContractAct",
    "indian contract act, 1872": "ContractAct",
    "tpa": "TransferOfPropertyAct",
    "transfer of property act": "TransferOfPropertyAct",
    "sra": "SpecificReliefAct",
    "specific relief act": "SpecificReliefAct",
    "specific relief act, 1963": "SpecificReliefAct",
    "ni act": "NIAct",
    "niact": "NIAct",
    "negotiable instruments act": "NIAct",
    "negotiable instruments act, 1881": "NIAct",
    "ibc": "IBC",
    "insolvency and bankruptcy code": "IBC",
    "sarfaesi": "SARFAESI",
    "arbitration": "ArbitrationAct",
    "arbitration act": "ArbitrationAct",
    "arbitration and conciliation act": "ArbitrationAct",
    "arbitration and conciliation act, 1996": "ArbitrationAct",
    "consumer protection act": "ConsumerProtection",
    "consumerprotection": "ConsumerProtection",
    "cgst": "CGST",
    "central goods and services tax": "CGST",
    "igst": "IGST",
    "integrated goods and services tax": "IGST",
    "pocso": "POCSO",
    "ndps": "NDPS",
    "pmla": "PMLA",
    "uapa": "UAPA",
    "hma": "HMA",
    "hindu marriage act": "HMA",
    "limitation": "LimitationAct",
    "limitation act": "LimitationAct",
    "limitation act, 1963": "LimitationAct",
    "rti": "RTI",
    "right to information act": "RTI",
    "sebi act": "SEBIAct",
    "sebi act, 1992": "SEBIAct",
    "sebi lodr": "SEBI-LODR",
    "sebi (lodr)": "SEBI-LODR",
    "sebi-lodr": "SEBI-LODR",
    "sebi": "SEBI",
    "rbi": "RBI",
    "mh-mofa": "MH-MOFA",
    "mofa": "MH-MOFA",
    "aadhaar act": "AadhaarAct",
    "aadhaar": "AadhaarAct",
    "jj act": "JJAct",
    "hiv act": "HIVAct",
    "income tax act": "IncomeTax1961",
    "income tax act 1961": "IncomeTax1961",
    "income tax act, 1961": "IncomeTax1961",
    "income-tax act 1961": "IncomeTax1961",
    "income-tax act, 1961": "IncomeTax1961",
    "it act 1961": "IncomeTax1961",
    "it act, 1961": "IncomeTax1961",
    "ita 1961": "IncomeTax1961",
    "incometax1961": "IncomeTax1961",
    "itact1961": "IncomeTax1961",
    "itact 1961": "IncomeTax1961",
    "income tax act 2025": "IncomeTax2025",
    "income tax act, 2025": "IncomeTax2025",
    "income-tax act 2025": "IncomeTax2025",
    "income-tax act, 2025": "IncomeTax2025",
    "it act 2025": "IncomeTax2025",
    "it act, 2025": "IncomeTax2025",
    "ita 2025": "IncomeTax2025",
    "incometax2025": "IncomeTax2025",
    "itact2025": "IncomeTax2025",
    "itact 2025": "IncomeTax2025",
}

_REGULATOR_ACTS = frozenset({"SEBI-LODR", "SEBI", "RBI"})

_COURT_ALIASES: dict[str, str] = {
    "sc": "SC",
    "sci": "SC",
    "supreme court": "SC",
    "supreme court of india": "SC",
    "pc": "PC",
    "privy council": "PC",
    "dhc": "DHC",
    "del": "DHC",
    "delhi": "DHC",
    "delhi hc": "DHC",
    "delhi high court": "DHC",
    "7_26": "DHC",
    "bhc": "BHC",
    "bhc-os": "BHC",
    "bhc-as": "BHC",
    "bhc-nag": "BHC",
    "bhc-aug": "BHC",
    "bhc-goa": "BHC",
    "bom": "BHC",
    "bombay": "BHC",
    "bombay hc": "BHC",
    "bombay high court": "BHC",
    "mumbai": "BHC",
    "27_1": "BHC",
    "cal": "CAL",
    "calcutta": "CAL",
    "calcutta hc": "CAL",
    "calcutta high court": "CAL",
    "19_16": "CAL",
    "mad": "MAD",
    "mhc": "MAD",
    "madras": "MAD",
    "madras hc": "MAD",
    "madras high court": "MAD",
    "33_10": "MAD",
    "ahc": "AHC",
    "ahc-lko": "AHC",
    "all": "AHC",
    "allahabad": "AHC",
    "allahabad hc": "AHC",
    "allahabad high court": "AHC",
    "9_13": "AHC",
    "kar": "KAR",
    "khc": "KAR",
    "khc-k": "KAR",
    "khc-d": "KAR",
    "karnataka": "KAR",
    "karnataka hc": "KAR",
    "karnataka high court": "KAR",
    "29_3": "KAR",
    "ker": "KER",
    "kerala": "KER",
    "kerala hc": "KER",
    "kerala high court": "KER",
    "32_4": "KER",
    "guj": "GUJ",
    "gujarat": "GUJ",
    "gujarat hc": "GUJ",
    "gujarat high court": "GUJ",
    "24_17": "GUJ",
    "raj": "RAJ",
    "rj": "RAJ",
    "rj-jd": "RAJ",
    "rj-jp": "RAJ",
    "rajasthan": "RAJ",
    "rajasthan hc": "RAJ",
    "rajasthan high court": "RAJ",
    "8_9": "RAJ",
    "phc": "PHC",
    "phhc": "PHC",
    "p&h": "PHC",
    "punjab and haryana": "PHC",
    "punjab and haryana high court": "PHC",
    "3_22": "PHC",
    "pat": "PAT",
    "patna": "PAT",
    "patna hc": "PAT",
    "patna high court": "PAT",
    "10_8": "PAT",
    "mphc": "MPHC",
    "mphc-ind": "MPHC",
    "mphc-gwl": "MPHC",
    "mphc-jbp": "MPHC",
    "mp": "MPHC",
    "madhya pradesh": "MPHC",
    "madhya pradesh high court": "MPHC",
    "23_23": "MPHC",
    "aphc": "APHC",
    "ap": "APHC",
    "andhra pradesh": "APHC",
    "andhra pradesh high court": "APHC",
    "28_2": "APHC",
    "tshc": "TSHC",
    "thc": "TSHC",
    "telangana": "TSHC",
    "telangana high court": "TSHC",
    "36_29": "TSHC",
    "ori": "ORI",
    "ohc": "ORI",
    "orissa": "ORI",
    "odisha": "ORI",
    "orissa high court": "ORI",
    "odisha high court": "ORI",
    "21_11": "ORI",
    "gau": "GAU",
    "gauhati": "GAU",
    "guwahati": "GAU",
    "gauhati high court": "GAU",
    "18_6": "GAU",
    "jhc": "JHC",
    "jhhc": "JHC",
    "jharkhand": "JHC",
    "jharkhand high court": "JHC",
    "20_7": "JHC",
    "cghc": "CGHC",
    "chhattisgarh": "CGHC",
    "chhattisgarh high court": "CGHC",
    "22_18": "CGHC",
    "ukhc": "UKHC",
    "uhc": "UKHC",
    "uttarakhand": "UKHC",
    "uttarakhand high court": "UKHC",
    "5_15": "UKHC",
    "hphc": "HPHC",
    "himachal pradesh": "HPHC",
    "himachal pradesh high court": "HPHC",
    "2_5": "HPHC",
    "jkhc": "JKHC",
    "jkl": "JKHC",
    "jammu and kashmir": "JKHC",
    "jammu & kashmir and ladakh": "JKHC",
    "1_12": "JKHC",
    "man": "MAN",
    "manipur": "MAN",
    "14_25": "MAN",
    "meg": "MEG",
    "meghalaya": "MEG",
    "17_21": "MEG",
    "tri": "TRI",
    "tripura": "TRI",
    "16_20": "TRI",
    "sik": "SIK",
    "shc": "SIK",
    "sikkim": "SIK",
    "11_24": "SIK",
    "nclt": "NCLT",
    "national company law tribunal": "NCLT",
    "nclat": "NCLAT",
    "national company law appellate tribunal": "NCLAT",
    "itat": "ITAT",
    "income tax appellate tribunal": "ITAT",
    "ngt": "NGT",
    "national green tribunal": "NGT",
    "cat": "CAT",
    "central administrative tribunal": "CAT",
    "sat": "SAT",
    "securities appellate tribunal": "SAT",
    "aptel": "APTEL",
    "appellate tribunal for electricity": "APTEL",
    "cestat": "CESTAT",
    "customs excise and service tax appellate tribunal": "CESTAT",
    "customs, excise and service tax appellate tribunal": "CESTAT",
    "drt": "DRT",
    "debts recovery tribunal": "DRT",
    "drat": "DRAT",
    "debts recovery appellate tribunal": "DRAT",
    "cci": "CCI",
    "competition commission of india": "CCI",
    "ibbi": "IBBI",
    "insolvency and bankruptcy board of india": "IBBI",
    "tdsat": "TDSAT",
    "telecom disputes settlement and appellate tribunal": "TDSAT",
    "rera": "RERA",
    "real estate regulatory authority": "RERA",
    "reat": "RERA",
    "atfp": "ATFP",
    "appellate tribunal for forfeited property": "ATFP",
    "gst_aar": "GST_AAR",
    "gst aar": "GST_AAR",
    "ncdrc": "NCDRC",
    "national consumer disputes redressal commission": "NCDRC",
    "national consumer commission": "NCDRC",
    "scdrc": "SCDRC",
    "state consumer disputes redressal commission": "SCDRC",
    "state consumer commission": "SCDRC",
    "dcdrc": "DCDRC",
    "district consumer disputes redressal commission": "DCDRC",
    "district consumer commission": "DCDRC",
    "district consumer forum": "DCDRC",
    "aft": "AFT",
    "armed forces tribunal": "AFT",
    "rct": "RCT",
    "railway claims tribunal": "RCT",
    "cgit": "CGIT",
    "epfat": "EPFAT",
    "aeraat": "AERAAT",
}

_ROMAN_MAP: dict[str, int] = {"I": 1, "V": 5, "X": 10, "L": 50}


def _roman_or_int(val: str) -> str:
    clean = val.strip().upper()
    if clean.isdigit():
        return str(int(clean))
    m = re.fullmatch(r"([IVXL]+)([A-Z]?)", clean)
    if not m:
        return clean
    roman, suffix = m.group(1), m.group(2)
    total = 0
    prev = 0
    for ch in reversed(roman):
        cur = _ROMAN_MAP.get(ch, 0)
        if cur < prev:
            total -= cur
        else:
            total += cur
        prev = cur
    return f"{total}{suffix}" if total > 0 else clean


_CANON_TO_CODE_VARIANTS: dict[str, tuple[str, ...]] = {
    "SC": ("SC", "SCI", "Supreme Court"),
    "DHC": ("DHC", "7_26", "High Court of Delhi", "Delhi High Court"),
    "BHC": ("BHC", "27_1", "High Court of Bombay", "Bombay High Court"),
    "CAL": ("CAL", "19_16", "High Court of Calcutta", "Calcutta High Court"),
    "MAD": ("MAD", "33_10", "High Court of Madras", "Madras High Court"),
    "AHC": ("AHC", "9_13", "High Court of Allahabad", "Allahabad High Court"),
}


def canonicalize_court(raw: str | None) -> str | None:
    """Normalize a court name, abbreviation, or Dattam numeric code to canonical code."""
    if not raw:
        return None
    cleaned = BIDI_RE.sub("", strip_control_chars(raw)).strip()
    if not cleaned:
        return None
    key = re.sub(r"\s+", " ", cleaned.lower()).rstrip(".").replace("~", "_")
    if key in _COURT_ALIASES:
        return _COURT_ALIASES[key]
    if key.endswith(" high court"):
        prefix = key[: -len(" high court")].strip()
        if prefix in _COURT_ALIASES:
            return _COURT_ALIASES[prefix]
    return None


def court_code_variants(raw: str | None) -> tuple[str, ...]:
    """Return all code/name variants (canonical code + Dattam numeric code + raw) for a court."""
    if not raw or not raw.strip():
        return ()
    clean = raw.strip()
    canon = canonicalize_court(clean)
    variants: list[str] = [clean]
    if canon and canon not in variants:
        variants.append(canon)
    if canon and canon in _CANON_TO_CODE_VARIANTS:
        for v in _CANON_TO_CODE_VARIANTS[canon]:
            if v not in variants:
                variants.append(v)
    return tuple(variants)


_DATTAM_CODE_TO_NAME: dict[str, str] = {
    "SC": "Supreme Court of India",
    "SCI": "Supreme Court of India",
    "AHC": "High Court of Judicature at Allahabad",
    "9_13": "High Court of Judicature at Allahabad",
    "9~13": "High Court of Judicature at Allahabad",
    "APHC": "High Court of Andhra Pradesh",
    "28_2": "High Court of Andhra Pradesh",
    "28~2": "High Court of Andhra Pradesh",
    "BHC": "High Court of Bombay",
    "27_1": "High Court of Bombay",
    "27~1": "High Court of Bombay",
    "CAL": "High Court at Calcutta",
    "19_16": "High Court at Calcutta",
    "19~16": "High Court at Calcutta",
    "CGHC": "High Court of Chhattisgarh",
    "22_18": "High Court of Chhattisgarh",
    "22~18": "High Court of Chhattisgarh",
    "DHC": "High Court of Delhi",
    "7_26": "High Court of Delhi",
    "7~26": "High Court of Delhi",
    "GAU": "Gauhati High Court",
    "18_6": "Gauhati High Court",
    "18~6": "Gauhati High Court",
    "GUJ": "High Court of Gujarat",
    "24_17": "High Court of Gujarat",
    "24~17": "High Court of Gujarat",
    "HPHC": "High Court of Himachal Pradesh",
    "2_5": "High Court of Himachal Pradesh",
    "2~5": "High Court of Himachal Pradesh",
    "JKHC": "High Court of Jammu & Kashmir and Ladakh",
    "1_12": "High Court of Jammu & Kashmir and Ladakh",
    "1~12": "High Court of Jammu & Kashmir and Ladakh",
    "JHC": "High Court of Jharkhand",
    "20_7": "High Court of Jharkhand",
    "20~7": "High Court of Jharkhand",
    "KAR": "High Court of Karnataka",
    "29_3": "High Court of Karnataka",
    "29~3": "High Court of Karnataka",
    "KER": "High Court of Kerala",
    "32_4": "High Court of Kerala",
    "32~4": "High Court of Kerala",
    "MPHC": "High Court of Madhya Pradesh",
    "23_23": "High Court of Madhya Pradesh",
    "23~23": "High Court of Madhya Pradesh",
    "MAD": "High Court of Judicature at Madras",
    "33_10": "High Court of Judicature at Madras",
    "33~10": "High Court of Judicature at Madras",
    "MAN": "High Court of Manipur",
    "14_25": "High Court of Manipur",
    "14~25": "High Court of Manipur",
    "MEG": "High Court of Meghalaya",
    "17_21": "High Court of Meghalaya",
    "17~21": "High Court of Meghalaya",
    "ORI": "High Court of Orissa",
    "21_11": "High Court of Orissa",
    "21~11": "High Court of Orissa",
    "PAT": "High Court of Judicature at Patna",
    "10_8": "High Court of Judicature at Patna",
    "10~8": "High Court of Judicature at Patna",
    "PHC": "High Court of Punjab and Haryana",
    "3_22": "High Court of Punjab and Haryana",
    "3~22": "High Court of Punjab and Haryana",
    "RAJ": "High Court of Judicature for Rajasthan",
    "8_9": "High Court of Judicature for Rajasthan",
    "8~9": "High Court of Judicature for Rajasthan",
    "SIK": "High Court of Sikkim",
    "11_24": "High Court of Sikkim",
    "11~24": "High Court of Sikkim",
    "TSHC": "High Court for the State of Telangana",
    "36_29": "High Court for the State of Telangana",
    "36~29": "High Court for the State of Telangana",
    "TRI": "High Court of Tripura",
    "16_20": "High Court of Tripura",
    "16~20": "High Court of Tripura",
    "UKHC": "High Court of Uttarakhand",
    "5_15": "High Court of Uttarakhand",
    "5~15": "High Court of Uttarakhand",
}


def court_display_name(code: str | None) -> str | None:
    """Resolve a Dattam code (``_`` or ``~``) or canonical court code to its display name."""
    if not code:
        return None
    cleaned = BIDI_RE.sub("", strip_control_chars(code)).strip()
    if not cleaned:
        return None
    norm = cleaned.replace("~", "_").upper()
    return _DATTAM_CODE_TO_NAME.get(norm)


_JURISDICTION_NAME_MAP: dict[str, str] = {
    "central": "Central",
    "union of india": "Central",
    "andaman and nicobar islands": "AN",
    "andaman and nicobar": "AN",
    "andhra pradesh": "AP",
    "arunachal pradesh": "AR",
    "assam": "AS",
    "bihar": "BR",
    "chandigarh": "CH",
    "chhattisgarh": "CG",
    "chattisgarh": "CG",
    "dadra and nagar haveli and daman and diu": "DN",
    "dadra and nagar haveli": "DN",
    "daman and diu": "DN",
    "delhi": "DL",
    "nct of delhi": "DL",
    "national capital territory of delhi": "DL",
    "new delhi": "DL",
    "goa": "GA",
    "gujarat": "GJ",
    "haryana": "HR",
    "himachal pradesh": "HP",
    "jammu and kashmir": "JK",
    "jharkhand": "JH",
    "karnataka": "KA",
    "kerala": "KL",
    "ladakh": "LA",
    "lakshadweep": "LD",
    "madhya pradesh": "MP",
    "maharashtra": "MH",
    "manipur": "MN",
    "meghalaya": "ML",
    "mizoram": "MZ",
    "nagaland": "NL",
    "odisha": "OD",
    "orissa": "OD",
    "puducherry": "PY",
    "pondicherry": "PY",
    "punjab": "PB",
    "rajasthan": "RJ",
    "sikkim": "SK",
    "tamil nadu": "TN",
    "telangana": "TS",
    "tripura": "TR",
    "uttar pradesh": "UP",
    "uttarakhand": "UK",
    "uttaranchal": "UK",
    "west bengal": "WB",
}


def normalize_jurisdiction(jurisdiction: str | None) -> str | None:
    """Map full Indian state/UT names case-insensitively to canonical codes, preserving short codes."""
    if not jurisdiction:
        return None
    cleaned = BIDI_RE.sub("", strip_control_chars(jurisdiction)).strip()
    if not cleaned:
        return None
    key = re.sub(
        r"\s+",
        " ",
        cleaned.lower().replace("&", " and ").replace("-", " "),
    ).strip()
    if key in _JURISDICTION_NAME_MAP:
        return _JURISDICTION_NAME_MAP[key]
    return cleaned


# Priority 1..11 compiled patterns (applied strictly in order)
_CNR_RE = re.compile(r"\b([A-Z]{2}[A-Z0-9]{2}\d{2}\d{6}\d{4})\b")
_CNR_FULL_RE = re.compile(r"^([A-Z]{2})([A-Z0-9]{2})(\d{2})(\d{6})(\d{4})$")
_FIR_NUM_RE = re.compile(
    r"\b(?:"
    r"F\.?\s*I\.?\s*R\.?"
    r"|(?:Case\s+)?Crime"
    r"|C\.?\s*R\.?"
    r"|Cr\.?"
    r")\s*(?:bearing\s+)?(?:No\.?|Number|#)\s*:?\s*"
    r"(\d{1,6}[A-Z]?)"
    r"(?:\s*(?:/|-|\bof\b)\s*((?:19|20)\d{2}))?",
    re.IGNORECASE,
)
_PS_PREFIX_RE = re.compile(
    r"\b(?:Police\s+Station|P\.?\s*S\.?|Thana)\s*(?::|-|\bat\b)?\s*"
    r"([A-Za-z0-9][A-Za-z0-9\s.'-]{1,60}?)"
    r"(?=\s*(?:,|;|\.|/|\band\b|\bu/?s\b|\bunder\b|\bfor\b|\bdated\b|\bregistered\b|"
    r"\bwas\b|\bwere\b|\bis\b|\bare\b|\bhas\b|\bhave\b|\bhad\b|\bwill\b|\bwhich\b|\bwherein\b|\bpertaining\b|"
    r"\bDistrict\b|\bDistt\b|\bState\b|\bIPC\b|\bBNS\b|\bCr\.?PC\b|\bBNSS\b|"
    r"\bFIR\b|\bF\.I\.R\b|\bCrime\b|\bof\b|\bvide\b|\bbearing\b|\n|$))",
    re.IGNORECASE,
)
_PS_SUFFIX_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9\s.'-]{1,50}?)\s+(?:Police\s+Station|P\.?\s*S\.?)\b"
)
_PS_LEADING_STOP_RE = re.compile(
    r"^(?:the|at|of|in|from|to|by|with|before|concerned)\s+",
    re.IGNORECASE,
)


def parse_cnr(cnr: str | None) -> dict[str, Any] | None:
    """Validate a 16-char eCourts CNR and return parsed components + eCourts deep-link URL."""
    if not cnr:
        return None
    cleaned = BIDI_RE.sub("", strip_control_chars(cnr)).strip().upper()
    m = _CNR_FULL_RE.fullmatch(cleaned)
    if not m:
        return None
    state_code, district_code, court_complex, serial, year_str = m.groups()
    return {
        "cnr": cleaned,
        "state_code": state_code,
        "district_code": district_code,
        "court_complex": court_complex,
        "serial": serial,
        "year": int(year_str),
        "ecourts_url": (
            "https://services.ecourts.gov.in/ecourtindia_v6/"
            f"?p=casestatus/index&cnr_number={cleaned}"
        ),
    }


def _clean_police_station(raw: str | None) -> str | None:
    if not raw:
        return None
    ps = re.sub(r"\s+", " ", raw).strip(" ,.;:-")
    while True:
        stripped = _PS_LEADING_STOP_RE.sub("", ps).strip(" ,.;:-")
        if stripped == ps:
            break
        ps = stripped
    if not ps or len(ps) < 2:
        return None
    return ps


def extract_fir_references(text: str | None) -> list[dict[str, Any]]:
    """Extract deduplicated court-cited FIR metadata (``fir_number``, ``police_station``, ``year``)."""
    if not text or not text.strip():
        return []
    cleaned = BIDI_RE.sub("", strip_control_chars(text))
    matches = list(_FIR_NUM_RE.finditer(cleaned))
    if not matches:
        return []

    results: list[dict[str, Any]] = []
    index_by_key: dict[tuple[str, int | None], int] = {}

    for idx, m in enumerate(matches):
        num = m.group(1).strip().upper()
        year_raw = m.group(2)
        year = int(year_raw) if year_raw else None
        fir_number = f"{num}/{year}" if year is not None else num

        prev_end = matches[idx - 1].end() if idx > 0 else 0
        next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)

        after_win = cleaned[m.end() : min(next_start, m.end() + 140)]
        before_win = cleaned[max(prev_end, m.start() - 90) : m.start()]

        ps: str | None = None
        for win in (after_win, before_win):
            pm = _PS_PREFIX_RE.search(win)
            if pm:
                ps = _clean_police_station(pm.group(1))
                if ps:
                    break
            sm = _PS_SUFFIX_RE.search(win)
            if sm:
                ps = _clean_police_station(sm.group(1))
                if ps:
                    break

        dedup_key = (fir_number, year)
        if dedup_key in index_by_key:
            existing = results[index_by_key[dedup_key]]
            if existing.get("police_station") is None and ps is not None:
                existing["police_station"] = ps
            continue

        index_by_key[dedup_key] = len(results)
        results.append(
            {
                "fir_number": fir_number,
                "police_station": ps,
                "year": year,
            }
        )

    return results
_SC_NEUTRAL_RE = re.compile(r"\b((?:19|20)\d{2})(?:\s+INSC\s+|:INSC:)(\d{1,7})\b", re.IGNORECASE)
_HC_NEUTRAL_RE = re.compile(r"\b((?:19|20)\d{2}):([A-Z]{2,6}(?:-[A-Z]{1,4})?):(\d{1,7})\b")
_AIR_RE = re.compile(r"\bAIR\s+((?:19|20)\d{2})\s+(SC|PC|[A-Z][a-zA-Z&]{1,12})\s+(\d{1,7})\b")
_SCC_RE = re.compile(
    r"\(((?:19|20)\d{2})\)\s*(\d{1,2})\s+SCC(?:\s*\((Cri|L&S|Civ|Tax|Supp)\))?\s+(\d{1,7})\b",
    re.IGNORECASE,
)
_SCR_RE = re.compile(
    r"[\[(]((?:19|20)\d{2})[\])]\s{0,16}(?:(\d{1,2})|(Supp\.?\s{0,4}\d?))?"
    r"\s{0,16}S\.?C\.?R\.?\s{1,16}(\d{1,7})\b",
    re.IGNORECASE,
)
_OTHER_REPORTER_RE = re.compile(
    r"\b((?:19|20)\d{2})\s+(?:(\d{1,2})\s+)?(SCALE|JT|Cri\.?\s*LJ|CrLJ|SCC\s+OnLine\s+[A-Za-z]+)\s+(\d{1,6})\b",
    re.IGNORECASE,
)
_CONST_SCHED_RE = re.compile(
    r"(?:(?:of\s{1,16}(?:the\s{1,16})?)?Constitution(?:\s{1,16}of\s{1,16}India)?\s{0,16},?\s{0,16})?"
    r"(?:(\d{1,2})(?:st|nd|rd|th)?\s{0,8}Schedule|Schedule\s{0,8}(XI{1,2}|IX|X|VI{1,3}|IV|V|I{1,3}|\d{1,2}))\b"
    r"(?:\s{0,8},?\s{0,8}List\s{1,8}(I{1,3}|\d))?"
    r"(?:\s{0,8},?\s{0,8}Entry\s{1,8}(\d+[A-Z]?))?",
    re.IGNORECASE,
)
_CONST_ART_RE = re.compile(
    r"\bArt(?:icle|s)?\.?\s{0,8}(\d{1,3}[A-Z]?)((?:\([0-9a-zA-Z]+\)){0,4})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SINGLE_CPC_RULE_RE = re.compile(
    r"(?P<rule>\d{1,3}[A-Z]?)(?P<sub>(?:\([0-9a-zA-Z]+\)){0,3})"
)
_CPC_PLURAL_RE = re.compile(
    rf"(?:\bCPC\s{{0,8}},?\s{{0,8}})?\bO(?:rder)?\.?\s{{0,8}}"
    rf"(?P<order>(?=[IVX\d])(?:X{{0,3}}(?:IX|IV|V?I{{0,3}})|\d{{1,2}}[A-Z]?))\s{{0,8}},?\s{{0,8}}"
    rf"R(?:ules?|s)\.?\s{{0,8}}"
    rf"(?P<rules>\d{{1,3}}[A-Z]?(?:\([0-9a-zA-Z]+\)){{0,3}}"
    rf"(?:\s{{0,8}}(?:,|&|\band\b|\bor\b|r/w|read\s{{1,8}}with|/)\s{{0,8}}"
    rf"(?:R(?:ules?)?\.?\s{{0,8}})?\d{{1,3}}[A-Z]?(?:\([0-9a-zA-Z]+\)){{0,3}}){{1,{MAX_CHAIN_REFS}}})"
    rf"(?:\s{{1,8}}(?:of\s{{1,8}}(?:the\s{{1,8}})?)?(?:CPC|Code\s{{1,8}}of\s{{1,8}}Civil\s{{1,8}}Procedure))?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_CPC_INVERTED_RE = re.compile(
    rf"\bR(?:ules?)?\.?\s{{0,8}}"
    rf"(?P<rules>\d{{1,3}}[A-Z]?(?:\([0-9a-zA-Z]+\)){{0,3}}"
    rf"(?:\s{{0,8}}(?:,|&|\band\b|\bor\b|r/w|read\s{{1,8}}with|/)\s{{0,8}}"
    rf"(?:R(?:ules?)?\.?\s{{0,8}})?\d{{1,3}}[A-Z]?(?:\([0-9a-zA-Z]+\)){{0,3}}){{0,{MAX_CHAIN_REFS}}})"
    rf"(?:\s{{1,8}}of|\s{{0,8}},)\s{{0,8}}O(?:rder)?\.?\s{{0,8}}"
    rf"(?P<order>(?=[IVX\d])(?:X{{0,3}}(?:IX|IV|V?I{{0,3}})|\d{{1,2}}[A-Z]?))"
    rf"(?!\s{{0,8}},?\s{{0,8}}R(?:ule)?\.?\s{{0,8}}\d)"
    rf"(?:\s{{1,8}}(?:of\s{{1,8}}(?:the\s{{1,8}})?)?(?:CPC|Code\s{{1,8}}of\s{{1,8}}Civil\s{{1,8}}Procedure))?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_CPC_ORDER_RULE_RE = re.compile(
    r"(?:\bCPC\s{0,8},?\s{0,8})?\bO(?:rder)?\.?\s{0,8}(X{0,3}(?:IX|IV|V?I{0,3})|\d{1,2}[A-Z]?)\s{0,8},?\s{0,8}"
    r"R(?:ule)?\.?\s{0,8}(\d{1,3}[A-Z]?)((?:\([0-9a-zA-Z]+\)){0,3})(?![A-Za-z0-9])"
    r"(?:\s{1,8}(?:of\s{1,8}(?:the\s{1,8})?)?(?:CPC|Code\s{1,8}of\s{1,8}Civil\s{1,8}Procedure))?",
    re.IGNORECASE,
)
_CONST_AMEND_RE = re.compile(
    r"\b(\d{1,3})(?:st|nd|rd|th)\s+(?:Constitutional\s+|Constitution\s+)?Amendment(?:\s+Act(?:,?\s*\d{4})?)?\b",
    re.IGNORECASE,
)

_SINGLE_REF_RE = re.compile(
    r"(?P<base>\d{1,4}[A-Z]{0,2})(?P<sub>(?:\([0-9a-zA-Z]+\)){0,4})"
)
_CHAIN_ITEM_SEP = r"(?:,|&|\band\b|\bor\b|r/w|read\s{1,8}with|/)"
_NON_CITATION_YEAR_LOOKAHEAD = r"(?!\s{0,16}(?:INSC\b|:|SCC\b|SCR\b|SCALE\b|JT\b|Cr\.?\s*LJ\b|CrLJ\b))"
_CHAIN_EXPR = (
    rf"(?P<chain>\d{{1,4}}[A-Z]{{0,2}}{_NON_CITATION_YEAR_LOOKAHEAD}(?:\([0-9a-zA-Z]+\)){{0,4}}"
    rf"(?:\s{{0,16}}{_CHAIN_ITEM_SEP}\s{{0,16}}(?:s(?:ec(?:tion)?s?|s)?\.?\s{{0,8}})?\d{{1,4}}[A-Z]{{0,2}}{_NON_CITATION_YEAR_LOOKAHEAD}(?:\([0-9a-zA-Z]+\)){{0,4}}){{0,{MAX_CHAIN_REFS}}})"
)
_MARKER_EXPR = r"(?P<marker>s(?:ec(?:tion)?s?|s)?|Reg(?:ulation)?s?|Rules?)"


def _merged_alias_map(alias_map: Mapping[str, str] | None) -> dict[str, str]:
    """Return a fresh merged alias map (callers may mutate the copy)."""
    if isinstance(alias_map, _MergedAliasMap):
        return dict(alias_map)
    return dict(_alias_context(alias_map).merged)


class _OccupiedSpans:
    """Sorted, disjoint interval set for near-logarithmic overlap checks.

    ``parse_citations`` previously scanned a growing list for every regex match,
    which made parsing quadratic in the number of matched spans. Claimed spans
    are always disjoint, so a pair of sorted lists supports an O(log n) check.
    """

    __slots__ = ("_starts", "_ends")

    def __init__(self) -> None:
        self._starts: list[int] = []
        self._ends: list[int] = []

    def overlaps(self, span: tuple[int, int]) -> bool:
        s, e = span
        if s >= e:
            return True
        idx = bisect.bisect_left(self._starts, s)
        if idx > 0 and self._ends[idx - 1] > s:
            return True
        if idx < len(self._starts) and self._starts[idx] < e:
            return True
        return False

    def add(self, span: tuple[int, int]) -> None:
        s, e = span
        idx = bisect.bisect_left(self._starts, s)
        self._starts.insert(idx, s)
        self._ends.insert(idx, e)


def _overlaps(span: tuple[int, int], occupied: _OccupiedSpans) -> bool:
    return occupied.overlaps(span)


def _norm_sub(sub_ref: str | None) -> str:
    """Normalize a subsection/clause fragment for key comparisons."""
    if not sub_ref:
        return ""
    return re.sub(r"\s+", "", str(sub_ref)).upper()


def _log_safe(value: str, *, limit: int = 160) -> str:
    """Sanitize attacker-influenced text before it reaches a log line."""
    cleaned = strip_control_chars(str(value)).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "…"
    return cleaned


def _resolve_act_alias(raw_act: str, aliases: Mapping[str, str]) -> str:
    key = re.sub(r"\s+", " ", BIDI_RE.sub("", raw_act).strip().lower()).rstrip(".")
    return aliases.get(key, raw_act.strip())


# Alias-map normalization (whitespace/BiDi cleanup of every key), the first-word
# index and the compiled act patterns are expensive for a populated core (tens
# of thousands of act names). A single request parses 60-100 citation strings,
# so cache all of it by alias-map object identity. The cache holds a reference
# to the source map for as long as the entry lives, so an ``id()`` key cannot be
# recycled for a different object.
_MAX_ALIAS_CONTEXTS = 8
# Only aliases that actually occur in the parsed text are compiled into the
# alternation (F8/F20). Alternation cost then tracks the input rather than the
# corpus alias count. These caps bound the lookup and compile work for
# adversarial maps; normal legal text matches a handful of aliases.
_MAX_MATCHED_ALIASES = 2_000
_MAX_PUNCT_ALIASES = 2_048
_MAX_ALIAS_SCAN_BUDGET = 200_000
_MAX_COMPILED_PATTERNS = 16

_ALNUM_RUN_RE = re.compile(r"[A-Za-z0-9]+")


class _MergedAliasMap(dict[str, str]):
    """Marker type: keys and whitespace already normalized, safe to reuse in place."""


class _AliasContext:
    """Normalized alias map plus lazily built lookup structures."""

    __slots__ = ("source", "merged", "index", "patterns")

    def __init__(self, source: Mapping[str, str] | None, merged: _MergedAliasMap) -> None:
        self.source = source
        self.merged = merged
        self.index: tuple[dict[str, list[str]], list[str]] | None = None
        self.patterns: dict[
            tuple[str, ...],
            tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str] | None],
        ] = {}


_ALIAS_CONTEXT_CACHE: dict[int, _AliasContext] = {}
_ALIAS_CONTEXT_ORDER: list[int] = []


def _store_alias_context(key: int, entry: _AliasContext) -> None:
    if key in _ALIAS_CONTEXT_CACHE:
        _ALIAS_CONTEXT_CACHE[key] = entry
        return
    _ALIAS_CONTEXT_CACHE[key] = entry
    _ALIAS_CONTEXT_ORDER.append(key)
    while len(_ALIAS_CONTEXT_ORDER) > _MAX_ALIAS_CONTEXTS:
        evicted = _ALIAS_CONTEXT_ORDER.pop(0)
        _ALIAS_CONTEXT_CACHE.pop(evicted, None)


def _normalize_alias_map(alias_map: Mapping[str, str]) -> _MergedAliasMap:
    merged = _MergedAliasMap(_DEFAULT_ALIAS_MAP)
    for k, v in alias_map.items():
        clean_k = re.sub(r"\s+", " ", BIDI_RE.sub("", str(k)).strip().lower())
        if clean_k and v:
            merged[clean_k] = v
    return merged


def _alias_context(alias_map: Mapping[str, str] | None) -> _AliasContext:
    """Return the cached normalized map/index for ``alias_map`` (identity keyed)."""
    if isinstance(alias_map, _MergedAliasMap):
        entry = _ALIAS_CONTEXT_CACHE.get(id(alias_map))
        if entry is not None and entry.merged is alias_map:
            return entry
        entry = _AliasContext(alias_map, alias_map)
        _store_alias_context(id(alias_map), entry)
        return entry

    if alias_map is None:
        entry = _ALIAS_CONTEXT_CACHE.get(0)
        if entry is not None and entry.source is None:
            return entry
        entry = _AliasContext(None, _MergedAliasMap(_DEFAULT_ALIAS_MAP))
        _store_alias_context(0, entry)
        _store_alias_context(id(entry.merged), entry)
        return entry

    entry = _ALIAS_CONTEXT_CACHE.get(id(alias_map))
    if entry is not None and entry.source is alias_map:
        return entry
    entry = _AliasContext(alias_map, _normalize_alias_map(alias_map))
    _store_alias_context(id(alias_map), entry)
    _store_alias_context(id(entry.merged), entry)
    return entry


def _alias_lookup_index(
    context: _AliasContext,
) -> tuple[dict[str, list[str]], list[str]]:
    """Index aliases by their first alphanumeric run; keep punctuation-led ones aside."""
    if context.index is not None:
        return context.index
    index: dict[str, list[str]] = {}
    other: list[str] = []
    for alias in context.merged:
        run = _ALNUM_RUN_RE.match(alias)
        if run is None:
            other.append(alias)
        else:
            index.setdefault(run.group(0), []).append(alias)
    for bucket in index.values():
        # Longest first so a scan-budget cutoff never hides a specific long form.
        bucket.sort(key=len, reverse=True)
    # Bounded fallback for aliases that start with punctuation; over-inclusion is
    # harmless because the compiled pattern's lookbehind still gates matches.
    context.index = (index, other[:_MAX_PUNCT_ALIASES])
    return context.index


def _matched_aliases(text: str, context: _AliasContext) -> list[str]:
    """Return the aliases (case-insensitively) present in ``text``.

    A first-token/phrase lookup replaces compiling every corpus alias: work is
    proportional to the input text rather than to the map size, so a 50,000-char
    request cannot drive 25,000 alternation branches per position (F8). Short
    common aliases such as ``IPC`` are always found, so they can no longer be
    truncated away by a longest-first cut of the whole map (F20).
    """
    index, other = _alias_lookup_index(context)
    lowered = text.lower()
    found: dict[str, None] = {}
    scanned = 0
    for run in _ALNUM_RUN_RE.finditer(lowered):
        bucket = index.get(run.group(0))
        if not bucket:
            continue
        start = run.start()
        for alias in bucket:
            scanned += 1
            if alias not in found and lowered.startswith(alias, start):
                found[alias] = None
            if scanned >= _MAX_ALIAS_SCAN_BUDGET:
                break
        if scanned >= _MAX_ALIAS_SCAN_BUDGET:
            break
    for alias in other:
        if alias in lowered:
            found.setdefault(alias, None)

    matched = list(found)
    if len(matched) > _MAX_MATCHED_ALIASES:
        matched.sort(key=len, reverse=True)
        del matched[_MAX_MATCHED_ALIASES:]
    return matched


def _compiled_alias_patterns(
    aliases: Mapping[str, str],
    text: str,
) -> tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str] | None] | None:
    """Return ``(act_before, sec_before, bare_act)`` compiled from aliases occurring in ``text``."""
    context = _alias_context(aliases)
    matched = _matched_aliases(text, context)
    if not matched:
        return None

    cache_key = tuple(matched)
    cached = context.patterns.get(cache_key)
    if cached is not None:
        return cached

    # Longest alias first so a short alias never shadows a more specific form.
    act_keys = sorted(matched, key=len, reverse=True)
    act_alt = "|".join(re.escape(k) for k in act_keys)
    # Every whitespace run is bounded: the old prefix had two adjacent unbounded
    # ``\s*`` runs around the optional year, which backtracked quadratically on
    # "IPC" followed by a long run of spaces (F2).
    act_before_re = re.compile(
        rf"(?<![A-Za-z0-9])(?P<act>{act_alt})(?![A-Za-z0-9])"
        rf"(?:\s{{0,16}},?\s{{0,16}}(?:18|19|20)\d{{2}})?"
        rf"\s{{0,16}},?\s{{0,16}}{_MARKER_EXPR}\.?\s{{0,16}}{_CHAIN_EXPR}",
        re.IGNORECASE,
    )
    sec_before_re = re.compile(
        rf"\b{_MARKER_EXPR}\.?\s*{_CHAIN_EXPR}\s+(?:of\s+(?:the\s+)?)?(?P<act>{act_alt})(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    bare_act_keys = [
        k
        for k in act_keys
        if context.merged[k] != "Constitution" and context.merged[k] not in _REGULATOR_ACTS
    ]
    bare_act_re: re.Pattern[str] | None = None
    if bare_act_keys:
        bare_act_alt = "|".join(re.escape(k) for k in bare_act_keys)
        bare_act_re = re.compile(
            rf"(?<![A-Za-z0-9])(?P<act>{bare_act_alt})(?![A-Za-z0-9])\s+(?!(?:18|19|20)\d{{2}}(?![A-Za-z0-9]))(?P<base>\d{{1,4}}[A-Z]{{0,2}})(?!\s*(?:INSC\b|:|SCC\b|SCR\b|SCALE\b|JT\b|Cr\.?\s*LJ\b|CrLJ\b))(?P<sub>(?:\([0-9a-zA-Z]+\)){{0,4}})",
            re.IGNORECASE,
        )
    result = (act_before_re, sec_before_re, bare_act_re)

    context.patterns[cache_key] = result
    if len(context.patterns) > _MAX_COMPILED_PATTERNS:
        del context.patterns[next(iter(context.patterns))]
    return result


def parse_citations(
    text: str,
    *,
    alias_map: Mapping[str, str] | None = None,
) -> list[ParsedCitation]:
    """Parse Indian legal citations in strict specificity priority order."""
    if not text or not text.strip():
        return []

    aliases = _alias_context(alias_map).merged
    results: list[ParsedCitation] = []
    occupied = _OccupiedSpans()

    def _claim(span: tuple[int, int]) -> bool:
        if len(results) >= MAX_PARSED_CITATIONS:
            return False
        if _overlaps(span, occupied):
            return False
        occupied.add(span)
        return True

    # 1. CNR
    for m in _CNR_RE.finditer(text):
        if _claim(m.span()):
            cnr = m.group(1).upper()
            results.append(
                ParsedCitation(
                    raw_text=m.group(0),
                    span=m.span(),
                    kind="cnr",
                    canonical_key=f"judgment::CNR::{cnr}",
                    act_or_court=cnr[:4],
                    base_ref=cnr,
                    components={"cnr": cnr},
                )
            )

    # 2. SC Neutral (INSC)
    for m in _SC_NEUTRAL_RE.finditer(text):
        if _claim(m.span()):
            year, num = int(m.group(1)), int(m.group(2))
            results.append(
                ParsedCitation(
                    raw_text=m.group(0),
                    span=m.span(),
                    kind="sc_neutral",
                    canonical_key=f"judgment::INSC::{year}:{num}",
                    act_or_court="SC",
                    base_ref=f"{year} INSC {num}",
                    components={"year": year, "number": num},
                )
            )

    # 3. HC Neutral (YEAR:COURT:NUM)
    for m in _HC_NEUTRAL_RE.finditer(text):
        if _claim(m.span()):
            year = int(m.group(1))
            hc_raw = m.group(2).upper()
            num = int(m.group(3))
            results.append(
                ParsedCitation(
                    raw_text=m.group(0),
                    span=m.span(),
                    kind="hc_neutral",
                    canonical_key=f"judgment::HC_NEUTRAL::{year}:{hc_raw}:{num}",
                    act_or_court=canonicalize_court(hc_raw)
                    or canonicalize_court(hc_raw.split("-", 1)[0])
                    or hc_raw,
                    base_ref=f"{year}:{hc_raw}:{num}",
                    components={"year": year, "court": hc_raw, "number": num},
                )
            )

    # 4. AIR
    for m in _AIR_RE.finditer(text):
        if _claim(m.span()):
            year = int(m.group(1))
            raw_court = m.group(2)
            page = int(m.group(3))
            canon_court = canonicalize_court(raw_court) or raw_court.upper()
            results.append(
                ParsedCitation(
                    raw_text=m.group(0),
                    span=m.span(),
                    kind="air",
                    canonical_key=f"judgment::AIR::{year}:{canon_court}:{page}",
                    act_or_court=canon_court,
                    base_ref=f"AIR {year} {raw_court} {page}",
                    components={"year": year, "court": canon_court, "page": page},
                )
            )

    # 5. SCC
    for m in _SCC_RE.finditer(text):
        if _claim(m.span()):
            year = int(m.group(1))
            vol = int(m.group(2))
            series = (m.group(3) or "").upper()
            page = int(m.group(4))
            results.append(
                ParsedCitation(
                    raw_text=m.group(0),
                    span=m.span(),
                    kind="scc",
                    canonical_key=f"judgment::SCC::{year}:{vol}:{series}:{page}",
                    act_or_court="SC",
                    base_ref=m.group(0).strip(),
                    components={
                        "year": year,
                        "volume": vol,
                        "series": series or None,
                        "page": page,
                    },
                )
            )

    # 6. SCR
    for m in _SCR_RE.finditer(text):
        if _claim(m.span()):
            year = int(m.group(1))
            vol_str = m.group(2)
            supp = m.group(3)
            page = int(m.group(4))
            vol_key = (
                "SUPP"
                if supp
                else (str(int(vol_str)) if vol_str else "")
            )
            results.append(
                ParsedCitation(
                    raw_text=m.group(0),
                    span=m.span(),
                    kind="scr",
                    canonical_key=f"judgment::SCR::{year}:{vol_key}:{page}",
                    act_or_court="SC",
                    base_ref=m.group(0).strip(),
                    components={"year": year, "volume": vol_key or None, "page": page},
                )
            )

    # 7. Other reporters (SCALE, JT, CriLJ, SCC OnLine)
    for m in _OTHER_REPORTER_RE.finditer(text):
        if _claim(m.span()):
            year = int(m.group(1))
            vol_opt = m.group(2)
            reporter_raw = re.sub(r"\s+", " ", m.group(3).strip())
            page = int(m.group(4))
            upper_rep = reporter_raw.upper()
            if upper_rep.startswith("SCC ONLINE"):
                court_part = upper_rep.replace("SCC ONLINE", "").strip()
                key = f"judgment::SCC_ONLINE::{year}:{court_part}:{page}"
            elif "CR" in upper_rep and "LJ" in upper_rep:
                key = f"judgment::CRILJ::{year}:{vol_opt or ''}:{page}"
            else:
                key = f"judgment::{upper_rep}::{year}:{vol_opt or ''}:{page}"
            results.append(
                ParsedCitation(
                    raw_text=m.group(0),
                    span=m.span(),
                    kind="other_reporter",
                    canonical_key=key,
                    act_or_court=None,
                    base_ref=m.group(0).strip(),
                    components={"year": year, "reporter": reporter_raw, "page": page},
                )
            )

    # 8. Constitution Schedule
    for m in _CONST_SCHED_RE.finditer(text):
        if _claim(m.span()):
            sched_raw = m.group(1) or m.group(2)
            sched_num = _roman_or_int(sched_raw)
            list_part = m.group(3)
            entry_part = m.group(4)
            sub_parts: list[str] = []
            if list_part:
                sub_parts.append(f"List {list_part.upper()}")
            if entry_part:
                sub_parts.append(f"Entry {entry_part.upper()}")
            sub_ref = " ".join(sub_parts) if sub_parts else None
            results.append(
                ParsedCitation(
                    raw_text=m.group(0),
                    span=m.span(),
                    kind="constitution_schedule",
                    canonical_key=f"statute::Constitution::SCH{sched_num}",
                    act_or_court="Constitution",
                    base_ref=f"Schedule {sched_num}",
                    sub_ref=sub_ref,
                    components={"schedule": sched_num, "list": list_part, "entry": entry_part},
                )
            )

    # 9. Constitution Article
    for m in _CONST_ART_RE.finditer(text):
        if _claim(m.span()):
            base = m.group(1).upper()
            sub = m.group(2) or None
            results.append(
                ParsedCitation(
                    raw_text=m.group(0),
                    span=m.span(),
                    kind="constitution_article",
                    canonical_key=f"statute::Constitution::{base}",
                    act_or_court="Constitution",
                    base_ref=base,
                    sub_ref=sub,
                    components={"article": base},
                )
            )

    # 10. CPC Order / Rule (plural and inverted forms before single Order/Rule)
    def _emit_cpc_rule(order_raw: str, rule_raw: str, sub: str | None, raw_text: str, span: tuple[int, int]) -> None:
        order_num = _roman_or_int(order_raw)
        rule_num = rule_raw.upper()
        results.append(
            ParsedCitation(
                raw_text=raw_text,
                span=span,
                kind="cpc_order_rule",
                canonical_key=f"statute::CPC::O{order_num}-R{rule_num}",
                act_or_court="CPC",
                base_ref=f"Order {order_num} Rule {rule_num}",
                sub_ref=sub,
                components={"order": order_num, "rule": rule_num},
            )
        )

    def _emit_each_cpc_rule(
        order_raw: str, rule_matches: list[re.Match[str]], rules_start: int
    ) -> None:
        for rm in rule_matches:
            r_span = (rules_start + rm.start(), rules_start + rm.end())
            _emit_cpc_rule(
                order_raw, rm.group("rule"), rm.group("sub") or None, rm.group(0), r_span
            )

    for m in _CPC_PLURAL_RE.finditer(text):
        if _claim(m.span()):
            _emit_each_cpc_rule(
                m.group("order"),
                list(_SINGLE_CPC_RULE_RE.finditer(m.group("rules"))),
                m.start("rules"),
            )

    for m in _CPC_INVERTED_RE.finditer(text):
        if _claim(m.span()):
            order_raw = m.group("order")
            rule_matches = list(_SINGLE_CPC_RULE_RE.finditer(m.group("rules")))
            if len(rule_matches) == 1:
                # A single rule keeps the span of the whole "Rule X of Order Y" phrase.
                rm = rule_matches[0]
                _emit_cpc_rule(
                    order_raw,
                    rm.group("rule"),
                    rm.group("sub") or None,
                    m.group(0),
                    m.span(),
                )
            else:
                _emit_each_cpc_rule(order_raw, rule_matches, m.start("rules"))

    for m in _CPC_ORDER_RULE_RE.finditer(text):
        if _claim(m.span()):
            _emit_cpc_rule(
                m.group(1),
                m.group(2),
                m.group(3) or None,
                m.group(0),
                m.span(),
            )

    # 11. Constitution Amendment
    for m in _CONST_AMEND_RE.finditer(text):
        if _claim(m.span()):
            num = int(m.group(1))
            results.append(
                ParsedCitation(
                    raw_text=m.group(0),
                    span=m.span(),
                    kind="constitution_amendment",
                    canonical_key=f"amendment::Constitution::{num}",
                    act_or_court="Constitution",
                    base_ref=str(num),
                    components={"number": num},
                )
            )

    # 12. Statute sections & regulator clauses (dual-order with chained sections)
    compiled_patterns = _compiled_alias_patterns(aliases, text)
    if compiled_patterns is not None:
        act_before_re, sec_before_re, bare_act_re = compiled_patterns

        for pattern in (act_before_re, sec_before_re):
            for m in pattern.finditer(text):
                if len(results) >= MAX_PARSED_CITATIONS:
                    break
                act_span = m.span("act")
                marker_span = m.span("marker")
                if _overlaps(act_span, occupied) or _overlaps(marker_span, occupied):
                    continue
                canon_act = _resolve_act_alias(m.group("act"), aliases)
                marker = m.group("marker").lower()
                is_reg = marker.startswith("reg") or canon_act in _REGULATOR_ACTS
                kind: CitationKind = "regulation_clause" if is_reg else "statute_section"
                prefix = "regulation" if is_reg else "statute"
                chain_text = m.group("chain")
                chain_start = m.start("chain")
                matched_any = False
                for ref_m in _SINGLE_REF_RE.finditer(chain_text):
                    if len(results) >= MAX_PARSED_CITATIONS:
                        break
                    ref_span = (chain_start + ref_m.start(), chain_start + ref_m.end())
                    if _overlaps(ref_span, occupied):
                        break
                    occupied.add(ref_span)
                    matched_any = True
                    base = ref_m.group("base").upper()
                    sub = ref_m.group("sub") or None
                    results.append(
                        ParsedCitation(
                            raw_text=ref_m.group(0)
                            if len(chain_text) > len(ref_m.group(0))
                            else m.group(0),
                            span=ref_span if len(chain_text) > len(ref_m.group(0)) else m.span(),
                            kind=kind,
                            canonical_key=f"{prefix}::{canon_act}::{base}",
                            act_or_court=canon_act,
                            base_ref=base,
                            sub_ref=sub,
                            components={"act": canon_act, "marker": marker},
                        )
                    )
                if matched_any:
                    occupied.add(act_span)
                    occupied.add(marker_span)

        # 13. Bare statutory section citations without "s." (excluding Constitution, regulators, and year numbers)
        if bare_act_re is not None:
            for m in bare_act_re.finditer(text):
                if not _claim(m.span()):
                    continue
                canon_act = _resolve_act_alias(m.group("act"), aliases)
                base = m.group("base").upper()
                sub = m.group("sub") or None
                results.append(
                    ParsedCitation(
                        raw_text=m.group(0),
                        span=m.span(),
                        kind="statute_section",
                        canonical_key=f"statute::{canon_act}::{base}",
                        act_or_court=canon_act,
                        base_ref=base,
                        sub_ref=sub,
                        components={"act": canon_act, "marker": None},
                    )
                )

    results.sort(key=lambda c: c.span[0] if c.span else 0)
    return results


def parse_single_citation(
    raw: str,
    *,
    alias_map: Mapping[str, str] | None = None,
) -> ParsedCitation | None:
    """Parse a single citation string and return the primary ParsedCitation or None."""
    if not raw or not raw.strip():
        return None
    parsed = parse_citations(raw.strip(), alias_map=alias_map)
    return parsed[0] if parsed else None


def _keys_from_citation_str(
    raw: str,
    aliases: Mapping[str, str],
) -> set[str]:
    keys: set[str] = set()
    for p in parse_citations(raw, alias_map=aliases):
        keys.add(p.canonical_key)
    return keys


def _index_provision_like(
    obj: Mapping[str, Any],
    aliases: Mapping[str, str],
    out: set[str],
) -> None:
    act = obj.get("act")
    ref = obj.get("ref")
    if not act or not ref:
        return
    canon_act = _resolve_act_alias(str(act), aliases)
    ref_str = str(ref).strip()
    parsed = parse_single_citation(f"{canon_act} {ref_str}", alias_map=aliases)
    if parsed is not None:
        out.add(parsed.canonical_key)
        if parsed.sub_ref:
            out.add(_sub_scope_key(parsed.canonical_key, parsed.sub_ref))
        req_sub = obj.get("requested_sub_ref")
        sub_found = obj.get("sub_ref_found")
        if req_sub and sub_found:
            out.add(f"{parsed.canonical_key}::{_norm_sub(str(req_sub))}")
        return
    # Handle bare numeric/alphanumeric ref for statute or Constitution
    stripped = re.sub(
        r"^(?:s(?:ec(?:tion)?)?\.?\s*|art(?:icle)?\.?\s*|reg(?:ulation)?\.?\s*)",
        "",
        ref_str,
        flags=re.IGNORECASE,
    ).strip()
    m = _SINGLE_REF_RE.match(stripped)
    if m:
        base = m.group("base").upper()
        prefix = "regulation" if canon_act in _REGULATOR_ACTS else "statute"
        base_key = f"{prefix}::{canon_act}::{base}"
        out.add(base_key)
        sub = m.group("sub")
        if sub:
            out.add(_sub_scope_key(base_key, sub))
    elif canon_act == "CPC":
        cpc_p = parse_single_citation(f"CPC {ref_str}", alias_map=aliases)
        if cpc_p:
            out.add(cpc_p.canonical_key)
    elif canon_act == "Constitution":
        sched_p = parse_single_citation(f"Constitution {ref_str}", alias_map=aliases)
        if sched_p:
            out.add(sched_p.canonical_key)


def _index_judgment_like(
    obj: Mapping[str, Any],
    aliases: Mapping[str, str],
    out: set[str],
) -> None:
    case_id = obj.get("case_id")
    if case_id:
        out.add(f"judgment::CASE_ID::{str(case_id).strip().lower()}")
    for field in (
        "cnr",
        "neutral_citation",
        "air_citation",
        "scc_citation",
        "scr_citation",
        "citation",
    ):
        val = obj.get(field)
        if isinstance(val, str) and val.strip():
            out.update(_keys_from_citation_str(val, aliases))
    reps = obj.get("reporter_citations")
    if isinstance(reps, list):
        for r in reps:
            if isinstance(r, str) and r.strip():
                out.update(_keys_from_citation_str(r, aliases))


def _walk_payload(
    node: Any,
    aliases: Mapping[str, str],
    out: set[str],
) -> None:
    if isinstance(node, list):
        for item in node:
            _walk_payload(item, aliases, out)
        return
    if not isinstance(node, dict):
        return
    if isinstance(node.get("error"), dict):
        return

    _index_provision_like(node, aliases, out)
    _index_judgment_like(node, aliases, out)

    # CrossRef / StatutoryLink style {from_act, from_section, to_act, to_section} or {from_ref, to_ref}
    for act_k, sec_k in (("from_act", "from_section"), ("to_act", "to_section")):
        if node.get(act_k) and node.get(sec_k):
            _index_provision_like({"act": node[act_k], "ref": node[sec_k]}, aliases, out)

    for v in node.values():
        if isinstance(v, (dict, list)):
            _walk_payload(v, aliases, out)


_CIRCULAR_OR_NOTIF_RE = re.compile(
    r"^(?P<kind>cir(?:cular)?|notif(?:ication)?)\.?\s*(?:no\.?\s*)?(?P<num>[A-Za-z0-9_./()-]+)$",
    re.IGNORECASE,
)
_AMEND_NUM_RE = re.compile(
    r"^(?:(?P<ord>\d{1,3})(?:st|nd|rd|th)\s+(?:constitutional\s+|constitution\s+)?amendment(?:\s+act)?|amendment\s+(?P<num>\d{1,3}))$",
    re.IGNORECASE,
)


def _collect_dynamic_aliases(
    node: Any,
    aliases: dict[str, str],
) -> None:
    if isinstance(node, list):
        for item in node:
            _collect_dynamic_aliases(item, aliases)
        return
    if not isinstance(node, dict) or node.get("error"):
        return
    for key in ("act", "short_name", "from_act", "to_act"):
        val = node.get(key)
        if isinstance(val, str) and val.strip():
            clean = val.strip()
            low = clean.lower()
            if low not in aliases:
                aliases[low] = clean
    for v in node.values():
        if isinstance(v, (dict, list)):
            _collect_dynamic_aliases(v, aliases)


def _index_extra_keys(
    node: Any,
    aliases: Mapping[str, str],
    out: set[str],
) -> None:
    """Index AmendmentRecord numbers and Circular/Notification references."""
    if isinstance(node, list):
        for item in node:
            _index_extra_keys(item, aliases, out)
        return
    if not isinstance(node, dict) or node.get("error"):
        return

    num = node.get("number")
    if isinstance(num, int) and (
        "amendment_id" in node
        or "provisions_affected" in node
        or "enactment_date" in node
        or "year" in node
    ):
        raw_act = str(node.get("act") or "Constitution")
        canon_act = _resolve_act_alias(raw_act, aliases)
        out.add(f"amendment::{canon_act}::{num}")

    act = node.get("act")
    ref = node.get("ref")
    if isinstance(act, str) and act.strip() and isinstance(ref, str) and ref.strip():
        canon_act = _resolve_act_alias(act.strip(), aliases)
        m_cir = _CIRCULAR_OR_NOTIF_RE.match(ref.strip())
        if m_cir:
            k_prefix = "circular" if m_cir.group("kind").lower().startswith("cir") else "notification"
            out.add(f"{k_prefix}::{canon_act}::{m_cir.group('num').upper()}")

    for v in node.values():
        if isinstance(v, (dict, list)):
            _index_extra_keys(v, aliases, out)


def _extra_marker_keys(
    act: str,
    ref: str,
    aliases: Mapping[str, str],
) -> set[str]:
    canon_act = _resolve_act_alias(act.strip(), aliases)
    ref_clean = ref.strip()
    keys: set[str] = set()

    m_cir = _CIRCULAR_OR_NOTIF_RE.match(ref_clean)
    if m_cir:
        k_prefix = "circular" if m_cir.group("kind").lower().startswith("cir") else "notification"
        keys.add(f"{k_prefix}::{canon_act}::{m_cir.group('num').upper()}")

    m_am = _AMEND_NUM_RE.match(ref_clean)
    if m_am:
        num_str = m_am.group("ord") or m_am.group("num")
        if num_str:
            keys.add(f"amendment::{canon_act}::{int(num_str)}")

    return keys


def _build_aliases_for_payloads(
    tool_payloads: Sequence[str],
    alias_map: Mapping[str, str] | None = None,
) -> dict[str, str]:
    # Keys are already normalized, so the copy is a cheap C-level dict build; the
    # copy is then mutated with per-payload aliases without touching the cache.
    merged = _MergedAliasMap(_alias_context(alias_map).merged)
    for content in tool_payloads:
        if not content or not content.strip():
            continue
        try:
            data = json.loads(content)
        except (json.JSONDecodeError, TypeError):
            continue
        _collect_dynamic_aliases(data, merged)
    return merged


def extract_grounded_keys(
    tool_payloads: Sequence[str],
    *,
    alias_map: Mapping[str, str] | None = None,
) -> set[str]:
    """Extract canonical citation/provision/judgment keys from serialized tool outputs."""
    aliases = _build_aliases_for_payloads(tool_payloads, alias_map)
    keys: set[str] = set()
    for content in tool_payloads:
        if not content or not content.strip():
            continue
        try:
            data = json.loads(content)
        except (json.JSONDecodeError, TypeError):
            continue
        _walk_payload(data, aliases, keys)
        _index_extra_keys(data, aliases, keys)
    return keys


def _sub_scope_key(canonical_key: str, sub_ref: str | None) -> str:
    """Return a key scoped to a subsection/clause when one is named."""
    norm = _norm_sub(sub_ref)
    return f"{canonical_key}::{norm}" if norm else canonical_key


def _marker_citation_keys(text: str, aliases: Mapping[str, str]) -> set[str]:
    return {
        _sub_scope_key(p.canonical_key, p.sub_ref)
        for p in parse_citations(text, alias_map=aliases)
    }


def _marker_candidate_keys(
    act: str,
    ref: str,
    aliases: Mapping[str, str],
) -> set[str]:
    act_clean = act.strip()
    ref_clean = ref.strip()
    act_lower = act_clean.lower()

    # Judgment markers (including act="judgment", act="SC", act="DHC", etc.)
    if act_lower in {"judgment", "judgments", "case", "cases"} or (
        canonicalize_court(act_clean) is not None and act_lower not in aliases
    ):
        keys = _keys_from_citation_str(ref_clean, aliases)
        if not keys and ref_clean:
            keys.add(f"judgment::CASE_ID::{ref_clean.lower()}")
        return keys

    # Statutory / Constitutional / Regulatory markers. A named subsection is
    # part of the key so a fabricated sub-clause cannot ground the marker.
    canon_act = _resolve_act_alias(act_clean, aliases)
    keys = _marker_citation_keys(f"{canon_act} {ref_clean}", aliases)
    if keys:
        return keys

    if canon_act == "Constitution":
        art_m = _CONST_ART_RE.search(ref_clean)
        if art_m:
            return {
                _sub_scope_key(
                    f"statute::Constitution::{art_m.group(1).upper()}",
                    art_m.group(2),
                )
            }
        sched_m = _CONST_SCHED_RE.search(ref_clean)
        if sched_m:
            sched_raw = sched_m.group(1) or sched_m.group(2)
            sub_parts: list[str] = []
            if sched_m.group(3):
                sub_parts.append(f"List {sched_m.group(3).upper()}")
            if sched_m.group(4):
                sub_parts.append(f"Entry {sched_m.group(4).upper()}")
            return {
                _sub_scope_key(
                    f"statute::Constitution::SCH{_roman_or_int(sched_raw)}",
                    " ".join(sub_parts),
                )
            }
        if re.fullmatch(r"\d{1,3}[A-Za-z]?", ref_clean):
            return {f"statute::Constitution::{ref_clean.upper()}"}

    if canon_act == "CPC":
        cpc_m = _CPC_ORDER_RULE_RE.search(ref_clean)
        if cpc_m:
            return {
                _sub_scope_key(
                    f"statute::CPC::O{_roman_or_int(cpc_m.group(1))}-R{cpc_m.group(2).upper()}",
                    cpc_m.group(3),
                )
            }

    stripped = re.sub(
        r"^(?:s(?:ec(?:tion)?)?\.?\s*|art(?:icle)?\.?\s*|reg(?:ulation)?\.?\s*)",
        "",
        ref_clean,
        flags=re.IGNORECASE,
    ).strip()
    m = _SINGLE_REF_RE.fullmatch(stripped)
    if m:
        base = m.group("base").upper()
        prefix = "regulation" if canon_act in _REGULATOR_ACTS else "statute"
        return {
            _sub_scope_key(f"{prefix}::{canon_act}::{base}", m.group("sub"))
        }

    # Fallback: maybe ref itself is a full judgment citation
    return _keys_from_citation_str(ref_clean, aliases)


_REF_MARKER_PREFIX_RE = re.compile(
    r"^(?:s(?:ec(?:tion)?)?\.?\s*|art(?:icle)?\.?\s*|reg(?:ulation)?\.?\s*)",
    re.IGNORECASE,
)
_JUDGMENT_MARKER_ACTS = frozenset({"judgment", "judgments", "case", "cases"})


def _marker_payload_fully_parsed(
    act: str,
    ref: str,
    aliases: Mapping[str, str],
) -> bool:
    """True when the marker payload has no unparsed alphanumeric residue (F24).

    ``_marker_candidate_keys`` only returns keys parsed from the payload, so
    fabricated text outside the first parsed citation span
    (``[[act: IPC s.302, ref: 999]]``) never becomes a candidate and could ride
    on the grounded portion. Require every alphanumeric character of the
    payload to be either the act field or inside a parsed citation span.
    """
    act_clean = act.strip()
    ref_clean = ref.strip()
    if not ref_clean:
        return False
    # Whole-ref forms consumed by a strict anchored fallback in _extra_marker_keys.
    if _CIRCULAR_OR_NOTIF_RE.fullmatch(ref_clean) or _AMEND_NUM_RE.fullmatch(ref_clean):
        return True

    payload = f"{act_clean} {ref_clean}" if act_clean else ref_clean
    parsed = parse_citations(payload, alias_map=aliases)
    if not parsed:
        # No citation span: accept only forms where the whole ref is the key.
        if act_clean.lower() in _JUDGMENT_MARKER_ACTS or (
            canonicalize_court(act_clean) is not None and act_clean.lower() not in aliases
        ):
            return True
        stripped = _REF_MARKER_PREFIX_RE.sub("", ref_clean).strip()
        return bool(
            _SINGLE_REF_RE.fullmatch(stripped)
            or _CONST_ART_RE.fullmatch(ref_clean)
            or _CONST_SCHED_RE.fullmatch(ref_clean)
            or _CPC_ORDER_RULE_RE.fullmatch(ref_clean)
            or _CPC_PLURAL_RE.fullmatch(ref_clean)
            or _CPC_INVERTED_RE.fullmatch(ref_clean)
        )

    covered = bytearray(len(payload))
    # The act field names the provision; its own text is expected residue.
    for i in range(min(len(act_clean), len(payload))):
        covered[i] = 1
    for citation in parsed:
        if citation.span:
            start, end = citation.span
            for i in range(max(start, 0), min(end, len(payload))):
                covered[i] = 1
    return not any(ch.isalnum() and not covered[i] for i, ch in enumerate(payload))


def _repair_whitespace_around_markers(text: str) -> str:
    """Collapse marker-removal spacing debris between surviving citation markers."""
    punct_re = r"[ \t]+([.,;:!?])"
    horiz_re = r"(?<=\S)[ \t]{2,}(?=\S)"

    def _repair(gap: str) -> str:
        gap = re.sub(punct_re, r"\1", gap)
        return re.sub(horiz_re, " ", gap)

    if not CITATION_MARKER_RE.search(text):
        return _repair(text)
    parts: list[str] = []
    pos = 0
    for m in CITATION_MARKER_RE.finditer(text):
        parts.append(_repair(text[pos : m.start()]))
        parts.append(m.group(0))
        pos = m.end()
    parts.append(_repair(text[pos:]))
    return "".join(parts)


def verify_inline_markers(
    answer_text: str,
    tool_payloads: Sequence[str],
    *,
    alias_map: Mapping[str, str] | None = None,
    had_tool_calls: bool = False,
) -> str:
    """Verify ``[[act: X, ref: Y]]`` inline markers strictly against tool payloads."""
    truncated = False
    if len(answer_text) > _MAX_MARKER_ANSWER_CHARS:
        answer_text = answer_text[:_MAX_MARKER_ANSWER_CHARS]
        truncated = True

    matches = list(CITATION_MARKER_RE.finditer(answer_text))
    if not matches:
        result = answer_text
        if truncated:
            result = result.rstrip() + "\n\n> **Note:** Response truncated before citation verification."
        if had_tool_calls:
            result = result.rstrip() + (
                "\n\n> **Note:** The model's response did not include verifiable "
                "citations from the corpus. Please verify the information independently."
            )
        return result

    aliases = _build_aliases_for_payloads(tool_payloads, alias_map)
    grounded_keys = extract_grounded_keys(tool_payloads, alias_map=aliases)
    grounded_count = 0

    def _verified(match: re.Match[str], index: int) -> bool:
        # Bound the number of markers for which candidate parsing runs.
        if index >= _MAX_INLINE_MARKERS:
            return False
        act_str = match.group(1).strip()
        ref_str = match.group(2).strip()
        candidates = _marker_candidate_keys(act_str, ref_str, aliases) | _extra_marker_keys(
            act_str, ref_str, aliases
        )
        # Every parsed candidate must be grounded. Accepting a partial match
        # would let a fabricated citation ride along with a real one. The
        # payload must also be fully consumed: text outside the parsed spans
        # is unverified and would otherwise survive inside the marker (F24).
        return (
            bool(candidates)
            and candidates <= grounded_keys
            and _marker_payload_fully_parsed(act_str, ref_str, aliases)
        )

    parts: list[str] = []
    pos = 0
    for index, match in enumerate(matches):
        parts.append(answer_text[pos : match.start()])
        if _verified(match, index):
            grounded_count += 1
            parts.append(match.group(0))
        else:
            log.info(
                "ungrounded citation stripped: act=%s ref=%s",
                _log_safe(match.group(1).strip()),
                _log_safe(match.group(2).strip()),
            )
        pos = match.end()
    parts.append(answer_text[pos:])
    result = "".join(parts)
    result = _repair_whitespace_around_markers(result)

    if truncated:
        result = result.rstrip() + "\n\n> **Note:** Response truncated before citation verification."
    if grounded_count == 0 and had_tool_calls:
        result = result.rstrip() + (
            "\n\n> **Note:** The model's response did not include verifiable "
            "citations from the corpus. Please verify the information independently."
        )
    return result
