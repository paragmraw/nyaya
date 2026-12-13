"""Backend-to-frontend schema contract tests for Nyaya HTTP/REST endpoints."""

from __future__ import annotations

import json
from datetime import date as Date
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from nyaya import storage
from nyaya.api_schemas import (
    API_RESPONSE_MODELS,
    ActsApiResponse,
    AnalyticsApiResponse,
    BriefAuditApiResponse,
    CorpusStatusApiResponse,
    HealthResponse,
    JudgmentsApiResponse,
    McpCallApiResponse,
    PreviewHealthResponse,
    ToolsApiResponse,
    export_all_schemas,
)
from nyaya.config import get_settings
from nyaya.models import AnalyticsBucket, AnalyticsResult, AnalyticsTier, SourceProvenance
from nyaya.preview.config import reset_preview_settings_cache
from nyaya.server import create_http_app
from nyaya.storage.memory_backend import InMemoryCorpusBackend
from scripts.export_schemas import DEFAULT_TARGET, render_schemas_json
from scripts.export_schemas import main as export_schemas_main

pytestmark = pytest.mark.integration

_CONTRACTS_JSON = Path(__file__).resolve().parents[2] / "web" / "tests" / "contracts" / "api-schemas.json"


def _make_app():
    backend = InMemoryCorpusBackend.from_sample_data()
    storage.set_backend(backend)
    return create_http_app(backend=backend)


class _StubAnalytics:
    """Deterministic analytics engine returning populated buckets for contract tests."""

    def aggregate(
        self,
        dataset: AnalyticsTier,
        group_by: str,
        *,
        filters: dict,
        top_n: int = 25,
        sample_cases: int = 0,
        commercial_safe_only: bool | None = None,
    ) -> AnalyticsResult:
        del filters, top_n, sample_cases, commercial_safe_only
        return AnalyticsResult(
            dataset=dataset,
            group_by=group_by,
            total_matched=12,
            buckets=[AnalyticsBucket(key="2024", count=12, share_pct=100.0)],
            completeness_caveat="In-memory contract stub",
            provenances=[
                SourceProvenance(
                    source_id="memory-analytics",
                    source_name="Memory Analytics",
                    source_url="https://example.invalid/analytics",
                    license_spdx="CC-BY-4.0",
                    commercial_safe=True,
                    terms_status="cleared",
                    as_of=Date(2026, 11, 22),
                )
            ],
        )

    def close(self) -> None:
        return None


def test_live_http_endpoints_validate_against_api_schemas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise all 9 HTTP endpoints with InMemoryCorpusBackend and validate against Pydantic models."""
    monkeypatch.setenv("NYAYA_DATA_DIR", str(tmp_path / "empty_data"))
    monkeypatch.setenv("NYAYA_CACHE_DIR", str(tmp_path / "empty_cache"))
    monkeypatch.setenv("NYAYA_OFFLINE_ONLY", "1")
    monkeypatch.delenv("NYAYA_BUCKET_ENDPOINT", raising=False)
    monkeypatch.delenv("NYAYA_BUCKET_NAME", raising=False)
    for k in ("NYAYA_PREVIEW_API_KEY", "NVIDIA_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    get_settings.cache_clear()
    reset_preview_settings_cache()

    app = _make_app()
    try:
        with TestClient(app) as client:
            r_health = client.get("/health")
            assert r_health.status_code == 200
            health = HealthResponse.model_validate(r_health.json())
            assert health.status in {"healthy", "degraded"}
            assert health.counts.central_acts == 2

            r_cs = client.get("/api/corpus-status")
            assert r_cs.status_code == 200
            corpus_status = CorpusStatusApiResponse.model_validate(r_cs.json())
            assert corpus_status.counts.provisions == 2

            r_tools = client.get("/api/tools")
            assert r_tools.status_code == 200
            tools = ToolsApiResponse.model_validate(r_tools.json())
            assert tools.total == 15
            assert tools.resources_count == 9
            assert tools.prompts_count == 4

            r_acts = client.get("/api/acts")
            assert r_acts.status_code == 200
            acts = ActsApiResponse.model_validate(r_acts.json())
            assert acts.total == 2
            assert {a.short_name for a in acts.items} == {"IPC", "BNS"}

            r_judgments = client.get("/api/judgments")
            assert r_judgments.status_code == 200
            judgments = JudgmentsApiResponse.model_validate(r_judgments.json())
            assert judgments.total == 1
            assert judgments.items[0].case_id == "sc:1973:kesavananda"

            # Empty-manifest fallback analytics path
            r_analytics_empty = client.get("/api/analytics?dataset=hc&group_by=year")
            assert r_analytics_empty.status_code == 200
            analytics_empty = AnalyticsApiResponse.model_validate(r_analytics_empty.json())
            assert analytics_empty.total_cases == 0

            # Populated analytics path
            storage.set_analytics(_StubAnalytics())
            r_analytics = client.get("/api/analytics?dataset=hc&group_by=year")
            assert r_analytics.status_code == 200
            analytics = AnalyticsApiResponse.model_validate(r_analytics.json())
            assert analytics.total_cases == 12
            assert len(analytics.rows) == 1
            assert analytics.rows[0].key == "2024"

            r_call = client.post(
                "/api/mcp-preview/call",
                json={"tool": "get_provision", "arguments": {"act": "IPC", "ref": "302"}},
            )
            assert r_call.status_code == 200
            mcp_call = McpCallApiResponse.model_validate(r_call.json())
            assert mcp_call.tool == "get_provision"
            assert mcp_call.is_error is False

            r_audit = client.post(
                "/api/audit-brief",
                json={
                    "text": "Relies on IPC s. 302 and AIR 1973 SC 1461.",
                    "verify_quotes": [{"citation": "IPC s. 302", "quote": "Whoever commits murder"}],
                    "check_date": "2026-12-01",
                },
            )
            assert r_audit.status_code == 200
            audit = BriefAuditApiResponse.model_validate(r_audit.json())
            assert len(audit.findings) >= 2
            assert audit.duration_ms >= 0.0

            r_prev = client.get("/preview/health")
            assert r_prev.status_code == 200
            preview_health = PreviewHealthResponse.model_validate(r_prev.json())
            assert preview_health.tools_loaded == 15
    finally:
        storage.close_all()
        get_settings.cache_clear()
        reset_preview_settings_cache()


def test_exported_api_schemas_match_committed_contract_file(tmp_path: Path) -> None:
    """Assert web/tests/contracts/api-schemas.json matches export_all_schemas() exactly."""
    assert _CONTRACTS_JSON == DEFAULT_TARGET
    assert _CONTRACTS_JSON.is_file(), f"Missing exported contract file: {_CONTRACTS_JSON}"

    on_disk_text = _CONTRACTS_JSON.read_text(encoding="utf-8")
    on_disk_data = json.loads(on_disk_text)
    generated = export_all_schemas()

    assert on_disk_data == generated
    assert on_disk_text == render_schemas_json()
    assert set(on_disk_data["schemas"].keys()) == set(API_RESPONSE_MODELS.keys())
    assert export_schemas_main(["--check"]) == 0

    # Verify --check catches drift and --write restores it in a temp copy
    drifted = tmp_path / "api-schemas.json"
    drifted.write_text('{"schemas": {}}\n', encoding="utf-8")
    assert export_schemas_main(["--check", "--target", str(drifted)]) == 1
    assert export_schemas_main(["--write", "--target", str(drifted)]) == 0
    assert export_schemas_main(["--check", "--target", str(drifted)]) == 0
