// Frontend-to-backend JSON Schema contract tests.
// Verifies web/tests/contracts/api-schemas.json against all types and
// fallbacks in web/src/lib/api.ts and web/src/lib/data.ts.
// Run with:  npx tsx --test tests/api-contract.test.ts

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import type {
  ActsResponse,
  ActSummary,
  AnalyticsResponse,
  AnalyticsRow,
  BriefAuditFinding,
  BriefAuditResponse,
  CorpusCounts,
  CorpusStatusResponse,
  JudgmentsResponse,
  JudgmentSummary,
  McpCallResponse,
  PreviewHealthResponse,
  ToolInfo,
  ToolsResponse,
} from "../src/lib/api";
import { BASELINE_COUNTS, MCP_TOOLS_FALLBACK } from "../src/lib/data";

type JsonSchemaNode = {
  type?: string;
  format?: string;
  $ref?: string;
  anyOf?: JsonSchemaNode[];
  items?: JsonSchemaNode;
  properties?: Record<string, JsonSchemaNode>;
  $defs?: Record<string, JsonSchemaNode>;
  required?: string[];
  enum?: unknown[];
};

type ExportedSchemasFile = {
  schema_version: string;
  api_version: string;
  endpoints: Record<string, string>;
  schemas: Record<string, JsonSchemaNode>;
};

const CONTRACT_PATH = join(import.meta.dirname, "contracts", "api-schemas.json");
const CONTRACT = JSON.parse(readFileSync(CONTRACT_PATH, "utf8")) as ExportedSchemasFile;

function resolveNode(root: JsonSchemaNode, node: JsonSchemaNode): JsonSchemaNode {
  if (node.$ref) {
    const prefix = "#/$defs/";
    assert.ok(node.$ref.startsWith(prefix), `Unsupported $ref format: ${node.$ref}`);
    const defName = node.$ref.slice(prefix.length);
    const target = root.$defs?.[defName];
    assert.ok(target, `Missing $defs.${defName} in ${root.properties ? "schema" : "root"}`);
    return target;
  }
  return node;
}

function collectJsonTypes(root: JsonSchemaNode, node: JsonSchemaNode): Set<string> {
  const resolved = resolveNode(root, node);
  const out = new Set<string>();
  if (resolved.type) {
    out.add(resolved.type);
  }
  if (Array.isArray(resolved.anyOf)) {
    for (const branch of resolved.anyOf) {
      for (const t of collectJsonTypes(root, branch)) {
        out.add(t);
      }
    }
  }
  return out;
}

type ExpectedFieldKind = "string" | "number" | "boolean" | "array" | "object" | "any";

function assertProperty(
  root: JsonSchemaNode,
  container: JsonSchemaNode,
  field: string,
  expectedKind: ExpectedFieldKind,
  opts?: { nullable?: boolean },
): JsonSchemaNode {
  const props = container.properties;
  assert.ok(props, "Schema container has no properties");
  const prop = props[field];
  assert.ok(prop, `Missing expected field '${field}' in schema`);

  const types = collectJsonTypes(root, prop);
  if (expectedKind === "string") {
    assert.ok(types.has("string"), `Field '${field}' must allow string, got ${[...types].join(", ")}`);
  } else if (expectedKind === "number") {
    assert.ok(
      types.has("number") || types.has("integer"),
      `Field '${field}' must allow number/integer, got ${[...types].join(", ")}`,
    );
  } else if (expectedKind === "boolean") {
    assert.ok(types.has("boolean"), `Field '${field}' must allow boolean, got ${[...types].join(", ")}`);
  } else if (expectedKind === "array") {
    assert.ok(types.has("array"), `Field '${field}' must allow array, got ${[...types].join(", ")}`);
  } else if (expectedKind === "object") {
    assert.ok(types.has("object"), `Field '${field}' must allow object, got ${[...types].join(", ")}`);
  }

  if (opts?.nullable) {
    assert.ok(types.has("null"), `Field '${field}' must allow null, got ${[...types].join(", ")}`);
  }

  return resolveNonNullBranch(root, prop);
}

function resolveNonNullBranch(root: JsonSchemaNode, node: JsonSchemaNode): JsonSchemaNode {
  const resolved = resolveNode(root, node);
  if (Array.isArray(resolved.anyOf)) {
    const nonNull = resolved.anyOf.find((b) => resolveNode(root, b).type !== "null");
    if (nonNull) return resolveNode(root, nonNull);
  }
  return resolved;
}

function assertObjectFields<T extends Record<string, unknown>>(
  root: JsonSchemaNode,
  container: JsonSchemaNode,
  spec: Record<keyof T & string, [ExpectedFieldKind, boolean?]>,
): void {
  for (const [field, [kind, nullable]] of Object.entries(spec) as Array<
    [string, [ExpectedFieldKind, boolean?]]
  >) {
    assertProperty(root, container, field, kind, { nullable });
  }
}

test("api-schemas.json includes all 9 expected backend response schemas", () => {
  const expectedModels = [
    "HealthResponse",
    "CorpusStatusApiResponse",
    "ToolsApiResponse",
    "ActsApiResponse",
    "JudgmentsApiResponse",
    "AnalyticsApiResponse",
    "McpCallApiResponse",
    "BriefAuditApiResponse",
    "PreviewHealthResponse",
  ];
  assert.equal(CONTRACT.schema_version, "1.0");
  assert.ok(CONTRACT.api_version);
  for (const name of expectedModels) {
    assert.ok(CONTRACT.schemas[name], `Missing exported schema: ${name}`);
    assert.ok(CONTRACT.endpoints[name], `Missing endpoint mapping: ${name}`);
  }
});

test("CorpusStatusResponse and CorpusCounts match CorpusStatusApiResponse schema and BASELINE_COUNTS", () => {
  const root = CONTRACT.schemas.CorpusStatusApiResponse;
  assertObjectFields<CorpusStatusResponse>(root, root, {
    version: ["string"],
    service_version: ["string"],
    retrieval_mode: ["string"],
    commercial_safe_locked: ["boolean"],
    as_of: ["string", true],
    tiers: ["object"],
    counts: ["object"],
    licensing: ["object"],
    sources: ["array"],
  });

  const countsSchema = assertProperty(root, root, "counts", "object");
  const countSpec: Record<keyof CorpusCounts, ["number"]> = {
    legislation_jurisdictions: ["number"],
    central_acts: ["number"],
    state_acts: ["number"],
    regulators: ["number"],
    tribunals: ["number"],
    provisions: ["number"],
    articles: ["number"],
    schedules: ["number"],
    amendments: ["number"],
    concordance_mappings: ["number"],
    judicial_invalidations: ["number"],
    sc_judgments: ["number"],
    hc_judgments: ["number"],
    tribunal_orders: ["number"],
    district_court_records: ["number"],
    citation_edges: ["number"],
    cad_debates: ["number"],
    cause_lists: ["number"],
    populated_tribunals: ["number"],
  };
  assertObjectFields<CorpusCounts>(root, countsSchema, countSpec);

  for (const key of Object.keys(BASELINE_COUNTS)) {
    assertProperty(root, countsSchema, key, "number");
  }

  const sourcesArr = assertProperty(root, root, "sources", "array");
  assert.ok(sourcesArr.items, "sources.items must be defined");
  const sourceItem = resolveNode(root, sourcesArr.items);
  assertProperty(root, sourceItem, "source_id", "string");
  assertProperty(root, sourceItem, "record_count", "number");
  assertProperty(root, sourceItem, "year_coverage", "string", { nullable: true });
  assertProperty(root, sourceItem, "text_availability", "string");
  const prov = assertProperty(root, sourceItem, "provenance", "object");
  assertProperty(root, prov, "source_id", "string");
  assertProperty(root, prov, "source_name", "string");
  assertProperty(root, prov, "source_url", "string");
  assertProperty(root, prov, "license_spdx", "string");
  assertProperty(root, prov, "commercial_safe", "boolean");
  assertProperty(root, prov, "terms_status", "string");
  assertProperty(root, prov, "as_of", "string");
});

test("HealthResponse schema exposes status, service, version, backends, and CorpusCounts", () => {
  const root = CONTRACT.schemas.HealthResponse;
  assertProperty(root, root, "status", "string");
  assertProperty(root, root, "service", "string");
  assertProperty(root, root, "version", "string");
  assertProperty(root, root, "backends", "object");
  const counts = assertProperty(root, root, "counts", "object");
  for (const key of Object.keys(BASELINE_COUNTS)) {
    assertProperty(root, counts, key, "number");
  }
});

test("ToolsResponse and MCP_TOOLS_FALLBACK match ToolsApiResponse schema", () => {
  const root = CONTRACT.schemas.ToolsApiResponse;
  assertObjectFields<ToolsResponse>(root, root, {
    items: ["array"],
    total: ["number"],
    resources_count: ["number"],
    prompts_count: ["number"],
  });

  const itemsArr = assertProperty(root, root, "items", "array");
  assert.ok(itemsArr.items);
  const toolItem = resolveNode(root, itemsArr.items);
  assertObjectFields<ToolInfo>(root, toolItem, {
    name: ["string"],
    description: ["string"],
    open_world: ["boolean"],
    category: ["string"],
    input_schema: ["object"],
  });

  // Verify every field in MCP_TOOLS_FALLBACK exists in the schema
  assert.equal(MCP_TOOLS_FALLBACK.total, 15);
  for (const topKey of Object.keys(MCP_TOOLS_FALLBACK)) {
    assert.ok(root.properties?.[topKey], `MCP_TOOLS_FALLBACK.${topKey} missing in ToolsApiResponse`);
  }
  for (const fallbackTool of MCP_TOOLS_FALLBACK.items) {
    for (const field of Object.keys(fallbackTool)) {
      assert.ok(
        toolItem.properties?.[field],
        `MCP_TOOLS_FALLBACK item field '${field}' missing in ToolInfoApi`,
      );
    }
  }
});

test("PreviewHealthResponse matches PreviewHealthResponse schema", () => {
  const root = CONTRACT.schemas.PreviewHealthResponse;
  assertObjectFields<PreviewHealthResponse>(root, root, {
    status: ["string"],
    ai_enabled: ["boolean"],
    model: ["string"],
    provider_base_url: ["string"],
    is_nvidia: ["boolean"],
    is_nvidia_provider: ["boolean"],
    tools_loaded: ["number"],
    reason: ["string", true],
  });
});

test("McpCallResponse matches McpCallApiResponse schema", () => {
  const root = CONTRACT.schemas.McpCallApiResponse;
  assertObjectFields<McpCallResponse>(root, root, {
    tool: ["string"],
    is_error: ["boolean"],
    duration_ms: ["number"],
    summary: ["string"],
    result: ["any"],
    truncated: ["boolean"],
    jsonrpc_request: ["object"],
    jsonrpc_response: ["object"],
  });
});

test("BriefAuditResponse and BriefAuditFinding match BriefAuditApiResponse schema", () => {
  const root = CONTRACT.schemas.BriefAuditApiResponse;
  assertObjectFields<BriefAuditResponse>(root, root, {
    checked_as_of: ["string"],
    precedent_status: ["string"],
    summary: ["object"],
    findings: ["array"],
    duration_ms: ["number"],
    truncated: ["boolean"],
    jsonrpc_request: ["object"],
    jsonrpc_response: ["object"],
  });

  const findingsArr = assertProperty(root, root, "findings", "array");
  assert.ok(findingsArr.items);
  const findingSchema = resolveNode(root, findingsArr.items);
  assertObjectFields<BriefAuditFinding>(root, findingSchema, {
    raw_citation: ["string"],
    span: ["array", true],
    parsed: ["object", true],
    status: ["string"],
    canonical_record: ["object", true],
    validity: ["object", true],
    cited_by_count: ["number", true],
    cited_by_larger_bench_count: ["number", true],
    matched_para_num: ["number", true],
    matched_excerpt: ["string", true],
    candidates: ["array"],
    coverage_note: ["string"],
    provenance: ["object", true],
  });

  const validitySchema = assertProperty(root, findingSchema, "validity", "object", { nullable: true });
  assertProperty(root, validitySchema, "status", "string");
  assertProperty(root, validitySchema, "commencement_date", "string", { nullable: true });
  assertProperty(root, validitySchema, "repeal_date", "string", { nullable: true });
  assertProperty(root, validitySchema, "replaced_by", "array");
  assertProperty(root, validitySchema, "invalidating_judgment", "object", { nullable: true });
  assertProperty(root, validitySchema, "transitional_note", "string", { nullable: true });

  const provSchema = assertProperty(root, findingSchema, "provenance", "object", { nullable: true });
  assertProperty(root, provSchema, "source_id", "string");
  assertProperty(root, provSchema, "source_name", "string");
  assertProperty(root, provSchema, "source_url", "string");
  assertProperty(root, provSchema, "license_spdx", "string");
  assertProperty(root, provSchema, "commercial_safe", "boolean");
});

test("ActsResponse and ActSummary match ActsApiResponse schema", () => {
  const root = CONTRACT.schemas.ActsApiResponse;
  assertObjectFields<ActsResponse>(root, root, {
    items: ["array"],
    total: ["number"],
    limit: ["number"],
    offset: ["number"],
  });

  const itemsArr = assertProperty(root, root, "items", "array");
  assert.ok(itemsArr.items);
  const actSchema = resolveNode(root, itemsArr.items);
  assertObjectFields<ActSummary>(root, actSchema, {
    short_name: ["string"],
    full_name: ["string"],
    jurisdiction: ["string"],
    year: ["number", true],
    category: ["string"],
    kind: ["string"],
    status: ["string"],
    provision_count: ["number"],
    source: ["string"],
    license_spdx: ["string"],
    commercial_safe: ["boolean"],
    as_of: ["string", true],
  });
});

test("JudgmentsResponse and JudgmentSummary match JudgmentsApiResponse schema", () => {
  const root = CONTRACT.schemas.JudgmentsApiResponse;
  assertObjectFields<JudgmentsResponse>(root, root, {
    items: ["array"],
    total: ["number"],
    total_is_estimate: ["boolean"],
    limit: ["number"],
    offset: ["number"],
  });

  const itemsArr = assertProperty(root, root, "items", "array");
  assert.ok(itemsArr.items);
  const judgmentSchema = resolveNode(root, itemsArr.items);
  assertObjectFields<JudgmentSummary>(root, judgmentSchema, {
    case_id: ["string"],
    cnr: ["string", true],
    neutral_citation: ["string", true],
    reporter_citations: ["array"],
    title: ["string"],
    court: ["string"],
    court_tier: ["string"],
    decision_date: ["string", true],
    bench_strength: ["number", true],
    disposal_nature: ["string", true],
    text_availability: ["string"],
    license_spdx: ["string"],
    commercial_safe: ["boolean"],
  });
});

test("AnalyticsResponse and AnalyticsRow match AnalyticsApiResponse schema", () => {
  const root = CONTRACT.schemas.AnalyticsApiResponse;
  assertObjectFields<AnalyticsResponse>(root, root, {
    dataset: ["string"],
    group_by: ["string"],
    rows: ["array"],
    total_cases: ["number"],
    as_of: ["string", true],
    commercial_safe: ["boolean"],
    license_spdx: ["string"],
  });

  const rowsArr = assertProperty(root, root, "rows", "array");
  assert.ok(rowsArr.items);
  const rowSchema = resolveNode(root, rowsArr.items);
  assertObjectFields<AnalyticsRow>(root, rowSchema, {
    key: ["string"],
    count: ["number"],
    share_pct: ["number"],
  });
});
