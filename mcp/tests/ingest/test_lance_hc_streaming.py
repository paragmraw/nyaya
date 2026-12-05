"""TDD tests for zero-OOM DuckDB streaming HC ingestion and workflow cleanup."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import lancedb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

from nyaya.ingest.builders.parquet_compact import compact_hc_streaming
from nyaya.ingest.cli import main as ingest_cli_main
from nyaya.ingest.loader import load_staged_ingest_bundle


def test_build_lance_streams_staged_hc_without_loading_hc_into_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_dir = tmp_path / "work"
    hc_root = work_dir / "raw" / "indian-high-court-judgments"
    hc_7_26 = hc_root / "metadata" / "parquet" / "year=2024" / "court=7~26" / "bench=principal"
    hc_27_1 = hc_root / "metadata" / "parquet" / "year=2024" / "court=27_1" / "bench=principal"
    hc_mob = hc_root / "metadata" / "parquet_case_details" / "year=2024" / "court=7_26"
    hc_7_26.mkdir(parents=True)
    hc_27_1.mkdir(parents=True)
    hc_mob.mkdir(parents=True)

    # Court 7~26: file 1 with datetime decision_date, file 2 with string DD-MM-YYYY duplicate + distinct row
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "court_code": "7~26",
                    "court": "7_26",
                    "title": "Rohan Sharma v. State NCT of Delhi",
                    "description": "<p>Bail granted under <b>Section 482 BNSS</b>.</p>",
                    "judge": "JUSTICE A. KUMAR",
                    "pdf_link": "orders/DLHC010001112024.pdf",
                    "cnr": "DLHC010001112024",
                    "decision_date": datetime(2024, 5, 14),
                    "disposal_nature": "",
                    "pdf_exists": True,
                    "bench": "principal",
                    "year": 2024,
                },
            ]
        ),
        hc_7_26 / "metadata_dt.parquet",
    )
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "court_code": "7~26",
                    "court": "7_26",
                    "title": "Rohan Sharma v. State NCT of Delhi",
                    "description": "",
                    "judge": "JUSTICE A. KUMAR",
                    "pdf_link": "orders/DLHC010001112024.pdf",
                    "cnr": "DLHC010001112024",
                    "decision_date": "14-05-2024",
                    "disposal_nature": "",
                    "pdf_exists": True,
                    "bench": "principal",
                    "year": 2024,
                },
                {
                    "court_code": "7~26",
                    "court": "7_26",
                    "title": "Meera Nair v. Union of India",
                    "description": "Writ petition challenging tax reassessment notice.",
                    "judge": "JUSTICE B. RAO",
                    "pdf_link": "orders/DLHC010002222024.pdf",
                    "cnr": "DLHC010002222024",
                    "decision_date": "2024-03-10",
                    "disposal_nature": "Allowed",
                    "pdf_exists": True,
                    "bench": "principal",
                    "year": 2024,
                },
            ]
        ),
        hc_7_26 / "metadata.parquet",
    )

    # Court 27_1: 1 judgment row to verify balanced round-robin across courts under cap=2
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "court_code": "27_1",
                    "court": "27_1",
                    "title": "Apex Builders Pvt. Ltd. v. Municipal Corp",
                    "description": "Arbitration interim relief under Section 9.",
                    "judge": "JUSTICE C. DESAI",
                    "pdf_link": "orders/MHHC010003332024.pdf",
                    "cnr": "MHHC010003332024",
                    "decision_date": "2024-06-01",
                    "disposal_nature": "Disposed of",
                    "pdf_exists": True,
                    "bench": "principal",
                    "year": 2024,
                }
            ]
        ),
        hc_27_1 / "metadata.parquet",
    )

    # Mobile case_details parquet backfilling disposal_nature for DLHC010001112024
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "cnr": "dlhc010001112024",
                    "disposal_nature": "Disposed",
                    "filing_date": "2024-01-10",
                }
            ]
        ),
        hc_mob / "case_details.parquet",
    )

    called_kwargs: dict[str, Any] = {}
    orig_loader = load_staged_ingest_bundle

    def _spy_loader(wdir: Path | str, **kwargs: Any) -> Any:
        called_kwargs.update(kwargs)
        return orig_loader(wdir, **kwargs)

    monkeypatch.setattr("nyaya.ingest.cli.load_staged_ingest_bundle", _spy_loader)

    build_dir = tmp_path / "build"
    rc = ingest_cli_main(
        [
            "build-lance",
            "--work-dir",
            str(work_dir),
            "--out",
            str(build_dir / "lancedb"),
            "--hot-hc-limit",
            "2",
        ]
    )
    assert rc == 0
    assert called_kwargs.get("include_hc") is False
    assert called_kwargs.get("include_ddl") is False

    db = lancedb.connect(str(build_dir / "lancedb"))
    tbl = db.open_table("hc_hot_chunks")
    rows = tbl.to_arrow().to_pylist()
    assert len(rows) == 2
    assert {r["court_code"] for r in rows} == {"7_26", "27_1"}

    by_cnr = {r["cnr"]: r for r in rows}
    dl_row = by_cnr["DLHC010001112024"]
    assert dl_row["court_code"] == "7_26"
    assert "<p>" not in dl_row["text"] and "<b>" not in dl_row["text"]
    assert "Bail granted under" in dl_row["text"]
    assert "Section 482 BNSS" in dl_row["text"]
    assert dl_row["disposal_nature"] == "Disposed"


def test_compact_hc_streaming_excludes_parquet_case_details(tmp_path: Path) -> None:
    hc_root = tmp_path / "hc"
    hc_web = hc_root / "metadata" / "parquet" / "year=2024" / "court=7_26"
    hc_mob = hc_root / "metadata" / "parquet_case_details" / "year=2024" / "court=7_26"
    hc_web.mkdir(parents=True)
    hc_mob.mkdir(parents=True)

    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "case_id": "hc:2024:7_26:web1",
                    "court_code": "7_26",
                    "court_name": "High Court of Delhi",
                    "title": "Web Row v. State",
                    "year": 2024,
                }
            ]
        ),
        hc_web / "metadata.parquet",
    )
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "cnr": "DLHC010999992024",
                    "disposal_nature": "Disposed",
                    "filing_date": "2024-02-01",
                }
            ]
        ),
        hc_mob / "case_details.parquet",
    )

    out_dir = tmp_path / "out"
    parts = compact_hc_streaming(hc_root, out_dir)
    assert sum(int(p["rows"]) for p in parts) == 1
    assert not (out_dir / ".duckdb_tmp").exists()


def test_security_and_ingest_workflows_cleaned_up() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    sec_yml = yaml.safe_load(
        (repo_root / ".github" / "workflows" / "security.yml").read_text(encoding="utf-8")
    )
    sec_jobs = sec_yml["jobs"]
    assert "python-audit" in sec_jobs
    assert "chat-audit" not in sec_jobs
    assert "osv-scanner" not in sec_jobs
    assert "trivy" not in sec_jobs
    assert "license-hygiene" in sec_jobs
    assert "npm-audit" in sec_jobs
    assert "gitleaks" in sec_jobs

    py_audit_script = "\n".join(str(s.get("run", "")) for s in sec_jobs["python-audit"]["steps"])
    assert "mcp" in py_audit_script
    assert "chat" not in py_audit_script

    ingest_text = (repo_root / ".github" / "workflows" / "ingest-refresh.yml").read_text(
        encoding="utf-8"
    )
    assert "nyaya-ingest build-lance " in ingest_text
    assert "nyaya-ingest build-parquet " in ingest_text
    assert "nyaya-ingest gate " in ingest_text or "nyaya-ingest gate\n" in ingest_text
    assert "nyaya-ingest build-lance-fts" not in ingest_text
    assert "nyaya-ingest compact-parquet" not in ingest_text
    assert "nyaya-ingest verify-gate" not in ingest_text
