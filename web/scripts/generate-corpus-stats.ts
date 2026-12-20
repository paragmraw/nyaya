#!/usr/bin/env node
// Build-time script to generate corpus-stats.json (Nyaya v2.2 CorpusStatusResponse).
//
// Run via:  npm run generate:corpus-stats  (also runs as part of `npm run build`)
// Optional:
//   tsx scripts/generate-corpus-stats.ts --from-manifest path/to/corpus-status.json
//   tsx scripts/generate-corpus-stats.ts --offline
//   NYAYA_CORPUS_STATUS_URL=https://... tsx scripts/generate-corpus-stats.ts
//
// Fetches live /api/corpus-status by default (falling back gracefully to
// BASELINE_COUNTS on network failure, non-200, or invalid JSON so offline
// builds and CI never break). Emits the static JSON snapshot that
// useCorpusStatus() (src/lib/swr.ts) uses as fallbackData and that /,
// /corpus/, /architecture/, and /faq/ render at build time.

import { existsSync, mkdirSync, readFileSync, writeFileSync } from "fs";
import { join } from "path";
import { BASELINE_COUNTS, CURATED } from "../src/lib/data";
import type { CorpusCounts, CorpusStatusResponse } from "../src/lib/api";
import { API_VERSION } from "../src/lib/site";

const DEFAULT_CORPUS_STATUS_URL = "https://nyaya.parag.tech/api/corpus-status";
const FETCH_TIMEOUT_MS = 10_000;
const SRC_DATA_DIR = join(process.cwd(), "src", "data");
const PUBLIC_DIR = join(process.cwd(), "public");

export type SnapshotOrigin = "manifest" | "live" | "offline" | "fallback";

export function getCorpusStatusUrl(env: Record<string, string | undefined> = process.env): string {
  const raw = env.NYAYA_CORPUS_STATUS_URL?.trim();
  return raw && raw.length > 0 ? raw : DEFAULT_CORPUS_STATUS_URL;
}

export function hasOfflineFlag(argv: string[]): boolean {
  return argv.includes("--offline");
}

function parseManifestArg(argv: string[]): Partial<CorpusStatusResponse> | null {
  const idx = argv.indexOf("--from-manifest");
  if (idx === -1 || !argv[idx + 1]) return null;
  const target = argv[idx + 1];
  if (!existsSync(target)) {
    console.warn(`--from-manifest path not found (${target}); using curated defaults.`);
    return null;
  }
  try {
    return JSON.parse(readFileSync(target, "utf8")) as Partial<CorpusStatusResponse>;
  } catch (err) {
    console.warn(`Failed to parse ${target}; using curated defaults:`, err);
    return null;
  }
}

export function isValidCorpusStatusPayload(value: unknown): value is Partial<CorpusStatusResponse> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const counts = (value as { counts?: unknown }).counts;
  if (!counts || typeof counts !== "object" || Array.isArray(counts)) return false;
  const numericValues = Object.values(counts as Record<string, unknown>);
  return numericValues.length > 0 && numericValues.some((v) => typeof v === "number" && Number.isFinite(v));
}

export function mergeCounts(
  base: CorpusCounts,
  incoming?: Partial<Record<keyof CorpusCounts, unknown>> | null,
): CorpusCounts {
  const merged: CorpusCounts = { ...base };
  if (!incoming || typeof incoming !== "object") return merged;
  for (const key of Object.keys(base) as (keyof CorpusCounts)[]) {
    const val = incoming[key];
    if (typeof val === "number" && Number.isFinite(val) && val >= 0) {
      merged[key] = val;
    }
  }
  return merged;
}

export async function fetchLiveCorpusStatus(
  url: string,
  fetchImpl: typeof fetch = fetch,
  timeoutMs: number = FETCH_TIMEOUT_MS,
): Promise<Partial<CorpusStatusResponse> | null> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetchImpl(url, {
      headers: { Accept: "application/json" },
      signal: controller.signal,
    });
    if (!res.ok) {
      console.warn(`Live corpus-status fetch returned HTTP ${res.status} from ${url}; falling back to BASELINE_COUNTS.`);
      return null;
    }
    let data: unknown;
    try {
      data = await res.json();
    } catch (err) {
      console.warn(`Live corpus-status response from ${url} was invalid JSON; falling back to BASELINE_COUNTS:`, err);
      return null;
    }
    if (!isValidCorpusStatusPayload(data)) {
      console.warn(`Live corpus-status response from ${url} missing valid counts object; falling back to BASELINE_COUNTS.`);
      return null;
    }
    return data;
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    console.warn(`Live corpus-status fetch failed (${url}): ${msg}; falling back to BASELINE_COUNTS.`);
    return null;
  } finally {
    clearTimeout(timer);
  }
}

export function buildStatusPayload(
  override: Partial<CorpusStatusResponse> | null,
  origin: SnapshotOrigin,
) {
  const counts = mergeCounts(BASELINE_COUNTS, override?.counts ?? null);

  const acts = CURATED.map((c) => ({
    short_name: c.short_name,
    aliases: c.aliases,
    name: c.name,
    type: c.type,
    category: c.category,
    tier: c.tier,
    coverage: c.coverage,
    status: c.status,
    license_spdx: c.license_spdx,
    commercial_safe: c.commercial_safe,
    source: c.source,
    ...(c.fallback_date ? { fallback_date: c.fallback_date } : {}),
  }));

  const defaultSources = CURATED.map((c) => ({
    source_id: (c.short_name || c.name).toLowerCase().replace(/[^a-z0-9]+/g, "_"),
    short_name: c.short_name,
    name: c.name,
    category: c.category,
    coverage: c.coverage,
    license_spdx: c.license_spdx,
    commercial_safe: c.commercial_safe,
    as_of: c.fallback_date || null,
  }));

  const resolvedAsOf =
    typeof override?.as_of === "string" && override.as_of.trim().length > 0
      ? override.as_of.trim()
      : new Date().toISOString().slice(0, 10);

  const payload: CorpusStatusResponse & { acts: typeof acts } = {
    version: API_VERSION,
    service_version: API_VERSION,
    retrieval_mode: override?.retrieval_mode ?? "hybrid_rrf_graph",
    commercial_safe_locked: override?.commercial_safe_locked ?? false,
    as_of: resolvedAsOf,
    tiers: override?.tiers ?? {
      sqlite_core: "baked_readonly_fts5",
      lance_fts: "railway_bucket_hybrid_rrf",
      parquet_cold: "duckdb_zstd_parquet",
      s3_pdf: "aws_opendata_pypdfium2_ocr",
    },
    counts,
    licensing: override?.licensing ?? {
      code_license: "Apache-2.0",
      corpus_license: "CC-BY-NC-SA-4.0",
      data_license_doc: "DATA_LICENSE.md",
      commercial_safe_default: false,
      nc_datasets: ["ddl_district_courts", "ildc_research"],
    },
    sources: Array.isArray(override?.sources) && override.sources.length > 0 ? override.sources : defaultSources,
    acts,
  };

  return { payload, counts, origin };
}

async function resolveSnapshot(argv: string[]): Promise<{
  override: Partial<CorpusStatusResponse> | null;
  origin: SnapshotOrigin;
}> {
  if (argv.includes("--from-manifest")) {
    const manifest = parseManifestArg(argv);
    if (manifest) return { override: manifest, origin: "manifest" };
    return { override: null, origin: "fallback" };
  }
  if (hasOfflineFlag(argv)) {
    return { override: null, origin: "offline" };
  }
  const live = await fetchLiveCorpusStatus(getCorpusStatusUrl());
  if (live) return { override: live, origin: "live" };
  return { override: null, origin: "fallback" };
}

async function main() {
  try {
    const { override, origin } = await resolveSnapshot(process.argv.slice(2));
    const { payload, counts } = buildStatusPayload(override, origin);

    mkdirSync(PUBLIC_DIR, { recursive: true });
    mkdirSync(SRC_DATA_DIR, { recursive: true });
    const json = JSON.stringify(payload, null, 2);
    const srcDataFile = join(SRC_DATA_DIR, "corpus-stats.json");
    writeFileSync(srcDataFile, `${json}\n`);
    writeFileSync(join(PUBLIC_DIR, "corpus-stats.json"), `${json}\n`);
    console.log(`Generated ${srcDataFile} (v${API_VERSION}, origin=${origin}, as_of=${payload.as_of})`);
    console.log(
      `  jurisdictions=${counts.legislation_jurisdictions} central=${counts.central_acts} regulators=${counts.regulators} tribunals=${counts.tribunals} provisions=${counts.provisions} articles=${counts.articles} sc=${counts.sc_judgments} hc=${counts.hc_judgments} trib_orders=${counts.tribunal_orders} ddl=${counts.district_court_records}`,
    );
  } catch (error) {
    console.error("Failed to generate corpus-stats.json:", error);
    process.exit(1);
  }
}

const invokedPath = process.argv[1] ?? "";
if (invokedPath.endsWith("generate-corpus-stats.ts") || invokedPath.endsWith("generate-corpus-stats.js")) {
  void main();
}
