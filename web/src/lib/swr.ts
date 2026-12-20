"use client";

import useSWR from "swr";
import {
  api,
  buildQuery,
  type ActsQuery,
  type ActsResponse,
  type CorpusStatusResponse,
  type ToolsResponse,
} from "./api";
import corpusStatsFile from "@/data/corpus-stats.json";

// Static build-time snapshot generated from CURATED & BASELINE_COUNTS
// (scripts/generate-corpus-stats.ts); useCorpusStatus falls back to it while
// /api/corpus-status is unreachable or hydrating.
const CORPUS_STATUS_FALLBACK = corpusStatsFile as unknown as CorpusStatusResponse;

// SWR defaults: 5-min dedup, 10s error retry, no revalidate on focus.
// Static info pages don't need to react to tab focus.
const SWR_OPTS = {
  dedupingInterval: 300_000,
  errorRetryInterval: 10_000,
  errorRetryCount: 2,
  revalidateOnFocus: false,
};

export function useCorpusStatus() {
  return useSWR<CorpusStatusResponse>("/api/corpus-status", api.corpusStatus, {
    ...SWR_OPTS,
    fallbackData: CORPUS_STATUS_FALLBACK,
  });
}

export function useActs(params?: ActsQuery, fallbackData?: ActsResponse) {
  const key = `/api/acts${buildQuery(params)}`;
  return useSWR<ActsResponse>(key, () => api.acts(params), {
    ...SWR_OPTS,
    fallbackData,
  });
}

export function useTools(fallbackData?: ToolsResponse) {
  return useSWR<ToolsResponse>("/api/tools", api.tools, { ...SWR_OPTS, fallbackData });
}
