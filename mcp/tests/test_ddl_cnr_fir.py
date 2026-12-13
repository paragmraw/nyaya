"""TDD tests for Task 1.2:
- 16-char CNR parser + ecourts deep-link (`parse_cnr`)
- Court-linked FIR extraction (`extract_fir_references`)
- `_build_docket` enrichment (`ecourts_url`, `fir_references`)
- 36-State/UT CCTNS FIR portal directory YAML + 9th MCP resource `nyaya://directories/fir-portals`
- `ResearchPacksFetcher` DDL Dropbox / `therajasekhar/india-public-courts` / DAKSH CSV sync
- Zero-OOM DuckDB streaming compactor `compact_ddl_streaming` + `build_compacted_parquets(ddl_staged_dir=..., hc_staged_dir=...)`
- `DuckDBStore` district_court `state=*/year=*.parquet` search, aggregate, court/state filters, and `union_by_name=true`
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import date as Date
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml
from fastmcp import FastMCP
from pydantic import Field

from nyaya import resources as resources_pkg
from nyaya import storage
from nyaya.citations import extract_fir_references, parse_cnr
from nyaya.exceptions import CommercialLicenseBlocked
from nyaya.ingest.builders.parquet_compact import (
    build_compacted_parquets,
    compact_ddl_streaming,
)
from nyaya.ingest.fetchers.http import SafeHttpFetcher, SecurityError
from nyaya.ingest.fetchers.research_packs import (
    DDL_BANNED_DEMOGRAPHIC_COLUMNS,
    ResearchPacksFetcher,
)
from nyaya.ingest.gate import check_licensing_and_provenance
from nyaya.models import CaseDocket, JudgmentMeta, SourceProvenance
from nyaya.storage.duckdb_store import DuckDBStore
from nyaya.storage.manifest import load_manifest, verify_partition_sha256
from nyaya.tools.get_judgment import _build_docket
from tests.test_tools_contract import _build_rich_memory_backend


def _sample_prov(commercial_safe: bool = True) -> SourceProvenance:
    return SourceProvenance(
        source_id="dattam-hc",
        source_name="Dattam HC",
        source_url="https://example.invalid/hc",
        license_spdx="CC-BY-4.0" if commercial_safe else "CC-BY-NC-SA-4.0",
        commercial_safe=commercial_safe,
        terms_status="cleared" if commercial_safe else "non_commercial_only",
        as_of=Date(2026, 11, 28),
    )


# ---------------------------------------------------------------------------
# 1. CNR Parser + eCourts Deep-Link
# ---------------------------------------------------------------------------


def test_parse_cnr_valid_and_invalid() -> None:
    parsed = parse_cnr("  mhau020000012015 ")
    assert parsed is not None
    assert parsed["cnr"] == "MHAU020000012015"
    assert parsed["state_code"] == "MH"
    assert parsed["district_code"] == "AU"
    assert parsed["court_complex"] == "02"
    assert parsed["serial"] == "000001"
    assert parsed["year"] == 2015
    assert (
        parsed["ecourts_url"]
        == "https://services.ecourts.gov.in/ecourtindia_v6/?p=casestatus/index&cnr_number=MHAU020000012015"
    )

    alnum_dist = parse_cnr("DL01010012342024")
    assert alnum_dist is not None
    assert alnum_dist["state_code"] == "DL"
    assert alnum_dist["district_code"] == "01"
    assert alnum_dist["court_complex"] == "01"
    assert alnum_dist["serial"] == "001234"
    assert alnum_dist["year"] == 2024

    assert parse_cnr(None) is None
    assert parse_cnr("") is None
    assert parse_cnr("SHORT123") is None
    assert parse_cnr("12AU020000012015") is None
    assert parse_cnr("MHAU02000001201X") is None


# ---------------------------------------------------------------------------
# 2. Court-Linked FIR Extraction
# ---------------------------------------------------------------------------


def test_extract_fir_references_formats_and_deduplication() -> None:
    assert extract_fir_references(None) == []
    assert extract_fir_references("   ") == []
    assert extract_fir_references("No criminal case number is mentioned here.") == []

    order_text = (
        "1. This petition under Section 482 CrPC seeks quashing of FIR No. 142/2023 "
        "registered at P.S. Connaught Place under Sections 420/406 IPC.\n"
        "2. Reference is also made to Crime No. 55 of 2022 of Police Station Indiranagar, "
        "Bengaluru and F.I.R. No. 89/2021, Hauz Khas Police Station.\n"
        "3. Upon perusal of the aforesaid FIR No. 142/2023, the prayer is dismissed."
    )
    refs = extract_fir_references(order_text)
    assert len(refs) == 3

    by_num = {r["fir_number"]: r for r in refs}
    assert "142/2023" in by_num
    assert by_num["142/2023"]["year"] == 2023
    assert by_num["142/2023"]["police_station"] == "Connaught Place"

    assert "55/2022" in by_num
    assert by_num["55/2022"]["year"] == 2022
    assert by_num["55/2022"]["police_station"] == "Indiranagar"

    assert "89/2021" in by_num
    assert by_num["89/2021"]["year"] == 2021
    assert by_num["89/2021"]["police_station"] == "Hauz Khas"


def test_extract_fir_references_merges_station_on_duplicate_mentions() -> None:
    text = (
        "In connection with FIR No. 77/2024, bail was initially rejected. "
        "Later, FIR No. 77/2024 registered at Police Station Cyber Cell was quashed."
    )
    refs = extract_fir_references(text)
    assert len(refs) == 1
    assert refs[0]["fir_number"] == "77/2024"
    assert refs[0]["year"] == 2024
    assert refs[0]["police_station"] == "Cyber Cell"


# ---------------------------------------------------------------------------
# 3. _build_docket enrichment
# ---------------------------------------------------------------------------


def test_build_docket_cnr_ecourts_url_and_fir_references(monkeypatch: pytest.MonkeyPatch) -> None:
    meta = JudgmentMeta(
        case_id="hc:2024:dhc:999",
        court_tier="high_court",
        court_code="7_26",
        court_name="High Court of Delhi",
        cnr="DLHC010123452024",
        title="Rohan v. State",
        decision_date=Date(2024, 5, 14),
        year=2024,
        provenance=_sample_prov(),
        snippet="Quashing sought for FIR No. 142/2023 at P.S. Connaught Place.",
        docket_extra={"case_number": "CRL.M.C. 1234/2024"},
    )

    # Always works on current CaseDocket (pre-merge or post-merge)
    docket = _build_docket(meta)
    assert docket.cnr == "DLHC010123452024"
    assert docket.case_number == "CRL.M.C. 1234/2024"

    # When CaseDocket exposes ecourts_url and fir_references (post-merge with Task 1.1),
    # _build_docket populates both cleanly.
    if "ecourts_url" in CaseDocket.model_fields and "fir_references" in CaseDocket.model_fields:
        assert docket.ecourts_url == (
            "https://services.ecourts.gov.in/ecourtindia_v6/?p=casestatus/index&cnr_number=DLHC010123452024"
        )
        assert docket.fir_references and docket.fir_references[0]["fir_number"] == "142/2023"
    else:
        class _ExtendedDocket(CaseDocket):
            ecourts_url: str | None = None
            fir_references: list[dict[str, Any]] = Field(default_factory=list)

        import importlib

        gj_mod = importlib.import_module("nyaya.tools.get_judgment")

        monkeypatch.setattr(gj_mod, "CaseDocket", _ExtendedDocket)
        ext_docket = _build_docket(meta)
        assert ext_docket.ecourts_url == (
            "https://services.ecourts.gov.in/ecourtindia_v6/?p=casestatus/index&cnr_number=DLHC010123452024"
        )
        assert len(ext_docket.fir_references) == 1
        assert ext_docket.fir_references[0]["fir_number"] == "142/2023"
        assert ext_docket.fir_references[0]["police_station"] == "Connaught Place"


# ---------------------------------------------------------------------------
# 4. 36-State/UT CCTNS FIR Portals YAML + 9th MCP Resource
# ---------------------------------------------------------------------------


async def test_fir_portals_directory_yaml_and_ninth_mcp_resource() -> None:
    yaml_path = (
        Path(__file__).resolve().parents[1]
        / "nyaya"
        / "ingest"
        / "data"
        / "fir_portals_directory.yaml"
    )
    assert yaml_path.is_file(), f"Missing {yaml_path}"
    data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    notice = str(data.get("legal_notice") or "")
    assert "Youth Bar Association of India v. Union of India" in notice
    assert "(2016) 9 SCC 473" in notice
    assert "DPDP Act 2023" in notice

    portals = data.get("portals")
    assert isinstance(portals, list)
    assert len(portals) == 36
    codes = {p["state_code"] for p in portals}
    assert len(codes) == 36
    for p in portals:
        assert p["state_code"]
        assert p["state_ut"]
        assert p["portal_name"]
        assert str(p["fir_portal_url"]).startswith("https://")
        assert "indiankanoon" not in str(p["fir_portal_url"]).lower()

    payload = json.loads(resources_pkg.read_fir_portals())
    assert payload["total"] == 36
    assert "Youth Bar Association" in payload["legal_notice"]
    assert len(payload["portals"]) == 36

    storage.set_backend(_build_rich_memory_backend())
    mcp = FastMCP("test-ninth-resource")
    resources_pkg.register(mcp)
    static_uris = {str(r.uri) for r in await mcp.list_resources()}
    template_uris = {str(t.uri_template) for t in await mcp.list_resource_templates()}
    all_uris = static_uris | template_uris
    assert "nyaya://directories/fir-portals" in static_uris
    assert len(all_uris) == 9


# ---------------------------------------------------------------------------
# 5. ResearchPacksFetcher: DDL Dropbox, HF India Public Courts, DAKSH CSVs
# ---------------------------------------------------------------------------


def test_research_packs_sync_ddl_courts_and_daksh(tmp_path: Path) -> None:
    # Build synthetic artifacts
    courts_buf = io.BytesIO()
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "entity_uid": "dist:mh:pune",
                    "court_name": "District and Sessions Court, Pune",
                    "court_type": "district",
                    "city": "Pune",
                    "state": "Maharashtra",
                    "established_year": 1960,
                    "jurisdiction": "Pune District",
                    "source": "eCourts",
                }
            ]
        ),
        courts_buf,
    )
    courts_bytes = courts_buf.getvalue()
    courts_sha = hashlib.sha256(courts_bytes).hexdigest()

    ddl_pq_buf = io.BytesIO()
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "case_id": "ddl:mh:2015:1",
                    "cnr": "MHAU020000012015",
                    "state_code": "MH",
                    "year": 2015,
                    "title": "State v. Accused",
                    "predicted_religion": "DROP_ME",
                    "predicted_caste": "DROP_ME",
                }
            ]
        ),
        ddl_pq_buf,
    )
    ddl_zip_buf = io.BytesIO()
    with zipfile.ZipFile(ddl_zip_buf, "w") as zf:
        zf.writestr("cases_2015.parquet", ddl_pq_buf.getvalue())
    ddl_zip_bytes = ddl_zip_buf.getvalue()
    ddl_zip_sha = hashlib.sha256(ddl_zip_bytes).hexdigest()

    daksh_csv_bytes = b"case_type,category,stage\nSessions Case,Criminal,Evidence\n"
    daksh_sha = hashlib.sha256(daksh_csv_bytes).hexdigest()

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "huggingface.co" and "therajasekhar/india-public-courts" in req.url.path:
            return httpx.Response(200, content=courts_bytes)
        if req.url.host == "www.dropbox.com":
            return httpx.Response(200, content=ddl_zip_bytes)
        if req.url.host == "www.dakshindia.org":
            return httpx.Response(200, content=daksh_csv_bytes)
        return httpx.Response(404)

    http = SafeHttpFetcher(
        allowed_domains=["huggingface.co", "www.dropbox.com", "www.dakshindia.org"],
        transport=httpx.MockTransport(_handler),
    )
    fetcher = ResearchPacksFetcher(http_fetcher=http)

    # Dry run creates no files
    dry_res = fetcher.sync_india_public_courts(work_dir=tmp_path / "dry", dry_run=True)
    assert dry_res.dry_run is True
    assert not (tmp_path / "dry" / "raw").exists()

    # Fixture mode writes deterministic local files
    fix_dir = tmp_path / "fixture"
    fix_courts = fetcher.sync_india_public_courts(work_dir=fix_dir, fixture=True)
    assert fix_courts.dest_path is not None and fix_courts.dest_path.is_file()
    fix_ddl = fetcher.sync_ddl_archive(work_dir=fix_dir, fixture=True)
    assert fix_ddl.dest_path is not None and fix_ddl.dest_path.is_file()
    fix_daksh = fetcher.sync_daksh_csvs(work_dir=fix_dir, fixture=True)
    assert len(fix_daksh) >= 1 and fix_daksh[0].dest_path is not None and fix_daksh[0].dest_path.is_file()

    # Live mocked sync with SHA-256 verification
    live_dir = tmp_path / "live"
    res_courts = fetcher.sync_india_public_courts(work_dir=live_dir, expected_sha256=courts_sha)
    assert res_courts.sha256 == courts_sha
    court_rows = fetcher.load_india_public_courts(live_dir / "raw" / "india_public_courts")
    assert len(court_rows) == 1
    assert court_rows[0]["state_code"] == "MH"

    res_ddl = fetcher.sync_ddl_archive(work_dir=live_dir, expected_sha256=ddl_zip_sha)
    assert res_ddl.sha256 == ddl_zip_sha
    assert (live_dir / "raw" / "ddl_81m" / "cases_2015.parquet").is_file()

    res_daksh = fetcher.sync_daksh_csvs(
        work_dir=live_dir,
        urls=["https://www.dakshindia.org/case_types.csv"],
        expected_sha256s={"https://www.dakshindia.org/case_types.csv": daksh_sha},
    )
    assert len(res_daksh) == 1
    assert res_daksh[0].sha256 == daksh_sha
    daksh_rows = fetcher.load_daksh_mappings(live_dir / "raw" / "daksh")
    assert daksh_rows[0]["case_type"] == "Sessions Case"

    # Allowlist is strictly enforced by SafeHttpFetcher
    with pytest.raises(SecurityError, match="Disallowed domain"):
        fetcher.sync_india_public_courts(
            work_dir=live_dir,
            url="https://evil.example.org/courts.parquet",
        )


# ---------------------------------------------------------------------------
# 6. Zero-OOM DuckDB Streaming Compactor
# ---------------------------------------------------------------------------


def test_compact_ddl_streaming_and_build_compacted_parquets(tmp_path: Path) -> None:
    staged_ddl = tmp_path / "staged_ddl"
    staged_ddl.mkdir(parents=True)

    # Parquet batch with all 8 banned demographic columns + 2 states / 2 years
    row_mh_2015: dict[str, Any] = {
        "case_id": "ddl:mh:2015:1",
        "cnr": "MHAU020000012015",
        "state_code": "MH",
        "court_code": "MH_DIST_01",
        "court_name": "District and Sessions Court, Pune",
        "district": "Pune",
        "title": "State of Maharashtra v. Accused A",
        "decision_date": "2015-08-12",
        "year": 2015,
        "disposal_nature": "Acquitted",
        "case_type": "Sessions Case",
        "act": "IPC",
        "commercial_safe": True,  # must be forced False
    }
    row_dl_2016: dict[str, Any] = {
        "case_id": "ddl:dl:2016:2",
        "cnr": "DLST010000022016",
        "state_code": "Delhi",  # normalizes to DL
        "court_code": "DL_DIST_01",
        "court_name": "Saket District Court",
        "district": "South Delhi",
        "title": "State v. Accused B",
        "decision_date": "2016-03-20",
        "year": 2016,
        "disposal_nature": "Convicted",
        "case_type": "Criminal",
        "act": "IPC",
        "commercial_safe": True,
    }
    for col in DDL_BANNED_DEMOGRAPHIC_COLUMNS:
        row_mh_2015[col] = "SENSITIVE"
        row_dl_2016[col] = "SENSITIVE"

    pq.write_table(pa.Table.from_pylist([row_mh_2015, row_dl_2016]), staged_ddl / "part1.parquet")

    # CSV batch for MH 2016 with missing `decision_date` and `bench` columns
    (staged_ddl / "part2.csv").write_text(
        "case_id,cnr,state_code,court_code,court_name,district,title,year,disposal_nature,case_type,act,predicted_religion\n"
        "ddl:mh:2016:3,MHAU020000032016,MH,MH_DIST_02,District Court Thane,Thane,State v. Accused C,2016,Disposed,Civil,CPC,DROP\n",
        encoding="utf-8",
    )

    # Also test hc_staged_dir streaming compaction
    staged_hc = tmp_path / "staged_hc"
    staged_hc.mkdir(parents=True)
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "case_id": "hc:2024:7_26:1",
                    "cnr": "DLHC010000012024",
                    "court_code": "7~26",
                    "court_name": "High Court of Delhi",
                    "bench": "Principal",
                    "neutral_citation": "2024:DHC:1",
                    "title": "X v. State",
                    "petitioner": "X",
                    "respondent": "State",
                    "judge": "Vibhu Bakhru",
                    "author_judge": "Vibhu Bakhru",
                    "bench_strength": 1,
                    "decision_date": "2024-02-01",
                    "year": 2024,
                    "disposal_nature": "Allowed",
                    "case_type": "CRL.M.C.",
                    "act": "CrPC",
                }
            ]
        ),
        staged_hc / "hc_raw.parquet",
    )

    out_dir = tmp_path / "build"
    parts = compact_ddl_streaming(
        staged_ddl,
        out_dir,
        public_base_url="https://cdn.example.org/nyaya",
    )
    assert len(parts) == 3
    s3_keys = {p["s3_key"] for p in parts}
    assert s3_keys == {
        "parquet/district_court/state=MH/year=2015.parquet",
        "parquet/district_court/state=MH/year=2016.parquet",
        "parquet/district_court/state=DL/year=2016.parquet",
    }
    for p in parts:
        fpath = out_dir / p["s3_key"]
        assert fpath.is_file()
        assert verify_partition_sha256(fpath, p["sha256"])
        assert p["public_url"] == f"https://cdn.example.org/nyaya/{p['s3_key']}"

    # Inspect schema & values via DuckDB
    con = duckdb.connect(":memory:")
    try:
        mh_path = str(out_dir / "parquet/district_court/state=MH/year=2015.parquet").replace("'", "''")
        cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{mh_path}')").fetchall()]
        for banned in DDL_BANNED_DEMOGRAPHIC_COLUMNS:
            assert banned not in cols
        row_vals = con.execute(
            f"SELECT commercial_safe, license_spdx, terms_status, source_id FROM read_parquet('{mh_path}')"
        ).fetchone()
        assert row_vals == (False, "CC-BY-NC-SA-4.0", "non_commercial_only", "ddl_81m")
    finally:
        con.close()

    # Wire into build_compacted_parquets
    build2 = tmp_path / "build2"
    manifest_path = build_compacted_parquets(
        build2,
        ddl_staged_dir=staged_ddl,
        hc_staged_dir=staged_hc,
        commercial_safe_only=False,
    )
    manifest = load_manifest(manifest_path)
    assert manifest.datasets["district_court"].row_count == 3
    assert manifest.datasets["district_court"].commercial_safe is False
    assert manifest.datasets["high_court"].row_count == 1
    gate_res = check_licensing_and_provenance(manifest_path=manifest_path)
    assert gate_res.passed, gate_res.errors


# ---------------------------------------------------------------------------
# 7. DuckDBStore district_court state/year partitions & union_by_name=true
# ---------------------------------------------------------------------------


def test_duckdb_store_district_court_state_year_filters_and_union_by_name(tmp_path: Path) -> None:
    build_dir = tmp_path / "dc_build"
    # Partition 1: MH 2015 (has decision_date and court_code)
    p1_dir = build_dir / "parquet" / "district_court" / "state=MH"
    p1_dir.mkdir(parents=True)
    p1_path = p1_dir / "year=2015.parquet"
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "case_id": "ddl:mh:2015:1",
                    "cnr": "MHAU020000012015",
                    "state_code": "MH",
                    "court_code": "MH_PUNE_01",
                    "court_name": "District Court, Pune",
                    "district": "Pune",
                    "title": "State of Maharashtra v. Accused A",
                    "decision_date": "2015-08-12",
                    "year": 2015,
                    "disposal_nature": "Acquitted",
                    "case_type": "Sessions Case",
                    "act": "IPC",
                    "commercial_safe": False,
                }
            ]
        ),
        p1_path,
    )

    # Partition 2: MH 2016 (missing decision_date, court_code, and act columns -> tests union_by_name=true)
    p2_path = p1_dir / "year=2016.parquet"
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "case_id": "ddl:mh:2016:2",
                    "cnr": "MHAU020000022016",
                    "state_code": "MH",
                    "court_name": "District Court, Nagpur",
                    "district": "Nagpur",
                    "title": "State of Maharashtra v. Accused B",
                    "year": 2016,
                    "disposal_nature": "Convicted",
                    "case_type": "Criminal",
                    "commercial_safe": False,
                }
            ]
        ),
        p2_path,
    )

    # Partition 3: DL 2016 (lacks decision_date completely)
    dl_dir = build_dir / "parquet" / "district_court" / "state=DL"
    dl_dir.mkdir(parents=True)
    p3_path = dl_dir / "year=2016.parquet"
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "case_id": "ddl:dl:2016:3",
                    "cnr": "DLST010000032016",
                    "state_code": "DL",
                    "court_name": "District Court, Saket",
                    "district": "South Delhi",
                    "title": "State v. Accused C",
                    "year": 2016,
                    "disposal_nature": "Disposed",
                    "commercial_safe": False,
                }
            ]
        ),
        p3_path,
    )

    manifest_obj = {
        "schema_version": "2.0",
        "generated_at": "2026-11-28T00:00:00Z",
        "datasets": {
            "district_court": {
                "license_spdx": "CC-BY-NC-SA-4.0",
                "commercial_safe": False,
                "terms_status": "non_commercial_only",
                "row_count": 3,
                "partitions": [
                    {
                        "state_code": "MH",
                        "year_min": 2015,
                        "year_max": 2015,
                        "rows": 1,
                        "s3_key": "parquet/district_court/state=MH/year=2015.parquet",
                    },
                    {
                        "state_code": "MH",
                        "year_min": 2016,
                        "year_max": 2016,
                        "rows": 1,
                        "s3_key": "parquet/district_court/state=MH/year=2016.parquet",
                    },
                    {
                        "state_code": "DL",
                        "year_min": 2016,
                        "year_max": 2016,
                        "rows": 1,
                        "s3_key": "parquet/district_court/state=DL/year=2016.parquet",
                    },
                ],
            }
        },
    }
    m_path = build_dir / "manifest.json"
    m_path.write_text(json.dumps(manifest_obj), encoding="utf-8")

    store = DuckDBStore(
        manifest=load_manifest(m_path),
        base_dir=build_dir,
        temp_dir=tmp_path / "duck_tmp",
        offline_only=True,
    )
    try:
        # 1. Search by state across heterogeneous schemas (missing decision_date / court_code / act)
        mh_rows, mh_total = store.search_judgments(
            tier="district_court",
            state="Maharashtra",
            commercial_safe_only=False,
        )
        assert mh_total == 2
        assert {r["case_id"] for r in mh_rows} == {"ddl:mh:2015:1", "ddl:mh:2016:2"}

        # 2. Search by court name when partition lacks court_code on manifest
        pune_rows, pune_total = store.search_judgments(
            tier="district_court",
            state="MH",
            court="Pune",
            commercial_safe_only=False,
        )
        assert pune_total == 1
        assert pune_rows[0]["case_id"] == "ddl:mh:2015:1"

        # 3. Partition without decision_date at all (DL 2016) must not crash ORDER BY
        dl_rows, dl_total = store.search_judgments(
            tier="district_court",
            state="DL",
            commercial_safe_only=False,
        )
        assert dl_total == 1
        assert dl_rows[0]["case_id"] == "ddl:dl:2016:3"

        # 4. Aggregate by year for MH across state=MH/year=*.parquet
        agg_yr = store.aggregate(
            "district_court",
            "year",
            filters={"state": "MH"},
            commercial_safe_only=False,
        )
        assert agg_yr.total_matched == 2
        assert {b.key: b.count for b in agg_yr.buckets} == {"2015": 1, "2016": 1}

        # 5. Commercial-safe mode blocks district_court
        with pytest.raises(CommercialLicenseBlocked):
            store.search_judgments(
                tier="district_court",
                state="MH",
                commercial_safe_only=True,
            )

        # 6. 16-char CNR lookup falls back to district_court pruned by state + year
        dc_ds, dc_row = store.lookup_judgment_by_id(
            "DLST010000032016",
            commercial_safe_only=False,
        )
        assert dc_ds == "district_court"
        assert dc_row is not None
        assert dc_row["case_id"] == "ddl:dl:2016:3"
        assert store.lookup_judgment_by_id("DLST010000032016", commercial_safe_only=True) == (None, None)

        from nyaya.tools.get_judgment import _duckdb_row_to_meta

        dc_meta = _duckdb_row_to_meta(
            "district_court", dc_row, analytics=store, fallback_id="DLST010000032016"
        )
        assert dc_meta.court_tier == "district_court"
        assert dc_meta.provenance.commercial_safe is False
    finally:
        store.close()
