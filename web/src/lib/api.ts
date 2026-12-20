// API client + types for the Nyaya v2.2 SPA.
//
// All data is fetched client-side against same-origin REST endpoints (see
// mcp/nyaya/rest.py). In dev, next.config.mjs rewrites /api/* to localhost:8000;
// in production (static export) the Python container serves everything from
// one origin, so the URLs are identical.

// ─── Types ────────────────────────────────────────────────────────
export type CorpusCounts = {
  legislation_jurisdictions: number;
  central_acts: number;
  state_acts: number;
  regulators: number;
  tribunals: number;
  provisions: number;
  articles: number;
  schedules: number;
  amendments: number;
  concordance_mappings: number;
  judicial_invalidations: number;
  sc_judgments: number;
  hc_judgments: number;
  tribunal_orders: number;
  district_court_records: number;
  citation_edges: number;
  cad_debates?: number;
  cause_lists?: number;
  populated_tribunals?: number;
};

export type CorpusLicensing = {
  code_license: string;
  corpus_license?: string;
  data_license_doc?: string;
  commercial_safe_default: boolean;
  nc_datasets: string[];
};

export type CorpusSourceStatus = {
  source_id?: string;
  short_name?: string;
  name?: string;
  category?: string;
  coverage?: string;
  records?: number;
  record_count?: number;
  year_coverage?: string | null;
  text_availability?: string;
  license_spdx?: string;
  commercial_safe?: boolean;
  terms_status?: string;
  as_of?: string | null;
  provenance?: {
    source_id?: string;
    source_name?: string;
    source_url?: string;
    license_spdx?: string;
    commercial_safe?: boolean;
    terms_status?: string;
    as_of?: string | null;
  };
};

export type CorpusStatusResponse = {
  version?: string;
  service_version?: string;
  retrieval_mode?: string;
  commercial_safe_locked?: boolean;
  as_of: string | null;
  tiers?: Record<string, unknown>;
  counts: CorpusCounts;
  licensing?: CorpusLicensing;
  sources?: CorpusSourceStatus[];
};

export type ActSummary = {
  short_name: string;
  full_name: string;
  jurisdiction?: string;
  year?: number | null;
  category?: string;
  kind?: string;
  status?: string;
  provision_count?: number;
  source?: string;
  license_spdx?: string;
  commercial_safe?: boolean;
  as_of?: string | null;
};

export type ActsQuery = {
  jurisdiction?: string;
  category?: string;
  q?: string;
  limit?: number;
  offset?: number;
  commercial_safe_only?: boolean;
};

export type ActsResponse = {
  items: ActSummary[];
  total: number;
  limit?: number;
  offset?: number;
};

export type JudgmentSummary = {
  case_id: string;
  cnr?: string | null;
  neutral_citation?: string | null;
  reporter_citations?: string[];
  title: string;
  court: string;
  court_tier?: string;
  decision_date?: string | null;
  bench_strength?: number | null;
  disposal_nature?: string | null;
  text_availability?: string;
  license_spdx?: string;
  commercial_safe?: boolean;
};

export type JudgmentsQuery = {
  tier?: string;
  court?: string;
  year_from?: number;
  year_to?: number;
  q?: string;
  limit?: number;
  offset?: number;
  commercial_safe_only?: boolean;
};

export type JudgmentsResponse = {
  items: JudgmentSummary[];
  total: number;
  total_is_estimate?: boolean;
  limit: number;
  offset: number;
};

export type AnalyticsQuery = {
  dataset?: string;
  group_by?: string;
  court?: string;
  state?: string;
  year_from?: number;
  year_to?: number;
  top_n?: number;
  commercial_safe_only?: boolean;
};

export type AnalyticsRow = {
  key: string;
  count: number;
  share_pct?: number;
};

export type AnalyticsResponse = {
  dataset: string;
  group_by: string;
  rows: AnalyticsRow[];
  total_cases: number;
  as_of: string | null;
  commercial_safe: boolean;
  license_spdx: string;
};

export type ToolInfo = {
  name: string;
  description: string;
  open_world?: boolean;
  category?: string;
  input_schema?: Record<string, unknown>;
};

export type ToolsResponse = {
  items: ToolInfo[];
  total: number;
  resources_count?: number;
  prompts_count?: number;
};

export type HealthSummary = {
  status: string;
  version?: string;
  counts: Partial<CorpusCounts>;
  backends?: Record<string, unknown>;
  as_of: string | null;
};

export type PreviewHealthResponse = {
  status: string;
  ai_enabled: boolean;
  model: string;
  provider_base_url: string;
  is_nvidia?: boolean;
  is_nvidia_provider?: boolean;
  tools_loaded?: number;
  reason?: string | null;
};

export type McpCallResponse = {
  tool: string;
  is_error: boolean;
  duration_ms: number;
  summary: string;
  result: unknown;
  truncated?: boolean;
  jsonrpc_request?: Record<string, unknown>;
  jsonrpc_response?: Record<string, unknown>;
};

export type BriefAuditQuoteInput = {
  citation: string;
  quote: string;
};

export type BriefAuditPayload = {
  text?: string;
  citations?: string[];
  verify_quotes?: BriefAuditQuoteInput[];
  check_date?: string;
  commercial_safe_only?: boolean;
  compact?: boolean;
};

export type BriefAuditFinding = {
  raw_citation: string;
  span?: [number, number] | null;
  parsed?: Record<string, unknown> | null;
  status: string;
  canonical_record?: Record<string, unknown> | null;
  validity?: {
    status?: string;
    commencement_date?: string | null;
    repeal_date?: string | null;
    effective_from?: string | null;
    effective_to?: string | null;
    replaced_by?: Array<
      | string
      | {
          act?: string;
          jurisdiction?: string;
          ref?: string;
          title?: string | null;
          kind?: string;
        }
    > | null;
    invalidating_judgment?: {
      citation?: string;
      neutral_citation?: string | null;
      case_name?: string;
      decision_date?: string | null;
      effect?: string;
      holding_summary?: string;
    } | null;
    transitional_note?: string | null;
    notes?: string | null;
    [key: string]: unknown;
  } | null;
  cited_by_count?: number | null;
  cited_by_larger_bench_count?: number | null;
  matched_para_num?: number | null;
  matched_excerpt?: string | null;
  candidates?: Array<Record<string, unknown>>;
  coverage_note?: string;
  provenance?: {
    source_id?: string;
    source_name?: string;
    source_url?: string;
    license_spdx?: string;
    commercial_safe?: boolean;
    [key: string]: unknown;
  } | null;
};

export type BriefAuditResponse = {
  checked_as_of: string;
  precedent_status: string;
  summary: Record<string, number>;
  findings: BriefAuditFinding[];
  duration_ms?: number;
  truncated?: boolean;
  jsonrpc_request?: Record<string, unknown>;
  jsonrpc_response?: Record<string, unknown>;
};

// ─── Chat / Preview ──────────────────────────────────────────────
export type ChatHistoryTurn = {
  role: "user" | "assistant";
  content: string;
};

export type ChatCitation = {
  act: string;
  ref: string;
  quote?: string;
};

export type ChatToolEvent = {
  id: string;
  name: string;
  args?: Record<string, unknown>;
  summary?: string;
  raw_json?: unknown;
  is_error?: boolean;
  duration_ms?: number;
  jsonrpc_request?: Record<string, unknown>;
  jsonrpc_response?: Record<string, unknown>;
  state: "start" | "result";
};

export type ChatMessage = {
  id: string;
  role: "user" | "assistant";
  content: string;
  citations: ChatCitation[];
  tools: ChatToolEvent[];
  status?: string;
  error?: string;
  reasoning?: string;
  plan?: string;
  requestId?: string;
  // True once the content is the authoritative verified text (correction
  // received or stream finished). While false during an active stream the
  // bubble renders streaming-plain text (no per-frame markdown parse).
  contentFinal?: boolean;
};

// ─── Fetch helpers ────────────────────────────────────────────────
const FETCH_TIMEOUT_MS = 10_000;
const MCP_CALL_TIMEOUT_MS = 80_000;
const AUDIT_BRIEF_TIMEOUT_MS = 95_000;
const API_MAX_RETRIES = 1;
const API_RETRY_DELAY_MS = 400;
const RETRYABLE_API_STATUSES = new Set([502, 503, 504]);

class ApiHttpError extends Error {
  status: number;
  code?: string;
  detail?: string;
  constructor(status: number, message: string, opts?: { code?: string; detail?: string }) {
    super(message);
    this.status = status;
    this.code = opts?.code;
    this.detail = opts?.detail;
  }
}

function createAbortError(): Error {
  return typeof DOMException === "function"
    ? new DOMException("Aborted", "AbortError")
    : Object.assign(new Error("Aborted"), { name: "AbortError" });
}

function isAbortError(err: unknown): boolean {
  return err instanceof Error && err.name === "AbortError";
}

function isRetryableApiError(err: unknown): boolean {
  if (err instanceof ApiHttpError) return RETRYABLE_API_STATUSES.has(err.status);
  if (err instanceof SyntaxError) return false;
  return true;
}

function sleepWithSignal(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) return Promise.reject(createAbortError());
  if (ms <= 0) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      clearTimeout(timer);
      reject(createAbortError());
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

export function buildQuery(params?: Record<string, string | number | boolean | undefined | null>): string {
  if (!params) return "";
  const sp = new URLSearchParams();
  for (const [key, val] of Object.entries(params)) {
    if (val === undefined || val === null || val === "") continue;
    sp.set(key, String(val));
  }
  const qs = sp.toString();
  return qs ? `?${qs}` : "";
}

function extractApiErrorFields(body: unknown): {
  code?: string;
  detail?: string;
  message?: string;
} {
  if (!body || typeof body !== "object") return {};
  const b = body as { code?: unknown; detail?: unknown; message?: unknown; error?: unknown };
  const nestedErr =
    b.error && typeof b.error === "object"
      ? (b.error as { code?: unknown; message?: unknown })
      : null;
  const code =
    typeof b.code === "string" && b.code
      ? b.code
      : typeof nestedErr?.code === "string" && nestedErr.code
        ? nestedErr.code
        : typeof b.error === "string" && b.error
          ? b.error
          : undefined;
  const message =
    typeof b.message === "string" && b.message
      ? b.message
      : typeof nestedErr?.message === "string" && nestedErr.message
        ? nestedErr.message
        : undefined;
  let detail: string | undefined;
  if (typeof b.detail === "string" && b.detail) {
    detail = b.detail;
  } else if (Array.isArray(b.detail) && b.detail.length > 0) {
    const joined = b.detail
      .map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item === "object") {
          const o = item as { loc?: unknown; msg?: unknown };
          const loc = Array.isArray(o.loc) ? o.loc.filter((x) => x !== "body").join(".") : "";
          const msg = typeof o.msg === "string" ? o.msg : JSON.stringify(item);
          return loc ? `${loc}: ${msg}` : msg;
        }
        return String(item);
      })
      .filter(Boolean)
      .join("; ");
    if (joined) detail = joined;
  }
  return { code, detail, message };
}

function extractApiErrorMessage(body: unknown, fallback: string): string {
  const { code, detail, message } = extractApiErrorFields(body);
  if (detail) {
    if (code) return `${code}: ${detail}`;
    if (message && message !== detail) return `${message}: ${detail}`;
    return detail;
  }
  if (message) {
    return code && code !== message ? `${code}: ${message}` : message;
  }
  if (code) return code;
  return fallback;
}

export type JsonRequestOptions = {
  timeoutMs?: number;
  signal?: AbortSignal;
  maxRetries?: number;
  retryDelayMs?: number;
};

async function requestJsonWithRetry<T>(
  url: string,
  init: RequestInit,
  options: JsonRequestOptions & { defaultTimeoutMs: number; parseErrorBody?: boolean },
): Promise<T> {
  const timeoutMs = options.timeoutMs ?? options.defaultTimeoutMs;
  const maxRetries = options.maxRetries ?? API_MAX_RETRIES;
  const retryDelayMs = options.retryDelayMs ?? API_RETRY_DELAY_MS;
  const externalSignal = options.signal;

  for (let attempt = 0; attempt <= maxRetries; attempt++) {
    if (externalSignal?.aborted) {
      throw createAbortError();
    }
    const controller = new AbortController();
    let timedOut = false;
    const onExternalAbort = () => controller.abort();
    if (externalSignal) {
      externalSignal.addEventListener("abort", onExternalAbort, { once: true });
    }
    const timeoutId = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs);

    try {
      const res = await fetch(url, { ...init, signal: controller.signal });
      if (!res.ok) {
        let msg = `${res.status} ${res.statusText} on ${url}`;
        let errOpts: { code?: string; detail?: string } | undefined;
        if (options.parseErrorBody) {
          try {
            const errBody: unknown = await res.json();
            msg = extractApiErrorMessage(errBody, msg);
            const { code, detail } = extractApiErrorFields(errBody);
            if (code || detail) errOpts = { code, detail };
          } catch {
            /* keep status line */
          }
        }
        throw new ApiHttpError(res.status, msg, errOpts);
      }
      return (await res.json()) as T;
    } catch (err) {
      const isTimeout = timedOut && isAbortError(err);
      const isCallerAbort = externalSignal?.aborted || (!timedOut && isAbortError(err));
      if (isCallerAbort) {
        throw isAbortError(err) ? err : createAbortError();
      }
      if (attempt < maxRetries && !isTimeout && isRetryableApiError(err)) {
        clearTimeout(timeoutId);
        externalSignal?.removeEventListener("abort", onExternalAbort);
        await sleepWithSignal(retryDelayMs, externalSignal);
        continue;
      }
      if (isTimeout) {
        throw new Error(`Request timed out after ${timeoutMs}ms on ${url}`);
      }
      throw err;
    } finally {
      clearTimeout(timeoutId);
      externalSignal?.removeEventListener("abort", onExternalAbort);
    }
  }

  throw new Error(`Request failed on ${url}`);
}

export async function fetchJson<T>(url: string, options: JsonRequestOptions = {}): Promise<T> {
  return requestJsonWithRetry<T>(
    url,
    { headers: { Accept: "application/json" } },
    { ...options, defaultTimeoutMs: FETCH_TIMEOUT_MS, parseErrorBody: true },
  );
}

export async function postJson<T>(
  url: string,
  payload: unknown,
  options: JsonRequestOptions = {},
): Promise<T> {
  return requestJsonWithRetry<T>(
    url,
    {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(payload),
    },
    { ...options, defaultTimeoutMs: MCP_CALL_TIMEOUT_MS, parseErrorBody: true },
  );
}

export const api = {
  corpusStatus: () => fetchJson<CorpusStatusResponse>("/api/corpus-status"),
  acts: (params?: ActsQuery) => fetchJson<ActsResponse>(`/api/acts${buildQuery(params)}`),
  judgments: (params?: JudgmentsQuery) => fetchJson<JudgmentsResponse>(`/api/judgments${buildQuery(params)}`),
  analytics: (params?: AnalyticsQuery) => fetchJson<AnalyticsResponse>(`/api/analytics${buildQuery(params)}`),
  tools: () => fetchJson<ToolsResponse>("/api/tools"),
  healthSummary: () => fetchJson<HealthSummary>("/api/health-summary"),
  previewHealth: () => fetchJson<PreviewHealthResponse>("/preview/health"),
  callMcpTool: (
    tool: string,
    args: Record<string, unknown> = {},
    options?: { signal?: AbortSignal },
  ) =>
    postJson<McpCallResponse>(
      "/api/mcp-preview/call",
      { tool, arguments: args },
      { timeoutMs: MCP_CALL_TIMEOUT_MS, signal: options?.signal },
    ),
  auditBrief: (payload: BriefAuditPayload, options?: { signal?: AbortSignal }) =>
    postJson<BriefAuditResponse>("/api/audit-brief", payload, {
      timeoutMs: AUDIT_BRIEF_TIMEOUT_MS,
      signal: options?.signal,
    }),
};

// ─── Format helpers ───────────────────────────────────────────────
export function formatNumber(n: number | null | undefined): string {
  if (n == null) return "N/A";
  return n.toLocaleString("en-IN");
}

export function formatCompactCount(n: number | null | undefined): string {
  if (n == null) return "N/A";
  if (n >= 1_000_000) {
    const m = n / 1_000_000;
    const str = Number.isInteger(m) ? String(m) : m.toFixed(2).replace(/\.?0+$/, "");
    return `${str}M+`;
  }
  if (n >= 1_000) {
    const k = n / 1_000;
    const str = Number.isInteger(k) ? String(k) : k.toFixed(1).replace(/\.0$/, "");
    return `${str}k+`;
  }
  return n.toLocaleString("en-IN");
}
