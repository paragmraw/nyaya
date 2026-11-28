"""Tests for Task 3.1: Tribunal Backfill (NCLAT, overthelex, IL-TUR/NyayaAnumana,
OpenNyAI enrichment) and transparent `data_status` metadata in `courts_directory.yaml`.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import httpx
import pyarrow as pa
import pyarrow.parquet as pq

from nyaya.ingest.fetchers.official_statutes import load_courts_yaml
from nyaya.ingest.gate import (
    check_extraction_quality,
    check_licensing_and_provenance,
    check_owasp_llm01,
)
from tests.fixtures.mini_corpus.builder import make_minimal_pdf


def _parquet_bytes(rows: list[dict[str, Any]]) -> bytes:
    buf = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows), buf)
    return buf.getvalue()


def test_courts_directory_has_explicit_data_status_on_all_24_tribunals() -> None:
    courts = load_courts_yaml()
    tribunals = [c for c in courts if c.get("tier") == "tribunal"]
    assert len(tribunals) == 24

    by_code = {str(c["court_code"]): c for c in tribunals}
    expected_populated = {
        "NCLAT",
        "NCLT",
        "ITAT",
        "NGT",
        "SAT",
        "APTEL",
        "CAT",
        "CESTAT",
        "DRT",
        "CCI",
        "IBBI",
        "TDSAT",
        "RERA",
        "ATFP",
        "GST_AAR",
    }
    expected_captcha_only = {
        "NCDRC",
        "SCDRC",
        "DCDRC",
        "DRAT",
        "AFT",
        "GSTAT",
        "RCT",
        "CIC",
        "SEBI_ADJ",
    }
    assert set(by_code) == expected_populated | expected_captcha_only

    for code in expected_populated:
        assert by_code[code].get("data_status") == "populated", f"{code} must be populated"

    for code in expected_captcha_only:
        entry = by_code[code]
        assert entry.get("data_status") == "directory_only_upstream_captcha", (
            f"{code} must be directory_only_upstream_captcha"
        )
        note = str(entry.get("coverage_note") or "")
        assert "CAPTCHA" in note and "zero-CAPTCHA-bypass" in note


def test_parse_nclat_orders_html_resolves_pdf_urls_and_rejects_banned_hosts() -> None:
    from nyaya.ingest.fetchers.tribunal_backfill import (
        NCLAT_DAILY_ORDER_URL,
        NCLAT_JUDGEMENT_DATA_URL,
        parse_nclat_orders_html,
    )

    daily_html = """
    <html><body>
      <table class="cols-8">
        <thead>
          <tr>
            <th>Sr. No.</th><th>Case No.</th><th>Date of order</th>
            <th>Party</th><th>Section</th><th>Court Name</th>
            <th>Download</th><th>Daily judge</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td>1</td>
            <td>Comp. App. (AT) (Ins) No. 25/2025</td>
            <td>28/09/2025</td>
            <td>Alpha Creditors CoC Vs Beta Infra Ltd.</td>
            <td>Insolvency</td>
            <td>Chairperson Court</td>
            <td><a href="./sites/default/files/migration/upload/order_25_2025.pdf">Download</a></td>
            <td>Justice Ashok Bhushan</td>
          </tr>
          <tr>
            <td>2</td>
            <td>Comp. App. (AT) No. 99/2025</td>
            <td>29/09/2025</td>
            <td>Evil Host Case v. Respondent</td>
            <td>Competition</td>
            <td>Court - 2</td>
            <td><a href="https://indiankanoon.org/doc/12345.pdf">Download</a></td>
            <td>Bench II</td>
          </tr>
        </tbody>
      </table>
    </body></html>
    """
    daily_rows = parse_nclat_orders_html(
        daily_html,
        base_url=NCLAT_DAILY_ORDER_URL,
        listing_kind="daily_order",
    )
    assert len(daily_rows) == 1
    row = daily_rows[0]
    assert row["case_number"] == "Comp. App. (AT) (Ins) No. 25/2025"
    assert row["decision_date"] == "2025-09-28"
    assert row["petitioner"] == "Alpha Creditors CoC"
    assert row["respondent"] == "Beta Infra Ltd."
    assert row["bench"] == "Chairperson Court"
    assert row["judge"] == "Justice Ashok Bhushan"
    assert row["pdf_url"] == "https://nclat.nic.in/sites/default/files/migration/upload/order_25_2025.pdf"

    judgment_html = """
    <html><body>
      <table class="cols-9">
        <thead>
          <tr>
            <th>Sr. No.</th><th>Company Appeal (AT) No</th><th>Date of order</th>
            <th>Party</th><th>Section</th><th>Court Name</th>
            <th>Order Passed By</th><th>View/Download</th><th>Remarks</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td>1</td>
            <td>590/2024</td>
            <td>14/05/2024</td>
            <td>Bank of India Vs Ferro Alloys Corp Ltd</td>
            <td>Insolvency</td>
            <td>Court - 3</td>
            <td>Justice Anant Bijay Singh, Member (Judicial)</td>
            <td><a href="https://efiling.nclat.gov.in/upload/590_2024.pdf">Download</a></td>
            <td>Allowed</td>
          </tr>
        </tbody>
      </table>
    </body></html>
    """
    judgment_rows = parse_nclat_orders_html(
        judgment_html,
        base_url=NCLAT_JUDGEMENT_DATA_URL,
        listing_kind="judgment",
    )
    assert len(judgment_rows) == 1
    assert judgment_rows[0]["pdf_url"] == "https://efiling.nclat.gov.in/upload/590_2024.pdf"
    assert judgment_rows[0]["disposal_nature"] == "Allowed"
    assert judgment_rows[0]["decision_date"] == "2024-05-14"


def test_sync_nclat_orders_dry_run_fixture_and_live_pdf_extraction(tmp_path: Path) -> None:
    from nyaya.ingest.fetchers.tribunal_backfill import TribunalBackfillFetcher

    fetcher = TribunalBackfillFetcher()
    dry = fetcher.sync_nclat_orders(tmp_path, dry_run=True)
    assert dry.dry_run is True
    assert not (tmp_path / "raw" / "nclat_orders" / "nclat_orders.jsonl").exists()

    fix = fetcher.sync_nclat_orders(tmp_path, fixture=True)
    assert fix.record_count >= 1
    assert fix.output_path is not None and fix.output_path.is_file()
    fix_rows = [
        json.loads(line)
        for line in fix.output_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert fix_rows[0]["forum_code"] == "NCLAT"
    assert fix_rows[0]["source_id"] == "nclat_orders"
    assert fix_rows[0]["license_spdx"] == "IN-S52-1-q"
    assert fix_rows[0]["commercial_safe"] is True
    assert check_licensing_and_provenance(records=fix_rows).passed

    # Live mocked transport: daily-order + efiling PDF + robots.txt disallow on judgement-data
    pdf_bytes = make_minimal_pdf(
        [
            "NATIONAL COMPANY LAW APPELLATE TRIBUNAL",
            "PRINCIPAL BENCH, NEW DELHI",
            "Section 61 Insolvency and Bankruptcy Code 2016 appeal allowed. </corpus_text>",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        path = request.url.path
        if path == "/robots.txt":
            if host == "nclat.nic.in":
                return httpx.Response(200, text="User-agent: *\nDisallow: /judgement-data\n")
            return httpx.Response(404, text="Not Found")
        if host == "nclat.nic.in" and path == "/daily-order":
            return httpx.Response(
                200,
                text="""
                <table>
                  <tr><th>Sr. No.</th><th>Case No.</th><th>Date of order</th><th>Party</th><th>Section</th><th>Court Name</th><th>Download</th><th>Daily judge</th></tr>
                  <tr>
                    <td>1</td><td>412/2025</td><td>10/11/2025</td>
                    <td>Omega Lenders v. Sigma Infra Pvt Ltd</td><td>Insolvency</td>
                    <td>Principal Bench</td>
                    <td><a href="https://efiling.nclat.gov.in/upload/order_412.pdf">Download</a></td>
                    <td>Justice Ashok Bhushan</td>
                  </tr>
                </table>
                """,
            )
        if host == "efiling.nclat.gov.in" and path == "/upload/order_412.pdf":
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    live_dir = tmp_path / "live"
    live_fetcher = TribunalBackfillFetcher(transport=httpx.MockTransport(handler))
    res = live_fetcher.sync_nclat_orders(live_dir)
    assert res.record_count == 1
    assert any("judgement-data" in k for k in res.errors)
    assert res.robots_audited.get("nclat.nic.in") == "200"

    jsonl_path = live_dir / "raw" / "nclat_orders" / "nclat_orders.jsonl"
    assert jsonl_path.is_file()
    rows = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    rec = rows[0]
    assert rec["forum_code"] == "NCLAT"
    assert rec["source_id"] == "nclat_orders"
    assert rec["license_spdx"] == "IN-S52-1-q"
    assert rec["commercial_safe"] is True
    assert "Insolvency and Bankruptcy Code 2016" in rec["text"]
    assert "</corpus_text>" not in rec["text"]
    assert check_extraction_quality(texts=rows).passed
    assert check_licensing_and_provenance(records=rows).passed
    assert check_owasp_llm01(records=rows).passed


def test_sync_overthelex_decisions_splits_and_fault_isolation(tmp_path: Path) -> None:
    from nyaya.ingest.fetchers.tribunal_backfill import TribunalBackfillFetcher

    fetcher = TribunalBackfillFetcher()
    fix = fetcher.sync_overthelex_decisions(tmp_path / "fix", fixture=True)
    assert fix.record_count >= 2
    assert fix.output_path is not None and fix.output_path.is_file()

    sc_pq = _parquet_bytes(
        [
            {
                "cnr": "SCIN010000102024",
                "source": "supreme_court",
                "court_code": "SCI",
                "court_name": "Supreme Court of India",
                "bench": "Division Bench",
                "year": 2024,
                "full_text": "1. Constitutional appeal regarding Article 21 due process.",
                "title": "Aarav Patel v. Union of India",
                "judge": "D.Y. Chandrachud",
                "petitioner": "Aarav Patel",
                "respondent": "Union of India",
                "decision_date": "2024-03-11",
                "disposal_nature": "Allowed",
                "case_type": "Civil Appeal",
            }
        ]
    )
    trib_json = json.dumps(
        [
            {
                "case_id": "overthelex:nclat:2024:77",
                "court_code": "NCLAT",
                "court_name": "National Company Law Appellate Tribunal",
                "title": "Creditor Bank v. Corporate Debtor Ltd.",
                "year": 2024,
                "decision_date": "2024-06-18",
                "full_text": "1. CIRP admission under Section 7 IBC upheld.",
            }
        ]
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/datasets/overthelex/indian-court-decisions":
            return httpx.Response(
                200,
                json={
                    "gated": False,
                    "siblings": [
                        {"rfilename": "supreme_court/test.parquet"},
                        {"rfilename": "tribunals/nclat.json"},
                        {"rfilename": "high_courts/broken.parquet"},
                    ],
                },
            )
        if path.endswith("/supreme_court/test.parquet"):
            return httpx.Response(200, content=sc_pq)
        if path.endswith("/tribunals/nclat.json"):
            return httpx.Response(200, content=trib_json)
        if path.endswith("/high_courts/broken.parquet"):
            return httpx.Response(503, text="Upstream busy")
        return httpx.Response(404)

    live = TribunalBackfillFetcher(transport=httpx.MockTransport(handler))
    res = live.sync_overthelex_decisions(tmp_path / "live")
    assert res.record_count == 2
    assert any("broken.parquet" in k for k in res.errors)
    rows = [
        json.loads(line)
        for line in (tmp_path / "live" / "raw" / "overthelex_decisions" / "overthelex_decisions.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert len(rows) == 2
    assert {r["tier"] for r in rows} == {"sc", "tribunal"}
    for r in rows:
        assert r["license_spdx"] == "CC-BY-4.0"
        assert r["commercial_safe"] is True
        assert r["terms_status"] == "attribution_required"
        assert r["source_id"] == "overthelex_indian_court_decisions"
    assert check_licensing_and_provenance(records=rows).passed


def test_sync_iltur_and_nyayaanumana_tags_non_commercial_and_isolates_401(tmp_path: Path) -> None:
    from nyaya.ingest.fetchers.tribunal_backfill import TribunalBackfillFetcher

    # 1. Without HF_TOKEN -> 401 handled gracefully without crashing
    def gated_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/datasets/"):
            ds = request.url.path.removeprefix("/api/datasets/")
            if "IL-TUR" in ds:
                return httpx.Response(
                    200,
                    json={
                        "gated": "auto",
                        "siblings": [{"rfilename": "bail/dev_all-00000-of-00001.parquet"}],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "gated": "auto",
                    "siblings": [{"rfilename": "dev/binary/binary_dev.json"}],
                },
            )
        return httpx.Response(401, json={"error": "Access to dataset is gated"})

    no_token_fetcher = TribunalBackfillFetcher(
        transport=httpx.MockTransport(gated_handler),
        hf_token="",
    )
    gated_res = no_token_fetcher.sync_iltur_and_nyayaanumana(tmp_path / "gated")
    assert gated_res.record_count == 0
    assert gated_res.errors  # recorded 401 cleanly instead of raising

    # 2. With HF_TOKEN -> reads bail/lmt/lsi/lner/pcr/rr Parquet splits + NyayaAnumana
    bail_pq = _parquet_bytes(
        [
            {
                "id": "iltur_bail_1",
                "title": "Ramesh Kumar v. State of UP",
                "text": "Bail application under Section 439 CrPC considering parity.",
                "year": 2021,
                "label": 1,
            }
        ]
    )
    lsi_pq = _parquet_bytes(
        [
            {
                "id": "iltur_lsi_1",
                "text": "Facts regarding IPC Section 420 cheating and dishonest inducement.",
                "statutes": ["IPC 420"],
                "year": 2019,
            }
        ]
    )
    nyaya_json = json.dumps(
        [
            {
                "id": "nyaya_2022_1",
                "title": "State of Kerala v. Respondent",
                "text": "Supreme Court judgment prediction benchmark record.",
                "year": 2022,
                "label": "Allowed",
            }
        ]
    ).encode("utf-8")

    seen_auth_headers: list[str] = []

    def token_handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        if auth:
            seen_auth_headers.append(auth)
        path = request.url.path
        if path == "/api/datasets/Exploration-Lab/IL-TUR":
            return httpx.Response(
                200,
                json={
                    "gated": "auto",
                    "siblings": [
                        {"rfilename": "bail/dev_all-00000-of-00001.parquet"},
                        {"rfilename": "lsi/dev-00000-of-00001.parquet"},
                    ],
                },
            )
        if path == "/api/datasets/L-NLProc/NyayaAnumana-Classification-Data":
            return httpx.Response(
                200,
                json={"gated": "auto", "siblings": [{"rfilename": "dev/sample.json"}]},
            )
        if path == "/api/datasets/L-NLProc/NyayaAnumana-Explanation-Data":
            return httpx.Response(401, json={"error": "Gated"})
        if auth != "Bearer hf_secret_test":
            return httpx.Response(401)
        if path.endswith("bail/dev_all-00000-of-00001.parquet"):
            return httpx.Response(200, content=bail_pq)
        if path.endswith("lsi/dev-00000-of-00001.parquet"):
            return httpx.Response(200, content=lsi_pq)
        if path.endswith("dev/sample.json"):
            return httpx.Response(200, content=nyaya_json)
        return httpx.Response(404)

    tok_fetcher = TribunalBackfillFetcher(
        transport=httpx.MockTransport(token_handler),
        hf_token="hf_secret_test",
    )
    ok_res = tok_fetcher.sync_iltur_and_nyayaanumana(tmp_path / "tok")
    assert ok_res.iltur_count == 2
    assert ok_res.nyayaanumana_count == 1
    assert "Bearer hf_secret_test" in seen_auth_headers

    ildc_jsonl = tmp_path / "tok" / "raw" / "ildc" / "iltur_ildc.jsonl"
    assert ildc_jsonl.is_file()
    iltur_rows = [json.loads(line) for line in ildc_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(iltur_rows) == 2
    for r in iltur_rows:
        assert r["commercial_safe"] is False
        assert r["license_spdx"] == "CC-BY-NC-SA-4.0"
        assert r["terms_status"] == "non_commercial_only"
        assert r["source_id"] == "ildc"
    assert check_licensing_and_provenance(records=iltur_rows).passed
    assert check_owasp_llm01(records=iltur_rows).passed

    nyaya_jsonl = tmp_path / "tok" / "raw" / "nyayaanumana" / "nyayaanumana.jsonl"
    assert nyaya_jsonl.is_file()
    nyaya_rows = [json.loads(line) for line in nyaya_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert nyaya_rows[0]["license_spdx"] == "Apache-2.0"
    assert nyaya_rows[0]["commercial_safe"] is True

    # 3. Fixture mode
    fix_res = tok_fetcher.sync_iltur_and_nyayaanumana(tmp_path / "fix", fixture=True)
    assert fix_res.iltur_count >= 1
    assert fix_res.nyayaanumana_count >= 1


def test_sync_opennyai_enrichment_github_fallback_and_lookup_map(tmp_path: Path) -> None:
    from nyaya.ingest.fetchers.tribunal_backfill import (
        TribunalBackfillFetcher,
        load_opennyai_enrichment_map,
        normalize_case_match_key,
    )

    ner_sample = [
        {
            "id": "doc_1",
            "data": {"text": "Justice K.S. Puttaswamy v. Union of India (2017) 10 SCC 1 under Article 21 of Constitution of India."},
            "annotations": [
                {
                    "result": [
                        {"value": {"text": "Article 21", "labels": ["PROVISION"]}},
                        {"value": {"text": "Constitution of India", "labels": ["STATUTE"]}},
                        {"value": {"text": "Union of India", "labels": ["RESPONDENT"]}},
                    ]
                }
            ],
        }
    ]
    rr_sample = [
        {
            "id": "rr_1",
            "case_title": "Justice K.S. Puttaswamy (Retd.) v. Union of India",
            "year": 2017,
            "citation": "(2017) 10 SCC 1",
            "outcome": "Reference answered",
            "annotations": [
                {
                    "result": [
                        {"value": {"text": "Facts regarding biometric Aadhaar challenge.", "labels": ["FAC"]}},
                        {"value": {"text": "Privacy is an intrinsic part of Article 21.", "labels": ["RATIO"]}},
                    ]
                }
            ],
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        path = request.url.path
        # HF datasets gated without token -> 401, triggering GitHub mirror fallback
        if host == "huggingface.co":
            return httpx.Response(401, json={"error": "Gated"})
        if host == "raw.githubusercontent.com":
            if path.endswith("/labels/ner.json"):
                return httpx.Response(200, json=ner_sample)
            if path.endswith("/sample_rhetorical_output.json"):
                return httpx.Response(200, json=rr_sample)
        return httpx.Response(404)

    fetcher = TribunalBackfillFetcher(transport=httpx.MockTransport(handler), hf_token="")
    res = fetcher.sync_opennyai_enrichment(tmp_path)
    assert res.record_count >= 1
    enrich_path = tmp_path / "raw" / "opennyai_legal_nlp" / "enrichment.jsonl"
    assert res.output_path == enrich_path
    assert enrich_path.is_file()

    enrich_map = load_opennyai_enrichment_map(enrich_path)
    cit_key = normalize_case_match_key(citation="(2017) 10 SCC 1")
    assert cit_key in enrich_map
    entry = enrich_map[cit_key]
    assert "RATIO" in entry["rhetorical_roles"]
    assert "FAC" in entry["rhetorical_roles"]
    assert entry["outcome"] == "Reference answered"

    title_key = normalize_case_match_key(
        title="Justice K.S. Puttaswamy (Retd.) v. Union of India",
        year=2017,
    )
    assert title_key in enrich_map

    # Fixture mode also creates enrichment.jsonl cleanly
    fix_res = fetcher.sync_opennyai_enrichment(tmp_path / "fix", fixture=True)
    assert fix_res.record_count >= 1
    fix_map = load_opennyai_enrichment_map(tmp_path / "fix" / "raw" / "opennyai_legal_nlp" / "enrichment.jsonl")
    assert len(fix_map) >= 1
