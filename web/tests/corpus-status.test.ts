// Unit tests for Nyaya v2.2 CorpusStatusResponse, CURATED metadata,
// category/commercial-safe filtering, and API client endpoints.
// Run with:  npm test

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { api, formatCompactCount, type CorpusSourceStatus } from "../src/lib/api";
import {
  CURATED_TO_BACKEND_SOURCE_ID,
  formatLiveCoverage,
  indexSourcesByName,
  resolveSourceMetadata,
} from "../src/components/CorpusTable";
import {
  buildStatusPayload,
  fetchLiveCorpusStatus,
  getCorpusStatusUrl,
  hasOfflineFlag,
  isValidCorpusStatusPayload,
  mergeCounts,
} from "../scripts/generate-corpus-stats";
import { BASELINE_COUNTS, CURATED, MCP_TOOLS_FALLBACK, MCP_RESOURCES, MCP_PROMPTS } from "../src/lib/data";
import { API_VERSION } from "../src/lib/site";
import { filterCorpusRows } from "../src/lib/url-query";

const ROOT = join(import.meta.dirname, "..");

const CANONICAL_COUNTS_KEYS = [
  "legislation_jurisdictions",
  "central_acts",
  "state_acts",
  "regulators",
  "tribunals",
  "provisions",
  "articles",
  "schedules",
  "amendments",
  "concordance_mappings",
  "judicial_invalidations",
  "sc_judgments",
  "hc_judgments",
  "tribunal_orders",
  "district_court_records",
  "citation_edges",
  "cad_debates",
  "cause_lists",
  "populated_tribunals",
] as const;

test("corpus-stats.json snapshots match canonical CorpusStatusResponse counts keys", () => {
  for (const rel of ["src/data/corpus-stats.json", "public/corpus-stats.json"]) {
    const raw = JSON.parse(readFileSync(join(ROOT, rel), "utf8")) as {
      service_version?: string;
      counts: Record<string, unknown>;
      licensing?: { code_license?: string; commercial_safe_default?: boolean; nc_datasets?: string[] };
    };
    assert.equal(raw.service_version, API_VERSION, `${rel} must carry service_version=${API_VERSION}`);
    for (const k of CANONICAL_COUNTS_KEYS) {
      assert.equal(typeof raw.counts[k], "number", `${rel} counts.${k} must be a number`);
    }
    assert.equal(raw.licensing?.code_license, "Apache-2.0");
    assert.equal(raw.licensing?.commercial_safe_default, false);
    assert.ok(raw.licensing?.nc_datasets?.includes("ddl_81m"));
    assert.ok(raw.licensing?.nc_datasets?.includes("ildc"));
    assert.ok(!raw.licensing?.nc_datasets?.includes("ddl_district_courts"));
  }
});

test("CURATED rows carry valid categories, SPDX licenses, and commercial_safe flags", () => {
  const validCategories = new Set(["judiciary", "legislation", "regulators", "tribunals"]);
  for (const row of CURATED) {
    assert.ok(validCategories.has(row.category), `invalid category on ${row.name}: ${row.category}`);
    assert.ok(row.license_spdx.length > 0, `missing license_spdx on ${row.name}`);
    assert.equal(typeof row.commercial_safe, "boolean", `missing commercial_safe on ${row.name}`);
  }
  const ddl = CURATED.find((r) => r.short_name === "DDL");
  const ildc = CURATED.find((r) => r.short_name === "ILDC");
  assert.ok(ddl && ddl.commercial_safe === false && ddl.license_spdx === "CC-BY-NC-SA-4.0");
  assert.ok(ildc && ildc.commercial_safe === false && ildc.license_spdx === "CC-BY-NC-4.0");
});

test("filterCorpusRows filters by category and commercial_safe", () => {
  assert.equal(filterCorpusRows(CURATED, "all").length, CURATED.length);
  const safeRows = filterCorpusRows(CURATED, "commercial_safe");
  assert.ok(safeRows.every((r) => r.commercial_safe));
  assert.ok(!safeRows.some((r) => r.short_name === "DDL" || r.short_name === "ILDC"));
  assert.ok(filterCorpusRows(CURATED, "judiciary").every((r) => r.category === "judiciary"));
  assert.ok(filterCorpusRows(CURATED, "legislation").every((r) => r.category === "legislation"));
  assert.ok(filterCorpusRows(CURATED, "regulators").every((r) => r.category === "regulators"));
  assert.ok(filterCorpusRows(CURATED, "tribunals").every((r) => r.category === "tribunals"));
});

test("API client exposes all v2 REST fetchers", () => {
  assert.equal(typeof api.corpusStatus, "function");
  assert.equal(typeof api.acts, "function");
  assert.equal(typeof api.judgments, "function");
  assert.equal(typeof api.analytics, "function");
  assert.equal(typeof api.tools, "function");
  assert.equal(typeof api.healthSummary, "function");
});

test("v2.2 MCP tools, resources, prompts, and baseline counts match backend", () => {
  assert.equal(MCP_TOOLS_FALLBACK.total, 15);
  assert.equal(MCP_TOOLS_FALLBACK.items.length, 15);
  assert.equal(MCP_RESOURCES.length, 9);
  assert.equal(MCP_PROMPTS.length, 4);
  assert.equal(BASELINE_COUNTS.tribunals, 24);
  assert.equal(BASELINE_COUNTS.concordance_mappings, 181);
});

test("formatCompactCount formats large Indian corpus counts legibly", () => {
  assert.equal(formatCompactCount(81_000_000), "81M+");
  assert.equal(formatCompactCount(17_770_000), "17.77M+");
  assert.equal(formatCompactCount(35_000), "35k+");
});

test("backend-shaped SourceStatus items without top-level name normalize safely", () => {
  const scRow = CURATED.find((r) => r.short_name === "SC");
  const ddlRow = CURATED.find((r) => r.short_name === "DDL");
  assert.ok(scRow && ddlRow);

  const backendSources: CorpusSourceStatus[] = [
    {
      source_id: "sc",
      record_count: 35_000,
      year_coverage: "1950-2026",
      text_availability: "indexed_bm25",
      provenance: {
        source_id: "sc",
        source_name: scRow.name,
        source_url: "https://aws.amazon.com/opendata/",
        license_spdx: "CC-BY-4.0",
        commercial_safe: true,
        terms_status: "verified",
        as_of: "2026-11-23",
      },
    },
    {
      source_id: "ddl_district_courts",
      record_count: 81_000_000,
      text_availability: "metadata_only",
      provenance: {
        source_id: "ddl_district_courts",
        source_name: ddlRow.name,
        license_spdx: "CC-BY-NC-SA-4.0",
        commercial_safe: false,
        as_of: "2018-12-31",
      },
    },
    {} as CorpusSourceStatus,
  ];

  const indexed = indexSourcesByName(backendSources);
  const resolvedScSrc = indexed.get(scRow.short_name.toLowerCase());
  const resolvedDdlSrc = indexed.get(ddlRow.name.toLowerCase());
  assert.equal(resolvedScSrc?.source_id, "sc");
  assert.equal(resolvedDdlSrc?.source_id, "ddl_district_courts");

  const scMeta = resolveSourceMetadata(resolvedScSrc, scRow, undefined, "2026-11-24");
  assert.equal(scMeta.license_spdx, "CC-BY-4.0");
  assert.equal(scMeta.commercial_safe, true);
  assert.equal(scMeta.date, "2026-11-23");
  assert.equal(scMeta.coverage, scRow.coverage);

  const ddlMeta = resolveSourceMetadata(resolvedDdlSrc, ddlRow, { short_name: "DDL", as_of: "2019-01-01" });
  assert.equal(ddlMeta.license_spdx, "CC-BY-NC-SA-4.0");
  assert.equal(ddlMeta.commercial_safe, false);
  assert.equal(ddlMeta.date, "2019-01-01");

  assert.equal(indexSourcesByName(undefined).size, 0);
});

test("generate-corpus-stats supports env override, --offline, live as_of sync, and graceful fallback", async () => {
  assert.equal(getCorpusStatusUrl({}), "https://nyaya.parag.tech/api/corpus-status");
  assert.equal(
    getCorpusStatusUrl({ NYAYA_CORPUS_STATUS_URL: "  https://example.test/status  " }),
    "https://example.test/status",
  );
  assert.equal(hasOfflineFlag(["--offline"]), true);
  assert.equal(hasOfflineFlag(["--from-manifest", "foo.json"]), false);

  assert.equal(isValidCorpusStatusPayload({ counts: { sc_judgments: 48147 } }), true);
  assert.equal(isValidCorpusStatusPayload({ counts: {} }), false);
  assert.equal(isValidCorpusStatusPayload({ counts: { sc_judgments: "bad" } }), false);
  assert.equal(isValidCorpusStatusPayload(null), false);

  const merged = mergeCounts(BASELINE_COUNTS, {
    sc_judgments: 48147,
    provisions: 40582,
    articles: 507,
    hc_judgments: -1 as unknown as number,
    tribunal_orders: "nope" as unknown as number,
  });
  assert.equal(merged.sc_judgments, 48147);
  assert.equal(merged.provisions, 40582);
  assert.equal(merged.articles, 507);
  assert.equal(merged.hc_judgments, BASELINE_COUNTS.hc_judgments);
  assert.equal(merged.tribunal_orders, BASELINE_COUNTS.tribunal_orders);

  const built = buildStatusPayload(
    {
      as_of: "2026-12-01",
      counts: { ...BASELINE_COUNTS, sc_judgments: 48147, provisions: 40582, articles: 507 },
    },
    "live",
  );
  assert.equal(built.payload.as_of, "2026-12-01");
  assert.equal(built.payload.counts.sc_judgments, 48147);
  assert.ok(Array.isArray(built.payload.acts) && built.payload.acts.length === CURATED.length);

  // Mock fetchImpl: 200 valid, 500 error, invalid JSON, network rejection
  const origWarn = console.warn;
  console.warn = () => {};
  try {
    const okPayload = await fetchLiveCorpusStatus("https://example.test/ok", async () =>
      new Response(JSON.stringify({ as_of: "2026-12-19", counts: { sc_judgments: 48147 } }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    assert.equal(okPayload?.as_of, "2026-12-19");
    assert.equal(okPayload?.counts?.sc_judgments, 48147);

    const errStatus = await fetchLiveCorpusStatus("https://example.test/500", async () =>
      new Response("boom", { status: 500 }),
    );
    assert.equal(errStatus, null);

    const badJson = await fetchLiveCorpusStatus("https://example.test/badjson", async () =>
      new Response("{not-json", { status: 200 }),
    );
    assert.equal(badJson, null);

    const netErr = await fetchLiveCorpusStatus("https://example.test/down", async () => {
      throw new TypeError("fetch failed");
    });
    assert.equal(netErr, null);
  } finally {
    console.warn = origWarn;
  }
});

test("formatLiveCoverage substitutes live counts and maps backend source IDs", () => {
  const scRow = CURATED.find((r) => r.short_name === "SC");
  const hcRow = CURATED.find((r) => r.short_name === "HC");
  const tribRow = CURATED.find((r) => r.short_name === "Tribunals");
  assert.ok(scRow && hcRow && tribRow);
  assert.equal(CURATED_TO_BACKEND_SOURCE_ID.SC, "dattam_sc_judgments");
  assert.equal(CURATED_TO_BACKEND_SOURCE_ID.Tribunals, "vaquill_tribunals");

  const liveCounts = {
    ...BASELINE_COUNTS,
    sc_judgments: 48_147,
    hc_judgments: 20_910_204,
    tribunal_orders: 813_215,
    populated_tribunals: 15,
    tribunals: 24,
  };
  assert.ok(formatLiveCoverage(scRow, liveCounts).includes("48,147"));
  assert.ok(formatLiveCoverage(hcRow, liveCounts).includes("2,09,10,204"));
  assert.ok(formatLiveCoverage(tribRow, liveCounts).includes("8,13,215"));
  assert.ok(formatLiveCoverage(tribRow, liveCounts).includes("15 populated forums"));
});
