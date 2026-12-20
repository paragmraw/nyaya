#!/usr/bin/env python3
"""Fetch live corpus counts from /api/corpus-status and verify doc badges/prose.

Zero-dependency stdlib script for inspecting live counts served by the Nyaya
API and detecting drift in README.md and mcp/README.md.

Usage:
    python mcp/scripts/sync_live_counts.py
    python mcp/scripts/sync_live_counts.py --check
    python mcp/scripts/sync_live_counts.py --check --verify-badges
    python mcp/scripts/sync_live_counts.py --url https://nyaya.parag.tech/api/corpus-status
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_URL = "https://nyaya.parag.tech/api/corpus-status"
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DOCS = (
    REPO_ROOT / "README.md",
    REPO_ROOT / "mcp" / "README.md",
)
PROSE_ONLY_DOCS = (
    REPO_ROOT / "TRUSTED_SOURCES.md",
)

# (label, JSONPath query, hex color without '#')
EXPECTED_BADGES: tuple[tuple[str, str, str], ...] = (
    ("SC Judgments", "$.counts.sc_judgments", "1f6feb"),
    ("HC Judgments", "$.counts.hc_judgments", "0969da"),
    ("Tribunal Orders", "$.counts.tribunal_orders", "8250df"),
    ("District Courts (NC)", "$.counts.district_court_records", "d97706"),
    ("Provisions", "$.counts.provisions", "059669"),
    ("Central Acts", "$.counts.central_acts", "0d9488"),
    ("Regulators", "$.counts.regulators", "2563eb"),
    ("Citation Edges", "$.counts.citation_edges", "4f46e5"),
    ("Corpus As Of", "$.as_of", "475569"),
)

# Live count keys that must appear formatted with thousands separators in both READMEs.
REQUIRED_DOC_COUNT_KEYS: tuple[str, ...] = (
    "sc_judgments",
    "hc_judgments",
    "tribunal_orders",
    "district_court_records",
    "provisions",
    "articles",
    "central_acts",
    "state_acts",
    "regulators",
    "citation_edges",
    "cad_debates",
    "cause_lists",
    "populated_tribunals",
    "tribunals",
    "amendments",
    "judicial_invalidations",
)

# Previously hardcoded snapshot values flagged only if live values differ.
KNOWN_STALE_SNAPSHOTS: dict[str, str] = {
    "48,131": "sc_judgments",
    "38,292": "sc_judgments",
    "20,853,976": "hc_judgments",
    "41,190": "provisions",
    "1,569": "central_acts",
    "20.85M": "hc_judgments",
    "20.7M": "hc_judgments",
    "102.66M": "parquet_total",
    "102,663,418": "parquet_total",
    "22,279": "acts_total",
    "45 Benches": "hc_benches",
}

BADGE_ERROR_TOKENS = (
    "invalid",
    "error",
    "not found",
    "resource not found",
    "timeout",
    "inaccessible",
)


def build_badge_url(api_url: str, label: str, query: str, color: str) -> str:
    """Return a URL-encoded shields.io dynamic JSON badge URL."""
    params = urllib.parse.urlencode(
        {
            "url": api_url,
            "query": query,
            "label": label,
            "color": color,
        }
    )
    return f"https://img.shields.io/badge/dynamic/json?{params}"


def fetch_corpus_status(api_url: str, timeout: float = 20.0) -> dict[str, Any]:
    """Fetch and parse JSON from the live /api/corpus-status endpoint."""
    req = urllib.request.Request(
        api_url,
        headers={"User-Agent": "nyaya-sync-live-counts/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("counts"), dict):
        raise ValueError(f"Unexpected payload structure from {api_url}")
    return data


def format_int(value: int) -> str:
    return f"{value:,}"


def print_status_summary(data: dict[str, Any], api_url: str) -> None:
    """Print live metadata, counts, and derived totals."""
    counts: dict[str, Any] = data["counts"]
    print(f"Source:          {api_url}")
    print(f"service_version: {data.get('service_version')}")
    print(f"as_of:           {data.get('as_of')}")
    print(f"retrieval_mode:  {data.get('retrieval_mode')}")
    print("\nCounts:")
    for key, val in counts.items():
        display = format_int(val) if isinstance(val, int) else str(val)
        print(f"  {key:28s} {display}")

    acts_total = sum(
        int(counts.get(k, 0)) for k in ("central_acts", "state_acts", "regulators")
    )
    parquet_total = sum(
        int(counts.get(k, 0))
        for k in (
            "sc_judgments",
            "hc_judgments",
            "tribunal_orders",
            "district_court_records",
            "regulators",
        )
    )
    print("\nDerived totals:")
    print(f"  {'acts_3cat_sum':28s} {format_int(acts_total)}")
    print(f"  {'parquet_row_sum':28s} {format_int(parquet_total)}")


def _contains_token(text: str, token: str) -> bool:
    """Match an exact numeric or formatted count token without substring false hits."""
    pattern = re.escape(token)
    if token[0].isdigit():
        pattern = r"(?<!\d)" + pattern
    if token[-1].isdigit():
        pattern = pattern + r"(?!\d)"
    return re.search(pattern, text) is not None


def check_docs(
    data: dict[str, Any],
    api_url: str,
    doc_paths: list[Path],
) -> list[str]:
    """Return human-readable drift issues found across target markdown files."""
    counts: dict[str, Any] = data["counts"]
    parquet_total = sum(
        int(counts.get(k, 0))
        for k in (
            "sc_judgments",
            "hc_judgments",
            "tribunal_orders",
            "district_court_records",
            "regulators",
        )
    )
    acts_total = sum(
        int(counts.get(k, 0)) for k in ("central_acts", "state_acts", "regulators")
    )
    live_lookup: dict[str, str] = {
        k: format_int(v) for k, v in counts.items() if isinstance(v, int)
    }
    live_lookup["parquet_total"] = format_int(parquet_total)
    live_lookup["acts_total"] = format_int(acts_total)

    issues: list[str] = []
    expected_badges = [
        (label, build_badge_url(api_url, label, query, color))
        for label, query, color in EXPECTED_BADGES
    ]

    for doc_path in doc_paths:
        rel = _display_path(doc_path)
        if not doc_path.exists():
            issues.append(f"{rel}: file not found")
            continue
        text = doc_path.read_text(encoding="utf-8")

        for label, url in expected_badges:
            if url not in text:
                issues.append(f"{rel}: missing expected shields.io badge for '{label}'")

        for key in REQUIRED_DOC_COUNT_KEYS:
            value = counts.get(key)
            if not isinstance(value, int):
                issues.append(f"{rel}: live API missing integer count '{key}'")
                continue
            token = format_int(value)
            if not _contains_token(text, token):
                issues.append(f"{rel}: missing live count {key}={token}")

        for stale_token, key in KNOWN_STALE_SNAPSHOTS.items():
            live_token = live_lookup.get(key, "")
            if stale_token == live_token:
                continue
            if _contains_token(text, stale_token):
                issues.append(
                    f"{rel}: found stale value '{stale_token}' "
                    f"(live {key}={live_token})"
                )

    for doc_path in PROSE_ONLY_DOCS:
        if not doc_path.exists():
            continue
        rel = _display_path(doc_path)
        text = doc_path.read_text(encoding="utf-8")
        for stale_token, key in KNOWN_STALE_SNAPSHOTS.items():
            live_token = live_lookup.get(key, "")
            if stale_token == live_token:
                continue
            if _contains_token(text, stale_token):
                issues.append(
                    f"{rel}: found stale value '{stale_token}' "
                    f"(live {key}={live_token})"
                )

    return issues


def verify_badges_http(api_url: str, timeout: float = 25.0) -> list[str]:
    """Fetch every expected shields.io badge URL and validate SVG response."""
    issues: list[str] = []
    print("\nBadge HTTP checks:")
    for label, query, color in EXPECTED_BADGES:
        url = build_badge_url(api_url, label, query, color)
        req = urllib.request.Request(
            url, headers={"User-Agent": "nyaya-sync-live-counts/1.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = resp.status
                ctype = resp.headers.get("Content-Type", "")
                body = resp.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError) as exc:
            msg = f"badge '{label}': request failed ({exc})"
            print(f"  FAIL  {label}: {exc}")
            issues.append(msg)
            continue

        texts = list(
            dict.fromkeys(
                t.strip() for t in re.findall(r"<text[^>]*>(.*?)</text>", body) if t.strip()
            )
        )
        value_text = " | ".join(texts)
        lowered = value_text.lower()
        bad_token = next((tok for tok in BADGE_ERROR_TOKENS if tok in lowered), None)

        if status != 200 or "svg" not in ctype.lower() or bad_token or len(texts) < 2:
            print(f"  FAIL  {label}: HTTP {status} {ctype} [{value_text}]")
            issues.append(
                f"badge '{label}': invalid response HTTP {status} {ctype} [{value_text}]"
            )
        else:
            print(f"  OK    {label}: HTTP {status} [{value_text}]")
    return issues


def _display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch live Nyaya corpus counts and check README badge/prose drift."
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_URL,
        help=f"Corpus status endpoint URL (default: {DEFAULT_URL})",
    )
    parser.add_argument(
        "--docs",
        nargs="+",
        type=Path,
        default=list(DEFAULT_DOCS),
        help="Markdown files to check (default: README.md mcp/README.md)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero if badges or live counts in target docs drift.",
    )
    parser.add_argument(
        "--verify-badges",
        action="store_true",
        help="Fetch every shields.io badge URL and assert HTTP 200 valid SVG output.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="HTTP timeout in seconds (default: 20.0)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        data = fetch_corpus_status(args.url, timeout=args.timeout)
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: failed to fetch {args.url}: {exc}", file=sys.stderr)
        return 2

    print_status_summary(data, args.url)

    issues: list[str] = []
    if args.check:
        doc_issues = check_docs(data, args.url, args.docs)
        issues.extend(doc_issues)
        print("\nDoc drift check:")
        if doc_issues:
            for issue in doc_issues:
                print(f"  DRIFT {issue}")
        else:
            checked = ", ".join(_display_path(p) for p in args.docs)
            print(f"  OK    No drift detected in {checked}")

    if args.verify_badges:
        issues.extend(verify_badges_http(args.url, timeout=max(args.timeout, 25.0)))

    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
