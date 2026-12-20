// Pure helpers, persona starters, canonical 15-tool metadata/schemas,
// parameter coercion, and JSON-RPC 2.0 formatters for the 3-tab Nyaya MCP
// Preview Studio (Ask, Direct MCP Runner, Brief Citation Auditor).
// DOM-free so tests can import and verify directly via node:test.

import type {
  BriefAuditFinding,
  BriefAuditPayload,
  BriefAuditQuoteInput,
  ChatToolEvent,
  PreviewHealthResponse,
  ToolInfo,
} from "../api";

export const ASK_MAX_CHARS = 16_000;
export const ASK_COUNTER_THRESHOLD = 14_000;
export const AUDITOR_HANDOFF_THRESHOLD = 4_000;
export const USER_PROMPT_COLLAPSE_CHARS = 600;
export const AUDITOR_MAX_CHARS = 50_000;

export type PersonaStarter = {
  id: "practitioner" | "student" | "researcher" | "tech";
  persona: string;
  label: string;
  prompt: string;
};

export const PERSONA_STARTERS: PersonaStarter[] = [
  {
    id: "practitioner",
    persona: "Practitioner",
    label: "Practitioner: Pre-July 2024 IPC 420 FIR & WhatsApp s.65B(4)",
    prompt:
      "My client is accused in an FIR registered in May 2024 (prior to July 1, 2024) alleging wrongful restraint and cheating under IPC s. 420 in connection with a hospital billing dispute involving a doctor. The prosecution also relies on uncertified WhatsApp screenshots from a mobile phone without an electronic evidence certificate. Before advising on how to make a bail application and challenge admissibility, please confirm:\n\n1. Does IPC s. 420 or BNS s. 318(4) govern this pre-July 2024 FIR, and what transitional rule under BNSS s. 531 applies?\n2. What certificate requirements apply to the WhatsApp screenshots under IEA s. 65B(4) vs BSA s. 63?",
  },
  {
    id: "student",
    persona: "Law Student",
    label: "Student: Puttaswamy Art. 21 privacy & Kesavananda basic structure",
    prompt:
      "For my Constitutional Law moot: how did Justice K.S. Puttaswamy (2017 INSC 801) expand Article 21 privacy, and how does it interact with Kesavananda Bharati (AIR 1973 SC 1461) basic structure doctrine?",
  },
  {
    id: "researcher",
    persona: "Researcher",
    label: "Researcher: IT Act s.66A invalidation & court-tier counts",
    prompt:
      "Show the judicial invalidation history of IT Act Section 66A (Shreya Singhal) alongside court-tier distribution counts across the Nyaya corpus.",
  },
  {
    id: "tech",
    persona: "Tech Evaluator",
    label: "Tech: Compare IPC 302 vs BNS 103 & inspect MCP tool JSON-RPC",
    prompt:
      "Compare IPC s. 302 with its BNS equivalent and inspect corpus_status so I can verify parallel MCP tool execution and citation grounding.",
  },
];

export const SAMPLE_AUDIT_BRIEF = `IN THE HIGH COURT OF DELHI AT NEW DELHI

1. The Petitioner invokes the right to life and personal liberty under Art. 21 of the Constitution of India as affirmed in 2017 INSC 801 (Puttaswamy).
2. The impugned FIR alleges cheating under IPC s. 420 and offences under IT Act s. 66A.
3. The prosecution further relies on a purported constitutional benchmark cited as AIR 1973 SC 9999.`;

export function shouldShowBriefAuditorHint(charCount: number): boolean {
  return charCount > AUDITOR_HANDOFF_THRESHOLD;
}

export function getCollapsedPromptView(
  text: string,
  expanded: boolean,
  limit = USER_PROMPT_COLLAPSE_CHARS,
): { isLong: boolean; displayText: string; totalChars: number } {
  const isLong = text.length > limit;
  if (!isLong || expanded) {
    return { isLong, displayText: text, totalChars: text.length };
  }
  return {
    isLong: true,
    displayText: `${text.slice(0, limit).trimEnd()}...`,
    totalChars: text.length,
  };
}

export function formatDurationMs(ms?: number | null): string | null {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0) return null;
  if (ms < 10) return `${ms.toFixed(1).replace(/\.0$/, "")} ms`;
  return `${Math.round(ms)} ms`;
}

export function isNvidiaHealth(health?: PreviewHealthResponse | null): boolean {
  return health?.is_nvidia === true;
}

export function formatModelDisplayName(modelId: string): string {
  const parts = modelId.split("/");
  const short = parts[parts.length - 1] || modelId;
  return short.replace(/-/g, " ").replace(/\b[a-z]/g, (c) => c.toUpperCase());
}

export function buildJsonRpcPreview(
  tool: Pick<
    ChatToolEvent,
    "name" | "args" | "raw_json" | "summary" | "is_error" | "duration_ms" | "jsonrpc_request" | "jsonrpc_response"
  >,
  id: number | string = 1,
): { request: Record<string, unknown>; response: Record<string, unknown> } {
  if (tool.jsonrpc_request && tool.jsonrpc_response) {
    return { request: tool.jsonrpc_request, response: tool.jsonrpc_response };
  }
  const request: Record<string, unknown> = {
    jsonrpc: "2.0",
    id,
    method: "tools/call",
    params: {
      name: tool.name,
      arguments: tool.args ?? {},
    },
  };
  const resultObj: Record<string, unknown> = {
    isError: Boolean(tool.is_error),
    ...(typeof tool.duration_ms === "number" ? { duration_ms: tool.duration_ms } : {}),
    structuredContent:
      tool.raw_json !== undefined
        ? tool.raw_json
        : tool.summary
          ? { summary: tool.summary }
          : null,
  };
  const response: Record<string, unknown> = {
    jsonrpc: "2.0",
    id,
    result: resultObj,
  };
  return { request, response };
}

// ─── Direct MCP Runner (15 canonical tools) ───────────────────────────

export type ToolCategoryId = "all" | "statutes" | "judgments" | "audit" | "meta";

export const TOOL_CATEGORIES: ReadonlyArray<{ id: Exclude<ToolCategoryId, "all">; label: string }> = [
  { id: "statutes", label: "Statutes" },
  { id: "judgments", label: "Judgments" },
  { id: "audit", label: "Audit & Dockets" },
  { id: "meta", label: "Analytics & Meta" },
];

const CANONICAL_TOOL_CATEGORY: Record<string, Exclude<ToolCategoryId, "all">> = {
  search_statutes: "statutes",
  get_provision: "statutes",
  get_provisions_batch: "statutes",
  browse_statute: "statutes",
  compare_provisions: "statutes",
  cross_reference: "statutes",
  get_provision_history: "statutes",
  search_judgments: "judgments",
  get_judgment: "judgments",
  get_judgments_batch: "judgments",
  trace_precedent: "judgments",
  verify_citations: "audit",
  get_cause_list: "audit",
  judgment_analytics: "meta",
  corpus_status: "meta",
};

export function resolveToolCategory(tool: Pick<ToolInfo, "name" | "category">): Exclude<ToolCategoryId, "all"> {
  const canonical = CANONICAL_TOOL_CATEGORY[tool.name];
  if (canonical) return canonical;
  const raw = (tool.category || "").toLowerCase();
  if (raw.includes("statut")) return "statutes";
  if (raw.includes("judg") || raw.includes("precedent")) return "judgments";
  if (raw.includes("audit") || raw.includes("docket") || raw.includes("cause")) return "audit";
  return "meta";
}

export function categorizeMcpTools(tools: readonly ToolInfo[]): Record<ToolCategoryId, ToolInfo[]> {
  const grouped: Record<ToolCategoryId, ToolInfo[]> = {
    all: [...tools],
    statutes: [],
    judgments: [],
    audit: [],
    meta: [],
  };
  for (const t of tools) {
    grouped[resolveToolCategory(t)].push(t);
  }
  return grouped;
}

// Fallback input schemas + preset parameter values so the Direct MCP Runner
// renders rich forms immediately even before /api/tools hydrates or in offline mode.
export const FALLBACK_TOOL_SCHEMAS: Record<string, Record<string, unknown>> = {
  search_statutes: {
    type: "object",
    required: ["query"],
    properties: {
      query: { type: "string", description: "Keywords, concept, or statutory section to search." },
      act: { type: "string", description: "Optional act short_name filter (e.g. BNS, IPC, Constitution)." },
      jurisdiction: { type: "string", description: "Optional jurisdiction code (e.g. central, MH, DL)." },
      limit: { type: "integer", description: "Max results (1-25).", default: 10 },
      commercial_safe_only: { type: "boolean", default: false },
    },
  },
  get_provision: {
    type: "object",
    properties: {
      citation: { type: "string", description: "Citation like 'BNSS s. 531', 'IPC s. 420', or 'Art. 21'." },
      act: { type: "string", description: "Optional act short_name (e.g. IPC, BNS, Constitution)." },
      ref: { type: "string", description: "Optional provision reference (e.g. 420, 21)." },
      section: { type: "string", description: "Optional alias for ref." },
      jurisdiction: { type: "string", description: "Optional jurisdiction code (e.g. central, MH, DL)." },
      as_of: { type: "string", description: "Optional historical date (YYYY-MM-DD)." },
      include_links: { type: "boolean", default: true },
      commercial_safe_only: { type: "boolean", default: false },
    },
  },
  get_provisions_batch: {
    type: "object",
    properties: {
      citations: {
        type: "array",
        items: { type: "string" },
        description: "Comma-separated list of up to 50 citations.",
      },
      as_of: { type: "string", description: "Optional point-in-time date (YYYY-MM-DD)." },
      include_links: { type: "boolean", default: true },
      commercial_safe_only: { type: "boolean", default: false },
    },
  },
  browse_statute: {
    type: "object",
    properties: {
      act: { type: "string", description: "Act short_name (e.g. CPC, BNS). Leave blank to list catalog." },
      part: { type: "string", description: "Optional Chapter, Part, or Order filter." },
      limit: { type: "integer", default: 50 },
      offset: { type: "integer", default: 0 },
      commercial_safe_only: { type: "boolean", default: false },
    },
  },
  compare_provisions: {
    type: "object",
    properties: {
      source: { type: "string", description: "Source provision (e.g. 'IPC s. 420' or 'ITAct1961 s. 80C')." },
      target: { type: "string", description: "Optional target provision (auto-mapped when omitted)." },
      include_text: { type: "boolean", default: true },
      commercial_safe_only: { type: "boolean", default: false },
    },
  },
  cross_reference: {
    type: "object",
    required: ["act"],
    properties: {
      act: { type: "string", description: "Act short_name (e.g. EvidenceAct, IPC, BNS)." },
      ref: { type: "string", description: "Section or Article reference (e.g. 65B, 420, 21)." },
      direction: { type: "string", enum: ["both", "outgoing", "incoming"], default: "both" },
      limit: { type: "integer", default: 25 },
      offset: { type: "integer", default: 0 },
      commercial_safe_only: { type: "boolean", default: false },
    },
  },
  get_provision_history: {
    type: "object",
    properties: {
      act: { type: "string", description: "Act short_name (e.g. ITAct, Constitution).", default: "Constitution" },
      ref: { type: "string", description: "Section or Article reference (e.g. 66A, 21)." },
      limit: { type: "integer", default: 50 },
      offset: { type: "integer", default: 0 },
      commercial_safe_only: { type: "boolean", default: false },
    },
  },
  search_judgments: {
    type: "object",
    properties: {
      query: { type: "string", description: "Case topic, legal issue, or party keywords." },
      court: { type: "string", description: "Optional court code (SC, DHC, BHC, NCLAT, etc.)." },
      year_from: { type: "integer", description: "Optional start year." },
      year_to: { type: "integer", description: "Optional end year." },
      limit: { type: "integer", default: 10 },
      commercial_safe_only: { type: "boolean", default: false },
    },
  },
  get_judgment: {
    type: "object",
    properties: {
      identifier: { type: "string", description: "Neutral citation, AIR/SCC, CNR, or case_id." },
      view: { type: "string", enum: ["overview", "paragraphs", "pages", "search_within", "docket"], default: "overview" },
      para_start: { type: "integer" },
      para_end: { type: "integer" },
      commercial_safe_only: { type: "boolean", default: false },
    },
  },
  get_judgments_batch: {
    type: "object",
    required: ["identifiers"],
    properties: {
      identifiers: {
        type: "array",
        items: { type: "string" },
        description: "Comma-separated identifiers (up to 20).",
      },
      view: { type: "string", enum: ["overview", "paragraphs", "pages", "docket"], default: "overview" },
      commercial_safe_only: { type: "boolean", default: false },
    },
  },
  trace_precedent: {
    type: "object",
    required: ["identifier"],
    properties: {
      identifier: { type: "string", description: "Target judgment citation (e.g. 'AIR 1973 SC 1461')." },
      direction: { type: "string", enum: ["both", "cited_by", "cites"], default: "cited_by" },
      limit: { type: "integer", default: 15 },
      commercial_safe_only: { type: "boolean", default: false },
    },
  },
  verify_citations: {
    type: "object",
    properties: {
      text: { type: "string", description: "Draft brief or legal note to audit." },
      citations: { type: "array", items: { type: "string" }, description: "Optional explicit citations." },
      check_date: { type: "string", description: "Check statutory validity as of YYYY-MM-DD." },
      verify_quotes: {
        type: "array",
        items: { type: "object" },
        description: 'JSON array of {"citation": "...", "quote": "..."} quote checks.',
      },
      commercial_safe_only: { type: "boolean", default: false },
      compact: { type: "boolean", default: false },
    },
  },
  get_cause_list: {
    type: "object",
    properties: {
      court: { type: "string", description: "Court or tribunal code (e.g. SC, DHC, NCLAT)." },
      date: { type: "string", description: "Hearing date (YYYY-MM-DD)." },
      bench: { type: "string", description: "Optional bench filter." },
      judge: { type: "string", description: "Optional judge name filter." },
      party: { type: "string", description: "Optional party name filter." },
      advocate: { type: "string", description: "Optional advocate name filter." },
      case_number: { type: "string", description: "Optional case number filter." },
      cnr: { type: "string", description: "Optional 16-char CNR." },
      live: { type: "boolean", default: false },
      limit: { type: "integer", default: 25 },
    },
  },
  judgment_analytics: {
    type: "object",
    required: ["group_by"],
    properties: {
      group_by: { type: "string", enum: ["court", "court_tier", "bench", "year", "disposal_nature", "act", "case_type", "judge", "state", "district", "regulator"], default: "year" },
      court_tier: { type: "string", enum: ["supreme_court", "high_court", "tribunal", "district_court", "regulator", "all"], default: "high_court" },
      top_k: { type: "integer", default: 25 },
      commercial_safe_only: { type: "boolean", default: false },
    },
  },
  corpus_status: {
    type: "object",
    properties: {
      court: { type: "string", description: "Optional court filter." },
      include_sources: { type: "boolean", default: true },
      commercial_safe_only: { type: "boolean", default: false },
    },
  },
};

export const TOOL_PRESETS: Record<string, Record<string, string | boolean>> = {
  compare_provisions: { source: "IPC s. 420", include_text: true },
  search_statutes: { query: "cheating dishonestly inducing delivery of property", act: "BNS", limit: "5" },
  get_provision: { citation: "BNSS s. 531" },
  get_provisions_batch: { citations: "IPC s.420, BNS s.318(4), BSA s.63" },
  browse_statute: { act: "CPC", part: "Order VII", limit: "15" },
  cross_reference: { act: "EvidenceAct", ref: "65B", direction: "both" },
  get_provision_history: { act: "ITAct", ref: "66A" },
  search_judgments: { query: "certificate electronic evidence 65B(4)", court: "SC", limit: "5" },
  get_judgment: { identifier: "2020 INSC 449", view: "overview" },
  get_judgments_batch: { identifiers: "2017 INSC 801, 2015 INSC 249", view: "overview" },
  trace_precedent: { identifier: "AIR 1973 SC 1461", direction: "cited_by", limit: "10" },
  verify_citations: {
    text: "Relying on IPC s. 420 and IT Act s. 66A alongside AIR 1973 SC 9999.",
    check_date: "2026-12-05",
  },
  get_cause_list: { court: "SC", limit: "10" },
  judgment_analytics: { group_by: "year", court_tier: "supreme_court", top_k: "10" },
  corpus_status: { include_sources: true },
};

export type SchemaFieldDescriptor = {
  key: string;
  type: "string" | "integer" | "number" | "boolean" | "array" | "object";
  required: boolean;
  description: string;
  enumValues?: string[];
  defaultValue?: unknown;
};

function resolveSchemaRef(
  node: Record<string, unknown>,
  rootSchema?: Record<string, unknown>,
  depth = 0,
): Record<string, unknown> {
  if (depth > 4 || typeof node.$ref !== "string" || !rootSchema) return node;
  const ref = node.$ref;
  const prefix = ref.startsWith("#/$defs/")
    ? "#/$defs/"
    : ref.startsWith("#/definitions/")
      ? "#/definitions/"
      : null;
  if (!prefix) return node;
  const defKey = ref.slice(prefix.length);
  const bag = (prefix === "#/$defs/" ? rootSchema.$defs : rootSchema.definitions) as
    | Record<string, unknown>
    | undefined;
  const target = bag && typeof bag === "object" ? bag[defKey] : undefined;
  if (!target || typeof target !== "object") return node;
  const resolvedTarget = resolveSchemaRef(target as Record<string, unknown>, rootSchema, depth + 1);
  const rest = { ...node };
  delete rest.$ref;
  return { ...resolvedTarget, ...rest };
}

function unwrapSchemaProperty(
  rawProp: Record<string, unknown>,
  rootSchema?: Record<string, unknown>,
): Record<string, unknown> {
  const prop = resolveSchemaRef(rawProp, rootSchema);
  if (Array.isArray(prop.anyOf)) {
    const branches = prop.anyOf
      .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === "object"))
      .map((item) => resolveSchemaRef(item, rootSchema));
    const nonNull = branches.find((item) => item.type !== "null");
    if (nonNull) return { ...prop, ...nonNull };
  }
  return prop;
}

export function extractSchemaFields(schema?: Record<string, unknown>): SchemaFieldDescriptor[] {
  const props = schema?.properties;
  if (!props || typeof props !== "object") return [];
  const requiredList = Array.isArray(schema?.required)
    ? new Set(schema.required.filter((x): x is string => typeof x === "string"))
    : new Set<string>();

  const out: SchemaFieldDescriptor[] = [];
  for (const [key, rawProp] of Object.entries(props as Record<string, unknown>)) {
    if (!rawProp || typeof rawProp !== "object") continue;
    const prop = unwrapSchemaProperty(rawProp as Record<string, unknown>, schema);
    const rawType = typeof prop.type === "string" ? prop.type : "string";
    const type: SchemaFieldDescriptor["type"] =
      rawType === "integer" ||
      rawType === "number" ||
      rawType === "boolean" ||
      rawType === "array" ||
      rawType === "object"
        ? rawType
        : "string";
    const enumValues = Array.isArray(prop.enum)
      ? prop.enum.map((v) => String(v))
      : undefined;
    out.push({
      key,
      type,
      required: requiredList.has(key),
      description: typeof prop.description === "string" ? prop.description : "",
      enumValues,
      defaultValue: prop.default,
    });
  }
  return out;
}

const STRICT_INT_RE = /^-?\d+$/;

export function formatSchemaDefaultValue(val: unknown): string {
  if (val === undefined || val === null) return "";
  if (typeof val === "object") {
    try {
      return JSON.stringify(val);
    } catch {
      return "";
    }
  }
  return String(val);
}

export function validateSchemaArgs(
  schema: Record<string, unknown> | undefined,
  rawValues: Record<string, string | boolean | undefined>,
): string | null {
  const fields = extractSchemaFields(schema);
  for (const field of fields) {
    if (field.key === "commercial_safe_only") continue;
    const raw = rawValues[field.key];
    if (raw === undefined || typeof raw === "boolean") continue;
    const str = raw.trim();
    if (!str) continue;

    if (field.type === "integer") {
      if (!STRICT_INT_RE.test(str) || !Number.isSafeInteger(Number(str))) {
        return `Parameter "${field.key}" must be a whole integer (got "${str}").`;
      }
    } else if (field.type === "number") {
      if (!Number.isFinite(Number(str))) {
        return `Parameter "${field.key}" must be a valid number (got "${str}").`;
      }
    }
  }
  return null;
}

export function coerceSchemaArgs(
  schema: Record<string, unknown> | undefined,
  rawValues: Record<string, string | boolean | undefined>,
  commercialSafeOnly?: boolean,
): Record<string, unknown> {
  const fields = extractSchemaFields(schema);
  const out: Record<string, unknown> = {};

  for (const field of fields) {
    if (field.key === "commercial_safe_only") continue;
    const raw = rawValues[field.key];
    if (raw === undefined) continue;

    if (field.type === "boolean") {
      if (typeof raw === "boolean") {
        out[field.key] = raw;
      } else {
        const s = raw.trim().toLowerCase();
        if (s === "true" || s === "1") out[field.key] = true;
        else if (s === "false" || s === "0") out[field.key] = false;
      }
      continue;
    }

    const str = typeof raw === "string" ? raw.trim() : String(raw).trim();
    if (!str) continue;

    if (field.type === "integer") {
      if (STRICT_INT_RE.test(str)) {
        const n = Number(str);
        if (Number.isSafeInteger(n)) out[field.key] = n;
      }
    } else if (field.type === "number") {
      const n = Number(str);
      if (Number.isFinite(n)) out[field.key] = n;
    } else if (field.type === "array") {
      if (str.startsWith("[")) {
        try {
          const parsed = JSON.parse(str);
          if (Array.isArray(parsed) && parsed.length > 0) {
            out[field.key] = parsed;
            continue;
          }
        } catch {
          /* fall back to comma-separated split */
        }
      }
      const parts = str
        .split(/[,\n]/)
        .map((p) => p.trim())
        .filter(Boolean);
      if (parts.length > 0) out[field.key] = parts;
    } else if (field.type === "object") {
      try {
        const parsed = JSON.parse(str);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          out[field.key] = parsed;
        }
      } catch {
        /* ignore malformed optional JSON object */
      }
    } else {
      out[field.key] = str;
    }
  }

  if (commercialSafeOnly && fields.some((f) => f.key === "commercial_safe_only")) {
    out.commercial_safe_only = true;
  }

  return out;
}

export function parseVerifyQuotesInput(rawQuotes: string): {
  quotes: BriefAuditQuoteInput[];
  error: string | null;
} {
  const trimmed = rawQuotes.trim();
  if (!trimmed) return { quotes: [], error: null };

  if (trimmed.startsWith("[")) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(trimmed);
    } catch {
      return {
        quotes: [],
        error:
          'Quote verification JSON is invalid. Provide an array of {"citation": "...", "quote": "..."} objects or use one "citation | quote" line per check.',
      };
    }
    if (!Array.isArray(parsed)) {
      return {
        quotes: [],
        error: 'Quote verification JSON must be an array of {"citation": "...", "quote": "..."} objects.',
      };
    }
    if (parsed.length === 0) {
      return { quotes: [], error: "Quote verification JSON array cannot be empty." };
    }
    const quotes: BriefAuditQuoteInput[] = [];
    for (const item of parsed.slice(0, 10)) {
      if (
        !item ||
        typeof item !== "object" ||
        typeof (item as { citation?: unknown }).citation !== "string" ||
        typeof (item as { quote?: unknown }).quote !== "string"
      ) {
        return {
          quotes: [],
          error: 'Each quote verification JSON entry must include string "citation" and "quote" fields.',
        };
      }
      const citation = (item as { citation: string }).citation.trim();
      const quote = (item as { quote: string }).quote.trim();
      if (!citation || !quote) {
        return {
          quotes: [],
          error: 'Each quote verification JSON entry must have non-empty "citation" and "quote" values.',
        };
      }
      quotes.push({ citation, quote });
    }
    return { quotes, error: null };
  }

  const lines = trimmed
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  const quotes: BriefAuditQuoteInput[] = [];
  for (const line of lines.slice(0, 10)) {
    const sep = line.indexOf("|");
    if (sep === -1) {
      return {
        quotes: [],
        error:
          'Each quote verification line must use "citation | verbatim quote" format (e.g. 2017 INSC 801 | Privacy is intrinsic to life).',
      };
    }
    const citation = line.slice(0, sep).trim();
    const quote = line.slice(sep + 1).trim();
    if (!citation || !quote) {
      return {
        quotes: [],
        error: 'Each quote verification line must include both a citation and a quote separated by "|".',
      };
    }
    quotes.push({ citation, quote });
  }
  return { quotes, error: null };
}

export function buildBriefAuditPayload(opts: {
  text?: string;
  checkDate?: string;
  commercialSafeOnly?: boolean;
  citationsText?: string;
  verifyQuotesText?: string;
  compact?: boolean;
}): BriefAuditPayload {
  const payload: BriefAuditPayload = {
    commercial_safe_only: Boolean(opts.commercialSafeOnly),
  };

  const trimmedText = (opts.text || "").trim();
  if (trimmedText) {
    payload.text = trimmedText.slice(0, AUDITOR_MAX_CHARS);
  }

  const checkDate = (opts.checkDate || "").trim();
  if (checkDate) {
    payload.check_date = checkDate;
  }

  if (opts.compact) {
    payload.compact = true;
  }

  const rawCitations = (opts.citationsText || "").trim();
  if (rawCitations) {
    const citations = rawCitations
      .split(/[,\n]/)
      .map((s) => s.trim())
      .filter(Boolean)
      .slice(0, 50);
    if (citations.length > 0) {
      payload.citations = citations;
    }
  }

  const parsedQuotes = parseVerifyQuotesInput(opts.verifyQuotesText || "");
  if (parsedQuotes.quotes.length > 0) {
    payload.verify_quotes = parsedQuotes.quotes;
  }

  return payload;
}

export function buildCorpusHrefFromFinding(finding: {
  canonical_record?: Record<string, unknown> | null;
  parsed?: Record<string, unknown> | null;
  raw_citation: string;
}): string | null {
  const rec = finding.canonical_record;
  const parsed = finding.parsed;
  const act =
    (typeof rec?.act === "string" && rec.act) ||
    (typeof rec?.short_name === "string" && rec.short_name) ||
    (typeof parsed?.act === "string" && parsed.act) ||
    (typeof rec?.court === "string" && rec.court) ||
    "";
  const ref =
    (typeof rec?.ref === "string" && rec.ref) ||
    (typeof rec?.neutral_citation === "string" && rec.neutral_citation) ||
    (typeof parsed?.ref === "string" && parsed.ref) ||
    finding.raw_citation;
  if (!act) return null;
  return `/corpus/?act=${encodeURIComponent(act)}&ref=${encodeURIComponent(ref)}`;
}

/**
 * Format a backend ProvisionRef object (`{ act, ref, kind, title }`) or
 * string into a readable statutory reference without `[object Object]`.
 */
export function formatProvisionRef(entry: unknown): string {
  if (typeof entry === "string") return entry.trim();
  if (!entry || typeof entry !== "object") return "";
  const rec = entry as Record<string, unknown>;
  const act = typeof rec.act === "string" ? rec.act.trim() : "";
  const ref = typeof rec.ref === "string" ? rec.ref.trim() : "";
  const kind = typeof rec.kind === "string" ? rec.kind.trim() : "";
  const title = typeof rec.title === "string" ? rec.title.trim() : "";

  let head = "";
  if (act && ref) {
    if (kind === "article" || act.toLowerCase() === "constitution") {
      head = `${act} Art. ${ref}`;
    } else if (/^[a-z]+\./i.test(ref)) {
      head = `${act} ${ref}`;
    } else {
      head = `${act} s. ${ref}`;
    }
  } else {
    head = act || ref;
  }
  if (!head) return "";
  return title ? `${head} (${title})` : head;
}

/**
 * Build human-readable validity details (replacement provisions, invalidating
 * judgment, transitional note) from a BriefAuditFinding's `validity` payload.
 */
export function formatValidityAlert(validity: BriefAuditFinding["validity"]): string {
  if (!validity) return "";
  const parts: string[] = [];

  if (Array.isArray(validity.replaced_by) && validity.replaced_by.length > 0) {
    const formatted = validity.replaced_by.map(formatProvisionRef).filter(Boolean);
    if (formatted.length > 0) {
      parts.push(`Replaced by ${formatted.join(", ")}.`);
    }
  }

  if (validity.invalidating_judgment && typeof validity.invalidating_judgment === "object") {
    const ij = validity.invalidating_judgment;
    const cite = ij.neutral_citation || ij.citation || "";
    const label = [ij.case_name, cite ? `(${cite})` : ""].filter(Boolean).join(" ");
    if (label) {
      parts.push(
        ij.holding_summary ? `${label}: ${ij.holding_summary}` : `${label}.`,
      );
    } else if (ij.holding_summary) {
      parts.push(ij.holding_summary);
    }
  }

  if (typeof validity.transitional_note === "string" && validity.transitional_note.trim()) {
    parts.push(validity.transitional_note.trim());
  }
  if (typeof validity.notes === "string" && validity.notes.trim()) {
    parts.push(validity.notes.trim());
  }

  return parts.join(" ");
}
