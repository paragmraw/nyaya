"""Corpus-wide automated citation graph builder, Zenodo LeCNet loader,
and resumable S3 Supreme Court PDF citation extractor.
"""

from __future__ import annotations

import csv
import json
import logging
import re
import sqlite3
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from ...citations import (
    _REGULATOR_ACTS,
    _merged_alias_map,
    _resolve_act_alias,
    _roman_or_int,
    parse_citations,
)
from ...storage.pdf_fetcher import ALLOWED_PDF_BUCKETS
from ..extract.citations import (
    _NormalizedTitleYearDict,
    extract_citation_edges,
    normalize_case_title,
)
from ..extract.pdf import MAX_PDF_BYTES, PdfExtractionError, extract_pdf_bytes, extract_pdf_file
from ..fetchers.http import SafeHttpFetcher

log = logging.getLogger("nyaya.ingest.citation_graph")

_PARA_BLOCK_RE = re.compile(r"(?m)(?=^\s*(?:\d{1,4}\.|\[\d{1,4}\])\s+)")
_PARA_NUM_RE = re.compile(r"^\s*(?:(\d{1,4})\.|\[(\d{1,4})\])\s+")
_TITLE_SUFFIX_RE = re.compile(
    r"(?:\s*\((?:retd\.?|deceased|dead|thr\.?\s*lrs\.?)\)|\s*(?:&|and)\s+(?:anr\.?|ors\.?|another|others))",
    re.IGNORECASE,
)
_YEAR_IN_TEXT_RE = re.compile(r"\b((?:19|20)\d{2})\b")

_DEFAULT_SC_BUCKET = "indian-supreme-court-judgments"
_DEFAULT_S3_REGION = "ap-south-1"

_EDGE_SRC_KEYS: tuple[str, ...] = (
    "from_id",
    "source",
    "src",
    "source_id",
    "citing_id",
    "citing_case_id",
    "citing",
    "from_node",
    "from",
    "case_id_from",
    "u",
)
_EDGE_DST_KEYS: tuple[str, ...] = (
    "to_id",
    "target",
    "dst",
    "target_id",
    "cited_id",
    "cited_case_id",
    "cited",
    "to_node",
    "to",
    "case_id_to",
    "v",
)
_NODE_ID_KEYS: tuple[str, ...] = (
    "node_id",
    "id",
    "case_id",
    "doc_id",
    "lecnet_id",
    "ik_id",
    "tid",
    "judgment_id",
)

_CITATION_EDGE_SCHEMA = pa.schema(
    [
        pa.field("from_id", pa.string()),
        pa.field("from_kind", pa.string()),
        pa.field("to_id", pa.string()),
        pa.field("to_kind", pa.string()),
        pa.field("relation", pa.string()),
        pa.field("para_ref", pa.string()),
        pa.field("quoting_excerpt", pa.string()),
        pa.field("treatment", pa.string()),
        pa.field("from_year", pa.int64()),
        pa.field("from_bench_str", pa.int64()),
        pa.field("precedent_status", pa.string()),
    ]
)

_PDFIUM_LOCK = threading.Lock()


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    s = str(val).strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        m = _YEAR_IN_TEXT_RE.search(s)
        return int(m.group(1)) if m else None


def _build_known_judgment_map(
    sc_judgments: Iterable[Mapping[str, Any]],
    hc_judgments: Iterable[Mapping[str, Any]],
    *,
    alias_map: Mapping[str, str] | None = None,
) -> dict[str, str]:
    known: dict[str, str] = {}
    for row in (*sc_judgments, *hc_judgments):
        case_id = str(row.get("case_id") or "").strip()
        if not case_id:
            continue
        candidates: list[str] = []
        for field in (
            "cnr",
            "neutral_citation",
            "air_citation",
            "scc_citation",
            "scr_citation",
            "citation",
        ):
            val = row.get(field)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
        reps = row.get("reporter_citations")
        if isinstance(reps, (list, tuple)):
            for rep in reps:
                if isinstance(rep, str) and rep.strip():
                    candidates.append(rep.strip())
        for raw in candidates:
            for parsed in parse_citations(raw, alias_map=alias_map):
                if parsed.kind in (
                    "cnr",
                    "sc_neutral",
                    "hc_neutral",
                    "air",
                    "scc",
                    "scr",
                    "other_reporter",
                ):
                    known.setdefault(parsed.canonical_key, case_id)
    return known


_CONST_SCHED_SIMPLE_RE = re.compile(
    r"(?:(\d{1,2})(?:st|nd|rd|th)?\s+Schedule|Schedule\s+(XI{1,2}|IX|X|VI{1,3}|IV|V|I{1,3}|\d{1,2}))",
    re.IGNORECASE,
)
_CPC_ORD_RULE_SIMPLE_RE = re.compile(
    r"O(?:rder)?\.?\s*([IVXL]+|\d{1,2}[A-Z]?)\s*[,.-]?\s*R(?:ule)?\.?\s*(\d{1,3}[A-Z]?)",
    re.IGNORECASE,
)
_BASE_REF_SIMPLE_RE = re.compile(r"^(\d{1,4}[A-Z]?)", re.IGNORECASE)
_CONST_AMEND_SIMPLE_RE = re.compile(r"^(\d{1,3})\s*(?:st|nd|rd|th)?\s+Amendment", re.IGNORECASE)


def _build_known_provision_map(
    provisions: Iterable[Mapping[str, Any]],
    *,
    alias_map: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Construct canonical citation keys for known provisions in O(1) per row."""
    aliases = _merged_alias_map(alias_map)
    known: dict[str, str] = {}
    for prov in provisions:
        doc_id = str(prov.get("doc_id") or "").strip()
        if not doc_id:
            continue
        act = str(
            prov.get("act_short") or prov.get("act") or prov.get("short_name") or ""
        ).strip()
        ref = str(prov.get("ref") or prov.get("ref_norm") or "").strip()
        if not act or not ref:
            continue

        canon_act = _resolve_act_alias(act, aliases)
        if canon_act == "Constitution":
            sched_m = _CONST_SCHED_SIMPLE_RE.search(ref)
            if sched_m:
                sched_raw = sched_m.group(1) or sched_m.group(2)
                known.setdefault(f"statute::Constitution::SCH{_roman_or_int(sched_raw)}", doc_id)
                continue
            amend_m = _CONST_AMEND_SIMPLE_RE.search(ref)
            if amend_m:
                known.setdefault(f"amendment::Constitution::{int(amend_m.group(1))}", doc_id)
                continue
            base_m = _BASE_REF_SIMPLE_RE.match(ref)
            base = (base_m.group(1) if base_m else ref.split("(", 1)[0]).strip().upper()
            if base:
                known.setdefault(f"statute::Constitution::{base}", doc_id)
            continue

        if canon_act == "CPC":
            cpc_m = _CPC_ORD_RULE_SIMPLE_RE.search(ref)
            if cpc_m:
                order_num = _roman_or_int(cpc_m.group(1))
                rule_num = cpc_m.group(2).upper()
                known.setdefault(f"statute::CPC::O{order_num}-R{rule_num}", doc_id)
                continue

        base_m = _BASE_REF_SIMPLE_RE.match(ref)
        base = (base_m.group(1) if base_m else ref.split("(", 1)[0]).strip().upper()
        if base:
            prefix = "regulation" if canon_act in _REGULATOR_ACTS else "statute"
            known.setdefault(f"{prefix}::{canon_act}::{base}", doc_id)
    return known


def _title_variants(raw_title: str) -> list[str]:
    base = normalize_case_title(raw_title)
    if not base:
        return []
    variants = [base]
    stripped = normalize_case_title(_TITLE_SUFFIX_RE.sub("", raw_title))
    if stripped and stripped not in variants:
        variants.append(stripped)
    if stripped.startswith("justice "):
        no_justice = stripped[len("justice ") :].strip()
        if no_justice and no_justice not in variants:
            variants.append(no_justice)
    return variants


def _build_known_title_year_map(
    sc_judgments: Iterable[Mapping[str, Any]],
    hc_judgments: Iterable[Mapping[str, Any]],
    extra_map: Mapping[tuple[str, int], str] | None = None,
) -> dict[tuple[str, int], str]:
    known = _NormalizedTitleYearDict()
    if extra_map:
        for (raw_title, raw_year), case_id in extra_map.items():
            yr = _safe_int(raw_year)
            cid = str(case_id or "").strip()
            if yr is not None and cid and raw_title:
                for variant in _title_variants(str(raw_title)):
                    known.setdefault((variant, yr), cid)
    for row in (*sc_judgments, *hc_judgments):
        case_id = str(row.get("case_id") or "").strip()
        yr = _safe_int(row.get("year") or row.get("decision_date"))
        raw_title = str(row.get("title") or "").strip()
        if not case_id or yr is None or not raw_title:
            continue
        for variant in _title_variants(raw_title):
            known.setdefault((variant, yr), case_id)
    return known


def _split_numbered_blocks(text: str, default_para_ref: str | None) -> list[tuple[str | None, str]]:
    blocks = [b.strip() for b in _PARA_BLOCK_RE.split(text) if b.strip()]
    if not blocks:
        return [(default_para_ref, text)]
    out: list[tuple[str | None, str]] = []
    for blk in blocks:
        m = _PARA_NUM_RE.match(blk)
        if m:
            num = m.group(1) or m.group(2)
            out.append((f"para {num}", blk))
        else:
            out.append((default_para_ref, blk))
    return out


def build_citation_edges_for_corpus(
    sc_judgments: Iterable[Mapping[str, Any]],
    hc_judgments: Iterable[Mapping[str, Any]],
    provisions: Iterable[Mapping[str, Any]] = (),
    alias_map: Mapping[str, str] | None = None,
    max_edges_per_doc: int = 100,
    known_title_year_map: Mapping[tuple[str, int], str] | None = None,
) -> list[dict[str, Any]]:
    """Parse judgment texts across SC + HC corpora, resolve citations to known IDs,
    deduplicate ``(from_id, to_id, relation)``, and cap edges per judgment.
    """
    if max_edges_per_doc <= 0:
        return []

    sc_list = list(sc_judgments)
    hc_list = list(hc_judgments)
    prov_list = list(provisions)

    known_judgment_map = _build_known_judgment_map(sc_list, hc_list, alias_map=alias_map)
    known_provision_map = _build_known_provision_map(prov_list, alias_map=alias_map)
    effective_title_year_map = _build_known_title_year_map(
        sc_list, hc_list, extra_map=known_title_year_map
    )

    all_edges: list[dict[str, Any]] = []
    global_seen: set[tuple[str, str, str]] = set()

    for j in (*sc_list, *hc_list):
        from_id = str(j.get("case_id") or "").strip()
        text = str(j.get("text") or "").strip()
        if not from_id or not text:
            continue

        from_year = _safe_int(j.get("year"))
        from_bench_str = _safe_int(j.get("bench_strength"))
        default_para = str(j["para_ref"]).strip() if j.get("para_ref") else None

        doc_count = 0
        for para_ref, block_text in _split_numbered_blocks(text, default_para):
            if doc_count >= max_edges_per_doc:
                break
            extracted = extract_citation_edges(
                from_id=from_id,
                from_kind="judgment",
                text=block_text,
                from_year=from_year,
                from_bench_strength=from_bench_str,
                alias_map=alias_map,
                known_judgment_map=known_judgment_map,
                known_provision_map=known_provision_map,
                known_title_year_map=effective_title_year_map,
                para_ref=para_ref,
            )
            for edge in extracted:
                key = (str(edge["from_id"]), str(edge["to_id"]), str(edge["relation"]))
                if key in global_seen:
                    continue
                global_seen.add(key)
                edge["from_year"] = from_year
                edge["from_bench_str"] = from_bench_str
                edge["precedent_status"] = "unverified_automated"
                # Provenance travels with the edge so a non-commercial source's
                # excerpt is never relabeled as commercial-safe at serve time.
                edge["source_id"] = j.get("source_id")
                edge["commercial_safe"] = bool(j.get("commercial_safe", False))
                edge["license_spdx"] = j.get("license_spdx")
                all_edges.append(edge)
                doc_count += 1
                if doc_count >= max_edges_per_doc:
                    break

    return all_edges


def _first_non_empty(row: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        if key in row and row[key] is not None:
            val = str(row[key]).strip()
            if val:
                return val
    return ""


def _raise_csv_field_limit() -> None:
    target = min(sys.maxsize, 10 * 1024 * 1024)
    while target >= 131072:
        try:
            csv.field_size_limit(target)
            return
        except OverflowError:
            target //= 2


def _read_lecnet_directory(
    staged_path: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    node_rows: list[dict[str, Any]] = []
    edge_rows: list[dict[str, Any]] = []
    _raise_csv_field_limit()

    def _classify_rows(rows: Iterable[Mapping[str, Any]]) -> None:
        for raw in rows:
            row = dict(raw)
            has_src = any(k in row for k in _EDGE_SRC_KEYS)
            has_dst = any(k in row for k in _EDGE_DST_KEYS)
            if has_src and has_dst:
                edge_rows.append(row)
            elif any(k in row for k in _NODE_ID_KEYS):
                node_rows.append(row)

    for path in sorted(staged_path.rglob("*")):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        try:
            if suffix == ".csv":
                with path.open("r", encoding="utf-8-sig", newline="") as fh:
                    _classify_rows(csv.DictReader(fh))
            elif suffix == ".json":
                payload = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(payload, list):
                    _classify_rows(x for x in payload if isinstance(x, dict))
                elif isinstance(payload, dict):
                    if isinstance(payload.get("nodes"), list):
                        node_rows.extend(dict(x) for x in payload["nodes"] if isinstance(x, dict))
                    for e_key in ("edges", "links"):
                        if isinstance(payload.get(e_key), list):
                            edge_rows.extend(dict(x) for x in payload[e_key] if isinstance(x, dict))
                    for list_key in ("records", "rows", "data", "items", "cases"):
                        if isinstance(payload.get(list_key), list):
                            _classify_rows(x for x in payload[list_key] if isinstance(x, dict))
            elif suffix == ".jsonl":
                with path.open("r", encoding="utf-8-sig") as fh:
                    for lineno, line in enumerate(fh, start=1):
                        stripped = line.strip()
                        if not stripped:
                            continue
                        try:
                            obj = json.loads(stripped)
                        except json.JSONDecodeError as exc:
                            log.warning("Skipping malformed JSONL line %s:%d: %s", path, lineno, exc)
                            continue
                        if isinstance(obj, dict):
                            _classify_rows((obj,))
            elif suffix == ".parquet":
                if path.stat().st_size <= 0:
                    log.warning("Skipping 0-byte parquet in LeCNet dir: %s", path)
                    continue
                pf = pq.ParquetFile(path)
                for batch in pf.iter_batches(batch_size=5000):
                    _classify_rows(batch.to_pylist())
        except Exception as exc:
            log.warning("Skipping corrupt/unreadable LeCNet file %s: %s", path, exc)

    return node_rows, edge_rows


def _resolve_lecnet_node_id(
    node: Mapping[str, Any],
    *,
    sc_by_id: Mapping[str, str],
    known_judgment_map: Mapping[str, str],
    known_title_year_map: Mapping[tuple[str, int], str],
) -> str | None:
    node_id = _first_non_empty(node, _NODE_ID_KEYS)
    if not node_id:
        return None

    # 1. Direct canonical case_id match
    if node_id in sc_by_id:
        return sc_by_id[node_id]
    explicit_cid = str(node.get("case_id") or "").strip()
    if explicit_cid and explicit_cid in sc_by_id:
        return sc_by_id[explicit_cid]

    # 2. Neutral / AIR / SCC / SCR / CNR citations
    cit_candidates: list[str] = []
    for field in (
        "neutral_citation",
        "insc",
        "neutral_cite",
        "air_citation",
        "air",
        "scc_citation",
        "scc",
        "scr_citation",
        "scr",
        "cnr",
        "citation",
        "citations",
    ):
        val = node.get(field)
        if isinstance(val, str) and val.strip():
            cit_candidates.append(val.strip())
        elif isinstance(val, (list, tuple)):
            cit_candidates.extend(str(x).strip() for x in val if str(x).strip())
    reps = node.get("reporter_citations")
    if isinstance(reps, (list, tuple)):
        cit_candidates.extend(str(x).strip() for x in reps if str(x).strip())

    for raw in cit_candidates:
        for parsed in parse_citations(raw):
            if parsed.canonical_key in known_judgment_map:
                return known_judgment_map[parsed.canonical_key]

    # 3. Normalized title + year
    raw_title = _first_non_empty(node, ("title", "case_name", "name", "case_title"))
    yr = _safe_int(node.get("year") or node.get("decision_year") or node.get("decision_date") or node.get("date"))
    if raw_title and yr is not None:
        for variant in _title_variants(raw_title):
            matched = known_title_year_map.get((variant, yr))
            if matched:
                return matched

    return node_id if node_id.startswith("lecnet:") else f"lecnet:{node_id}"


def load_lecnet_edges(
    staged_dir: Path | str,
    sc_judgments: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Load Zenodo LeCNet CSV/JSON/Parquet edges & node metadata, mapping nodes to canonical SC ``case_id``s."""
    staged_path = Path(staged_dir)
    if not staged_path.is_dir():
        return []

    sc_list = list(sc_judgments)
    sc_by_id: dict[str, str] = {}
    sc_meta_by_id: dict[str, Mapping[str, Any]] = {}
    for row in sc_list:
        cid = str(row.get("case_id") or "").strip()
        if cid:
            sc_by_id[cid] = cid
            sc_meta_by_id[cid] = row

    known_judgment_map = _build_known_judgment_map(sc_list, ())
    known_title_year_map = _build_known_title_year_map(sc_list, ())

    node_rows, edge_rows = _read_lecnet_directory(staged_path)

    node_to_canonical: dict[str, str] = {}
    node_meta_by_id: dict[str, Mapping[str, Any]] = {}
    for nrow in node_rows:
        raw_nid = _first_non_empty(nrow, _NODE_ID_KEYS)
        if not raw_nid:
            continue
        node_meta_by_id[raw_nid] = nrow
        resolved = _resolve_lecnet_node_id(
            nrow,
            sc_by_id=sc_by_id,
            known_judgment_map=known_judgment_map,
            known_title_year_map=known_title_year_map,
        )
        if resolved:
            node_to_canonical[raw_nid] = resolved

    def _resolve_endpoint(raw_id: str) -> str:
        if raw_id in node_to_canonical:
            return node_to_canonical[raw_id]
        if raw_id in sc_by_id:
            return sc_by_id[raw_id]
        for parsed in parse_citations(raw_id):
            if parsed.canonical_key in known_judgment_map:
                return known_judgment_map[parsed.canonical_key]
        return raw_id if raw_id.startswith("lecnet:") else f"lecnet:{raw_id}"

    edges: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for erow in edge_rows:
        raw_src = _first_non_empty(erow, _EDGE_SRC_KEYS)
        raw_dst = _first_non_empty(erow, _EDGE_DST_KEYS)
        if not raw_src or not raw_dst:
            continue

        from_id = _resolve_endpoint(raw_src)
        to_id = _resolve_endpoint(raw_dst)
        if not from_id or not to_id or from_id == to_id:
            continue

        pair = (from_id, to_id)
        if pair in seen:
            continue
        seen.add(pair)

        sc_meta = sc_meta_by_id.get(from_id) or {}
        node_meta = node_meta_by_id.get(raw_src) or {}
        from_year = _safe_int(
            erow.get("from_year")
            or sc_meta.get("year")
            or node_meta.get("year")
            or node_meta.get("decision_year")
        )
        from_bench_str = _safe_int(
            erow.get("from_bench_str")
            or sc_meta.get("bench_strength")
            or node_meta.get("bench_strength")
        )

        edges.append(
            {
                "from_id": from_id,
                "from_kind": "judgment",
                "to_id": to_id,
                "to_kind": "judgment",
                "relation": "cites",
                "para_ref": str(erow["para_ref"]).strip() if erow.get("para_ref") else None,
                "quoting_excerpt": (
                    str(erow["quoting_excerpt"]).strip()
                    if erow.get("quoting_excerpt")
                    else (str(erow["excerpt"]).strip() if erow.get("excerpt") else None)
                ),
                "treatment": "referred",
                "from_year": from_year,
                "from_bench_str": from_bench_str,
                "precedent_status": "unverified_automated",
            }
        )

    return edges


def _write_edges_parquet(edges: list[dict[str, Any]], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.tmp")
    batch_size = 10_000
    try:
        with pq.ParquetWriter(tmp_path, _CITATION_EDGE_SCHEMA, compression="zstd") as writer:
            if not edges:
                writer.write_table(pa.Table.from_pylist([], schema=_CITATION_EDGE_SCHEMA))
            else:
                for start in range(0, len(edges), batch_size):
                    chunk = [
                        {
                            "from_id": str(e["from_id"]),
                            "from_kind": str(e["from_kind"]),
                            "to_id": str(e["to_id"]),
                            "to_kind": str(e["to_kind"]),
                            "relation": str(e["relation"]),
                            "para_ref": str(e["para_ref"]) if e.get("para_ref") is not None else None,
                            "quoting_excerpt": (
                                str(e["quoting_excerpt"]) if e.get("quoting_excerpt") is not None else None
                            ),
                            "treatment": str(e.get("treatment") or "referred"),
                            "from_year": _safe_int(e.get("from_year")),
                            "from_bench_str": _safe_int(e.get("from_bench_str")),
                            "precedent_status": str(e.get("precedent_status") or "unverified_automated"),
                        }
                        for e in edges[start : start + batch_size]
                    ]
                    writer.write_table(pa.Table.from_pylist(chunk, schema=_CITATION_EDGE_SCHEMA))
        tmp_path.replace(out_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _synthetic_fixture_text(
    idx: int,
    sc_rows: Sequence[Mapping[str, Any]],
    provisions: Sequence[Mapping[str, Any]],
) -> str:
    parts: list[str] = ["1. "]
    if len(sc_rows) > 1:
        target = sc_rows[(idx + 1) % len(sc_rows)]
        cit = (
            target.get("neutral_citation")
            or target.get("air_citation")
            or target.get("scc_citation")
            or target.get("scr_citation")
        )
        if cit:
            parts.append(f"Relied upon {cit}")
        elif target.get("title") and target.get("year"):
            parts.append(f"Relied upon {target['title']} ({target['year']})")
    if provisions:
        prov = provisions[0]
        act = str(prov.get("act_short") or "").strip()
        ref = str(prov.get("ref") or "").strip()
        if act.lower() == "constitution":
            parts.append(f"and Article {ref} of the Constitution.")
        elif act and ref:
            parts.append(f"and {act} s. {ref}.")
    return " ".join(parts)


def _load_sqlite_corpus_inputs(
    sqlite_path: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    con = sqlite3.connect(sqlite_path)
    con.row_factory = sqlite3.Row
    try:
        all_judgments = [
            dict(r)
            for r in con.execute(
                "SELECT case_id, tier, cnr, neutral_citation, air_citation, scc_citation, "
                "scr_citation, title, year, bench_strength, pdf_s3_bucket, pdf_s3_key, "
                "source_url, cited_by_count FROM judgments_meta"
            ).fetchall()
        ]
        provisions: list[dict[str, Any]] = []
        tbl_exists = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='provisions'"
        ).fetchone()
        if tbl_exists:
            provisions = [
                dict(r)
                for r in con.execute(
                    "SELECT doc_id, act_short, ref, ref_norm FROM provisions"
                ).fetchall()
            ]

        alias_map: dict[str, str] = {}
        alias_exists = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='act_aliases'"
        ).fetchone()
        if alias_exists:
            rows = con.execute(
                "SELECT aa.alias_lower, a.short_name "
                "FROM act_aliases aa JOIN acts a ON aa.act_id = a.act_id"
            ).fetchall()
            alias_map = {str(r["alias_lower"]): str(r["short_name"]) for r in rows}

        return all_judgments, provisions, alias_map
    finally:
        con.close()


_VALID_KINDS = frozenset({"provision", "judgment"})
_VALID_RELATIONS = frozenset({"cites", "interprets", "references", "invalidates", "distinguishes", "follows", "overrules"})
_VALID_TREATMENTS = frozenset({"referred", "relied_on", "distinguished", "overruled"})


def _merge_edges_into_sqlite(
    sqlite_path: Path,
    edges: list[dict[str, Any]],
) -> tuple[int, int]:
    con = sqlite3.connect(sqlite_path)
    try:
        cols = {row[1] for row in con.execute("PRAGMA table_info(citation_edges)").fetchall()}
        has_treatment = "treatment" in cols
        before_cnt = int(con.execute("SELECT count(*) FROM citation_edges").fetchone()[0])

        valid_edges = [
            e
            for e in edges
            if str(e.get("from_id") or "").strip()
            and str(e.get("to_id") or "").strip()
            and str(e.get("from_id")).strip() != str(e.get("to_id")).strip()
            and str(e.get("from_kind") or "") in _VALID_KINDS
            and str(e.get("to_kind") or "") in _VALID_KINDS
            and str(e.get("relation") or "") in _VALID_RELATIONS
        ]

        batch_size = 5000
        has_edge_provenance = {"commercial_safe", "source_id", "license_spdx"} <= cols
        insert_cols = [
            "from_id",
            "from_kind",
            "to_id",
            "to_kind",
            "relation",
            "para_ref",
            "quoting_excerpt",
        ]
        if has_treatment:
            insert_cols.append("treatment")
        insert_cols.extend(["from_year", "from_bench_str", "precedent_status"])
        if has_edge_provenance:
            insert_cols.extend(["commercial_safe", "source_id", "license_spdx"])
        sql = (
            f"INSERT OR IGNORE INTO citation_edges ({', '.join(insert_cols)}) "
            f"VALUES ({','.join('?' for _ in insert_cols)})"
        )

        def _edge_values(e: dict[str, Any]) -> tuple[Any, ...]:
            values: list[Any] = [
                str(e["from_id"]).strip(),
                str(e["from_kind"]),
                str(e["to_id"]).strip(),
                str(e["to_kind"]),
                str(e["relation"]),
                e.get("para_ref"),
                e.get("quoting_excerpt"),
            ]
            if has_treatment:
                values.append(
                    str(e.get("treatment"))
                    if str(e.get("treatment") or "") in _VALID_TREATMENTS
                    else "referred"
                )
            values.extend(
                [
                    _safe_int(e.get("from_year")),
                    _safe_int(e.get("from_bench_str")),
                    str(e.get("precedent_status") or "unverified_automated"),
                ]
            )
            if has_edge_provenance:
                values.extend(
                    [
                        1 if e.get("commercial_safe", True) else 0,
                        e.get("source_id"),
                        e.get("license_spdx"),
                    ]
                )
            return tuple(values)

        for i in range(0, len(valid_edges), batch_size):
            con.executemany(
                sql,
                [_edge_values(e) for e in valid_edges[i : i + batch_size]],
            )

        after_cnt = int(con.execute("SELECT count(*) FROM citation_edges").fetchone()[0])
        inserted_edges = after_cnt - before_cnt

        cur = con.execute(
            """
            UPDATE judgments_meta
            SET cited_by_count = MAX(cited_by_count, c.cnt)
            FROM (
                SELECT to_id, count(*) AS cnt
                FROM citation_edges
                WHERE to_kind = 'judgment' AND from_kind = 'judgment'
                GROUP BY to_id
            ) AS c
            WHERE judgments_meta.case_id = c.to_id
              AND judgments_meta.cited_by_count < c.cnt
            """
        )
        updated_cited_by = max(0, int(cur.rowcount))

        con.commit()
        return inserted_edges, updated_cited_by
    finally:
        con.close()


def extract_sc_s3_pdf_citations(
    sqlite_path: Path | str,
    work_dir: Path | str,
    *,
    max_workers: int = 8,
    limit: int | None = None,
    checkpoint_every: int = 200,
    max_edges_per_doc: int = 100,
    pdf_loader: Callable[[str], bytes] | None = None,
    fixture: bool = False,
) -> dict[str, int]:
    """Stream SC PDFs from S3 to temp files, extract citation edges with bounded futures,
    dead-letter failed IDs, persist ``work_dir/citations/extracted_edges.parquet``,
    and merge into ``sqlite_path``.
    """
    db_path = Path(sqlite_path)
    citations_dir = Path(work_dir) / "citations"
    citations_dir.mkdir(parents=True, exist_ok=True)
    processed_path = citations_dir / "processed_ids.txt"
    failed_path = citations_dir / "failed_ids.txt"
    jsonl_path = citations_dir / "extracted_edges.jsonl"
    parquet_path = citations_dir / "extracted_edges.parquet"

    all_judgments, provisions, alias_map = _load_sqlite_corpus_inputs(db_path)
    sc_rows = [j for j in all_judgments if j.get("tier") == "sc"]
    hc_rows = [j for j in all_judgments if j.get("tier") != "sc"]

    known_judgment_map = _build_known_judgment_map(sc_rows, hc_rows, alias_map=alias_map)
    known_provision_map = _build_known_provision_map(provisions, alias_map=alias_map)
    known_title_year_map = _build_known_title_year_map(sc_rows, hc_rows)

    processed_ids: set[str] = set()
    if processed_path.is_file():
        processed_ids = {
            line.strip()
            for line in processed_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
    failed_ids: set[str] = set()
    if failed_path.is_file():
        failed_ids = {
            line.strip()
            for line in failed_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        }

    done_or_dead = processed_ids | failed_ids
    pending_with_idx: list[tuple[int, dict[str, Any]]] = [
        (idx, row)
        for idx, row in enumerate(sc_rows)
        if str(row.get("case_id") or "").strip() not in done_or_dead
    ]
    skipped_checkpoint = len(sc_rows) - len(pending_with_idx)
    if limit is not None:
        pending_with_idx = pending_with_idx[: max(0, int(limit))]

    buckets = {
        str(r.get("pdf_s3_bucket") or _DEFAULT_SC_BUCKET).strip()
        for _, r in pending_with_idx
        if str(r.get("pdf_s3_bucket") or _DEFAULT_SC_BUCKET).strip() in ALLOWED_PDF_BUCKETS
    }
    allowed_domains = [f"{b}.s3.{_DEFAULT_S3_REGION}.amazonaws.com" for b in sorted(buckets)] or [
        f"{_DEFAULT_SC_BUCKET}.s3.{_DEFAULT_S3_REGION}.amazonaws.com"
    ]
    http_fetcher = (
        None
        if (pdf_loader is not None or fixture)
        else SafeHttpFetcher(allowed_domains=allowed_domains, max_bytes=MAX_PDF_BYTES)
    )

    def _process_one(idx: int, row: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        case_id = str(row["case_id"]).strip()
        s3_key = str(row.get("pdf_s3_key") or "").strip().lstrip("/")
        bucket = str(row.get("pdf_s3_bucket") or _DEFAULT_SC_BUCKET).strip()
        if bucket not in ALLOWED_PDF_BUCKETS:
            raise ValueError(f"Disallowed pdf_s3_bucket {bucket!r} for {case_id}")

        if pdf_loader is not None:
            effective_key = s3_key or (f"fixture/{case_id}.pdf" if fixture else "")
            if not effective_key:
                raise ValueError(f"Missing pdf_s3_key for {case_id}")
            url = f"https://{bucket}.s3.{_DEFAULT_S3_REGION}.amazonaws.com/{effective_key}"
            pdf_bytes = pdf_loader(url)
            with _PDFIUM_LOCK:
                full_text = extract_pdf_bytes(pdf_bytes).full_text
        elif fixture:
            full_text = _synthetic_fixture_text(idx, sc_rows, provisions)
        else:
            if not s3_key:
                raise ValueError(f"Missing pdf_s3_key for {case_id}")
            assert http_fetcher is not None
            url = f"https://{bucket}.s3.{_DEFAULT_S3_REGION}.amazonaws.com/{s3_key}"
            with tempfile.TemporaryDirectory(
                prefix="nyaya-cg-pdf-", dir=str(citations_dir)
            ) as tmp_dir:
                tmp_pdf = Path(tmp_dir) / "doc.pdf"
                http_fetcher.download_to_file(url, tmp_pdf, max_bytes=MAX_PDF_BYTES)
                with _PDFIUM_LOCK:
                    full_text = extract_pdf_file(tmp_pdf).full_text

        from_year = _safe_int(row.get("year"))
        from_bench_str = _safe_int(row.get("bench_strength"))
        doc_edges: list[dict[str, Any]] = []
        doc_seen: set[tuple[str, str, str]] = set()
        cap = max(0, int(max_edges_per_doc))
        if cap == 0:
            return case_id, doc_edges
        for para_ref, block_text in _split_numbered_blocks(full_text, None):
            if len(doc_edges) >= cap:
                break
            extracted = extract_citation_edges(
                from_id=case_id,
                from_kind="judgment",
                text=block_text,
                from_year=from_year,
                from_bench_strength=from_bench_str,
                alias_map=alias_map,
                known_judgment_map=known_judgment_map,
                known_provision_map=known_provision_map,
                known_title_year_map=known_title_year_map,
                para_ref=para_ref,
            )
            for edge in extracted:
                ekey = (str(edge["from_id"]), str(edge["to_id"]), str(edge["relation"]))
                if ekey not in doc_seen:
                    doc_seen.add(ekey)
                    edge["source_id"] = row.get("source_id")
                    edge["commercial_safe"] = bool(row.get("commercial_safe", True))
                    edge["license_spdx"] = row.get("license_spdx")
                    doc_edges.append(edge)
                    if len(doc_edges) >= cap:
                        break
        return case_id, doc_edges

    flush_every = max(1, int(checkpoint_every))
    pending_ids: list[str] = []
    pending_failed_ids: list[str] = []
    pending_edges: list[dict[str, Any]] = []
    processed_count = 0
    failed_count = 0

    def _flush_checkpoint() -> None:
        if not pending_ids and not pending_failed_ids and not pending_edges:
            return
        if pending_edges:
            with jsonl_path.open("a", encoding="utf-8") as jfh:
                for edge in pending_edges:
                    jfh.write(json.dumps(edge, ensure_ascii=False) + "\n")
                jfh.flush()
            pending_edges.clear()
        if pending_ids:
            with processed_path.open("a", encoding="utf-8") as pfh:
                for cid in pending_ids:
                    pfh.write(cid + "\n")
                pfh.flush()
            pending_ids.clear()
        if pending_failed_ids:
            with failed_path.open("a", encoding="utf-8") as ffh:
                for cid in pending_failed_ids:
                    ffh.write(cid + "\n")
                ffh.flush()
            pending_failed_ids.clear()

    try:
        if pending_with_idx:
            workers = max(1, int(max_workers))
            max_in_flight = max(1, workers * 2)
            task_iter = iter(pending_with_idx)
            in_flight: dict[Future[tuple[str, list[dict[str, Any]]]], str] = {}

            with ThreadPoolExecutor(max_workers=workers) as pool:
                for _ in range(max_in_flight):
                    item = next(task_iter, None)
                    if item is None:
                        break
                    idx, row = item
                    fut = pool.submit(_process_one, idx, row)
                    in_flight[fut] = str(row["case_id"]).strip()

                while in_flight:
                    done, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                    for fut in done:
                        cid = in_flight.pop(fut)
                        try:
                            done_id, doc_edges = fut.result()
                        except (PdfExtractionError, Exception) as exc:
                            failed_count += 1
                            pending_failed_ids.append(cid)
                            log.warning("Failed SC PDF citation extraction for %s: %s", cid, exc)
                        else:
                            processed_count += 1
                            pending_ids.append(done_id)
                            pending_edges.extend(doc_edges)

                        if len(pending_ids) + len(pending_failed_ids) >= flush_every:
                            _flush_checkpoint()

                        nxt = next(task_iter, None)
                        if nxt is not None:
                            n_idx, n_row = nxt
                            n_fut = pool.submit(_process_one, n_idx, n_row)
                            in_flight[n_fut] = str(n_row["case_id"]).strip()
            _flush_checkpoint()
    finally:
        if http_fetcher is not None and hasattr(http_fetcher, "close"):
            http_fetcher.close()

    # Deduplicate all accumulated edges from JSONL (tolerating malformed trailing line)
    deduped_edges: list[dict[str, Any]] = []
    global_seen: set[tuple[str, str, str]] = set()
    if jsonl_path.is_file():
        valid_lines: list[str] = []
        had_malformed_tail = False
        raw_lines = jsonl_path.read_text(encoding="utf-8").splitlines()
        for idx_line, line in enumerate(raw_lines):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                edge = json.loads(stripped)
            except json.JSONDecodeError as exc:
                log.warning(
                    "Ignoring malformed JSONL line %s:%d during citation resume: %s",
                    jsonl_path,
                    idx_line + 1,
                    exc,
                )
                if idx_line == len(raw_lines) - 1:
                    had_malformed_tail = True
                continue
            if not isinstance(edge, dict):
                continue
            valid_lines.append(stripped)
            from_id = str(edge.get("from_id") or "").strip()
            to_id = str(edge.get("to_id") or "").strip()
            relation = str(edge.get("relation") or "").strip()
            if not from_id or not to_id or from_id == to_id or not relation:
                continue
            ekey = (from_id, to_id, relation)
            if ekey in global_seen:
                continue
            global_seen.add(ekey)
            deduped_edges.append(edge)
        if had_malformed_tail:
            tmp_j = jsonl_path.with_suffix(".jsonl.tmp")
            tmp_j.write_text(
                ("\n".join(valid_lines) + "\n") if valid_lines else "",
                encoding="utf-8",
            )
            tmp_j.replace(jsonl_path)

    _write_edges_parquet(deduped_edges, parquet_path)
    inserted_edges, updated_cited_by = _merge_edges_into_sqlite(db_path, deduped_edges)

    return {
        "total_sc_judgments": len(sc_rows),
        "processed": processed_count,
        "skipped_checkpoint": skipped_checkpoint,
        "failed": failed_count,
        "extracted_edges": len(deduped_edges),
        "inserted_edges": inserted_edges,
        "updated_cited_by": updated_cited_by,
    }
