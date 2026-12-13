"""Canonical Pydantic v2 HTTP/REST response schemas and JSON Schema exporter."""

from __future__ import annotations

from datetime import date as Date
from typing import Any, Literal

from pydantic import BaseModel, Field

from . import __version__
from .models import (
    ActInfo,
    AnalyticsBucket,
    CitationAuditResponse,
    CorpusCounts,
    CorpusStatusResponse,
    JudgmentCard,
)
from .preview.config import PreviewHealthResponse

__all__ = [
    "API_RESPONSE_MODELS",
    "ActItemApi",
    "ActsApiResponse",
    "AnalyticsApiResponse",
    "AnalyticsRowApi",
    "BriefAuditApiResponse",
    "CorpusStatusApiResponse",
    "HealthResponse",
    "JudgmentItemApi",
    "JudgmentsApiResponse",
    "McpCallApiResponse",
    "PreviewHealthResponse",
    "ToolInfoApi",
    "ToolsApiResponse",
    "export_all_schemas",
]


class HealthResponse(BaseModel):
    """Response payload for ``GET /health``."""

    status: Literal["healthy", "degraded"]
    service: str = "nyaya"
    version: str = __version__
    backends: dict[str, str] = Field(default_factory=dict)
    counts: CorpusCounts = Field(default_factory=CorpusCounts)


class CorpusStatusApiResponse(CorpusStatusResponse):
    """Response payload for ``GET /api/corpus-status`` (and ``/api/corpus-stats``)."""

    version: str = __version__


class ToolInfoApi(BaseModel):
    """Single MCP tool metadata item returned by ``GET /api/tools``."""

    name: str
    description: str
    open_world: bool = False
    category: str = "meta"
    input_schema: dict[str, Any] = Field(default_factory=dict)


class ToolsApiResponse(BaseModel):
    """Response payload for ``GET /api/tools``."""

    items: list[ToolInfoApi] = Field(default_factory=list)
    total: int
    resources_count: int
    prompts_count: int


class ActItemApi(ActInfo):
    """Act item serialized by ``GET /api/acts`` (``ActInfo`` plus flattened provenance)."""

    kind: str
    source: str
    license_spdx: str
    commercial_safe: bool
    as_of: Date | None = None


class ActsApiResponse(BaseModel):
    """Response payload for ``GET /api/acts``."""

    items: list[ActItemApi] = Field(default_factory=list)
    total: int
    limit: int
    offset: int


class JudgmentItemApi(JudgmentCard):
    """Judgment item serialized by ``GET /api/judgments`` (``JudgmentCard`` plus flattened license)."""

    license_spdx: str
    commercial_safe: bool


class JudgmentsApiResponse(BaseModel):
    """Response payload for ``GET /api/judgments``."""

    items: list[JudgmentItemApi] = Field(default_factory=list)
    total: int
    total_is_estimate: bool = False
    limit: int
    offset: int


class AnalyticsRowApi(BaseModel):
    """Compact row item returned in ``GET /api/analytics`` ``rows``."""

    key: str
    count: int
    share_pct: float


class AnalyticsApiResponse(BaseModel):
    """Response payload for ``GET /api/analytics``."""

    dataset: str
    group_by: str
    rows: list[AnalyticsRowApi] = Field(default_factory=list)
    buckets: list[AnalyticsBucket] = Field(default_factory=list)
    total_cases: int
    total_matched: int
    completeness_caveat: str = ""
    as_of: Date | None = None
    commercial_safe: bool
    license_spdx: str


class McpCallApiResponse(BaseModel):
    """Response payload for ``POST /api/mcp-preview/call``."""

    tool: str
    is_error: bool
    duration_ms: float
    summary: str
    result: Any = None
    jsonrpc_request: dict[str, Any] = Field(default_factory=dict)
    jsonrpc_response: dict[str, Any] = Field(default_factory=dict)
    truncated: bool = False


class BriefAuditApiResponse(CitationAuditResponse):
    """Response payload for ``POST /api/audit-brief``."""

    duration_ms: float
    jsonrpc_request: dict[str, Any] = Field(default_factory=dict)
    jsonrpc_response: dict[str, Any] = Field(default_factory=dict)
    truncated: bool = False


API_RESPONSE_MODELS: dict[str, type[BaseModel]] = {
    "HealthResponse": HealthResponse,
    "CorpusStatusApiResponse": CorpusStatusApiResponse,
    "ToolsApiResponse": ToolsApiResponse,
    "ActsApiResponse": ActsApiResponse,
    "JudgmentsApiResponse": JudgmentsApiResponse,
    "AnalyticsApiResponse": AnalyticsApiResponse,
    "McpCallApiResponse": McpCallApiResponse,
    "BriefAuditApiResponse": BriefAuditApiResponse,
    "PreviewHealthResponse": PreviewHealthResponse,
}

_ENDPOINT_MAP: dict[str, str] = {
    "HealthResponse": "GET /health",
    "CorpusStatusApiResponse": "GET /api/corpus-status",
    "ToolsApiResponse": "GET /api/tools",
    "ActsApiResponse": "GET /api/acts",
    "JudgmentsApiResponse": "GET /api/judgments",
    "AnalyticsApiResponse": "GET /api/analytics",
    "McpCallApiResponse": "POST /api/mcp-preview/call",
    "BriefAuditApiResponse": "POST /api/audit-brief",
    "PreviewHealthResponse": "GET /preview/health",
}


def export_all_schemas() -> dict[str, Any]:
    """Return deterministic JSON Schemas for all Nyaya HTTP/REST response models."""
    return {
        "schema_version": "1.0",
        "api_version": __version__,
        "endpoints": dict(sorted(_ENDPOINT_MAP.items())),
        "schemas": {
            name: model.model_json_schema(mode="serialization")
            for name, model in sorted(API_RESPONSE_MODELS.items())
        },
    }
