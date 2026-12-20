import { test } from "node:test";
import assert from "node:assert/strict";
import { fetchJson, postJson } from "../src/lib/api";
import { MCP_TOOLS_FALLBACK } from "../src/lib/data";
import {
  ASK_MAX_CHARS,
  AUDITOR_MAX_CHARS,
  FALLBACK_TOOL_SCHEMAS,
  PERSONA_STARTERS,
  buildBriefAuditPayload,
  buildCorpusHrefFromFinding,
  buildJsonRpcPreview,
  categorizeMcpTools,
  coerceSchemaArgs,
  extractSchemaFields,
  formatDurationMs,
  formatProvisionRef,
  formatSchemaDefaultValue,
  formatValidityAlert,
  getCollapsedPromptView,
  isNvidiaHealth,
  parseVerifyQuotesInput,
  shouldShowBriefAuditorHint,
  validateSchemaArgs,
} from "../src/lib/chat/studio-helpers";

test("Ask helpers expose 4 persona starters, 16k limits, and >4k handoff check", () => {
  assert.equal(ASK_MAX_CHARS, 16_000);
  assert.equal(AUDITOR_MAX_CHARS, 50_000);
  assert.equal(PERSONA_STARTERS.length, 4);
  assert.equal(shouldShowBriefAuditorHint(4000), false);
  assert.equal(shouldShowBriefAuditorHint(4001), true);
});

test("getCollapsedPromptView collapses prompts longer than 600 chars", () => {
  const short = "A".repeat(600);
  assert.equal(getCollapsedPromptView(short, false).isLong, false);
  assert.equal(getCollapsedPromptView(short, false).displayText, short);

  const longPrompt = "B".repeat(720);
  const collapsed = getCollapsedPromptView(longPrompt, false);
  assert.equal(collapsed.isLong, true);
  assert.equal(collapsed.totalChars, 720);
  assert.ok(collapsed.displayText.length < 720);
  assert.ok(collapsed.displayText.endsWith("..."));

  const expanded = getCollapsedPromptView(longPrompt, true);
  assert.equal(expanded.displayText, longPrompt);
});

test("formatDurationMs and isNvidiaHealth gate formatting and branding", () => {
  assert.equal(formatDurationMs(undefined), null);
  assert.equal(formatDurationMs(4.2), "4.2 ms");
  assert.equal(formatDurationMs(28.4), "28 ms");

  assert.equal(isNvidiaHealth(null), false);
  assert.equal(
    isNvidiaHealth({
      status: "healthy",
      ai_enabled: true,
      model: "gpt-4o-mini",
      provider_base_url: "https://api.openai.com/v1",
      is_nvidia: false,
      is_nvidia_provider: true,
    }),
    false,
  );
  assert.equal(
    isNvidiaHealth({
      status: "healthy",
      ai_enabled: true,
      model: "nvidia/nemotron-3.5-lightning-30b-a3b",
      provider_base_url: "https://integrate.api.nvidia.com/v1",
      is_nvidia: true,
    }),
    true,
  );
});

test("buildJsonRpcPreview formats structured tool_result without parsing summary prose", () => {
  const rpc = buildJsonRpcPreview({
    name: "compare_provisions",
    args: { source: "IPC s. 420" },
    summary: "IPC 420 -> BNS 318(4)",
    raw_json: { mapping_type: "renumbered_modified" },
    is_error: false,
    duration_ms: 28,
  });
  assert.equal(rpc.request.jsonrpc, "2.0");
  assert.equal(rpc.request.method, "tools/call");
  assert.deepEqual(rpc.request.params, { name: "compare_provisions", arguments: { source: "IPC s. 420" } });
  const result = rpc.response.result as Record<string, unknown>;
  assert.equal(result.isError, false);
  assert.equal(result.duration_ms, 28);
  assert.deepEqual(result.structuredContent, { mapping_type: "renumbered_modified" });
});

test("categorizeMcpTools groups all 15 canonical tools into 7 + 4 + 2 + 2", () => {
  const grouped = categorizeMcpTools(MCP_TOOLS_FALLBACK.items);
  assert.equal(grouped.all.length, 15);
  assert.equal(grouped.statutes.length, 7);
  assert.equal(grouped.judgments.length, 4);
  assert.equal(grouped.audit.length, 2);
  assert.equal(grouped.meta.length, 2);
});

test("coerceSchemaArgs coerces integers, booleans, arrays, and omits empty optional strings", () => {
  const args = coerceSchemaArgs(
    FALLBACK_TOOL_SCHEMAS.search_statutes,
    { query: "murder", act: "  ", limit: "10", as_of: "" },
    true,
  );
  assert.deepEqual(args, {
    query: "murder",
    limit: 10,
    commercial_safe_only: true,
  });

  const batchArgs = coerceSchemaArgs(FALLBACK_TOOL_SCHEMAS.get_provisions_batch, {
    citations: "IPC s.420, BNS s.318(4)\nBSA s.63",
    as_of: "",
  });
  assert.deepEqual(batchArgs, {
    citations: ["IPC s.420", "BNS s.318(4)", "BSA s.63"],
  });
});

test("buildBriefAuditPayload maps check_date, citations[], verify_quotes[], and commercial_safe_only", () => {
  const payload = buildBriefAuditPayload({
    text: "  Art. 21 and IPC s. 420  ",
    checkDate: "2026-12-05",
    commercialSafeOnly: true,
    citationsText: "BNS s.103, 2017 INSC 801",
    verifyQuotesText: "2017 INSC 801 | Privacy is intrinsic to life and liberty",
  });
  assert.deepEqual(payload, {
    commercial_safe_only: true,
    text: "Art. 21 and IPC s. 420",
    check_date: "2026-12-05",
    citations: ["BNS s.103", "2017 INSC 801"],
    verify_quotes: [{ citation: "2017 INSC 801", quote: "Privacy is intrinsic to life and liberty" }],
  });

  const href = buildCorpusHrefFromFinding({
    raw_citation: "IPC s. 420",
    canonical_record: { act: "IPC", ref: "420" },
  });
  assert.equal(href, "/corpus/?act=IPC&ref=420");
});

test("formatProvisionRef and formatValidityAlert render ProvisionRef objects cleanly without [object Object]", () => {
  assert.equal(
    formatProvisionRef({ act: "BNS", ref: "318(4)", kind: "section", title: "Cheating" }),
    "BNS s. 318(4) (Cheating)",
  );
  assert.equal(
    formatProvisionRef({ act: "Constitution", ref: "21", kind: "article" }),
    "Constitution Art. 21",
  );
  assert.equal(formatProvisionRef("BNSS s. 531"), "BNSS s. 531");

  const repealedText = formatValidityAlert({
    status: "repealed",
    replaced_by: [{ act: "BNS", ref: "318(4)", kind: "section", title: "Cheating" }],
    transitional_note: "BNSS s. 531 saves pre-July 2024 trials.",
  });
  assert.ok(!repealedText.includes("[object Object]"));
  assert.ok(repealedText.includes("Replaced by BNS s. 318(4) (Cheating)."));
  assert.ok(repealedText.includes("BNSS s. 531 saves pre-July 2024 trials."));

  const struckText = formatValidityAlert({
    status: "struck_down",
    invalidating_judgment: {
      case_name: "Shreya Singhal v. Union of India",
      neutral_citation: "2015 INSC 249",
      holding_summary: "Struck down in entirety under Art. 19(1)(a).",
    },
  });
  assert.ok(struckText.includes("Shreya Singhal v. Union of India (2015 INSC 249)"));
});

test("FALLBACK_TOOL_SCHEMAS align search_statutes, commercial_safe_only, and verify_quotes with backend", () => {
  const searchProps = FALLBACK_TOOL_SCHEMAS.search_statutes.properties as Record<string, unknown>;
  assert.equal("as_of" in searchProps, false);

  for (const toolName of [
    "browse_statute",
    "compare_provisions",
    "cross_reference",
    "get_provision_history",
    "corpus_status",
  ]) {
    const props = FALLBACK_TOOL_SCHEMAS[toolName].properties as Record<string, unknown>;
    assert.ok("commercial_safe_only" in props, `${toolName} should declare commercial_safe_only`);
  }

  const verifyProps = FALLBACK_TOOL_SCHEMAS.verify_citations.properties as Record<string, unknown>;
  assert.ok("verify_quotes" in verifyProps);

  assert.equal(FALLBACK_TOOL_SCHEMAS.get_provision.required, undefined);
  const getProvProps = FALLBACK_TOOL_SCHEMAS.get_provision.properties as Record<string, unknown>;
  for (const key of ["citation", "act", "ref", "section", "jurisdiction"]) {
    assert.ok(key in getProvProps, `get_provision should declare ${key}`);
  }

  assert.equal((searchProps.limit as { default?: number }).default, 10);
  const browseProps = FALLBACK_TOOL_SCHEMAS.browse_statute.properties as Record<string, { default?: number }>;
  assert.equal(browseProps.limit.default, 50);
  const searchJudgmentsProps = FALLBACK_TOOL_SCHEMAS.search_judgments.properties as Record<string, { default?: number }>;
  assert.equal(searchJudgmentsProps.limit.default, 10);
  assert.equal(FALLBACK_TOOL_SCHEMAS.search_judgments.required, undefined);
  const traceProps = FALLBACK_TOOL_SCHEMAS.trace_precedent.properties as Record<string, { default?: number }>;
  assert.equal(traceProps.limit.default, 15);
  assert.deepEqual(FALLBACK_TOOL_SCHEMAS.judgment_analytics.required, ["group_by"]);
});

test("extractSchemaFields resolves $defs/$ref enums inside anyOf and formatSchemaDefaultValue stringifies objects", () => {
  const schema = {
    $defs: {
      CourtTier: {
        type: "string",
        enum: ["supreme_court", "high_court", "tribunal"],
      },
    },
    properties: {
      court_tier: {
        anyOf: [{ $ref: "#/$defs/CourtTier" }, { type: "null" }],
        default: null,
        description: "Optional court tier",
      },
      filter_obj: {
        type: "object",
        default: { jurisdiction: "central" },
      },
    },
  };
  const fields = extractSchemaFields(schema);
  const tierField = fields.find((f) => f.key === "court_tier");
  assert.ok(tierField);
  assert.equal(tierField!.type, "string");
  assert.deepEqual(tierField!.enumValues, ["supreme_court", "high_court", "tribunal"]);

  const objField = fields.find((f) => f.key === "filter_obj");
  assert.ok(objField);
  const formatted = formatSchemaDefaultValue(objField!.defaultValue);
  assert.equal(formatted, '{"jurisdiction":"central"}');
  assert.ok(!formatted.includes("[object Object]"));
});

test("validateSchemaArgs and coerceSchemaArgs enforce strict integer parsing without truncation", () => {
  assert.equal(validateSchemaArgs(FALLBACK_TOOL_SCHEMAS.search_statutes, { limit: "12abc" })?.includes("limit"), true);
  assert.equal(validateSchemaArgs(FALLBACK_TOOL_SCHEMAS.search_statutes, { limit: "12.5" })?.includes("limit"), true);
  assert.equal(validateSchemaArgs(FALLBACK_TOOL_SCHEMAS.search_statutes, { limit: "-5" }), null);

  const coercedBad = coerceSchemaArgs(FALLBACK_TOOL_SCHEMAS.search_statutes, {
    query: "murder",
    limit: "12abc",
  });
  assert.deepEqual(coercedBad, { query: "murder" });
});

test("parseVerifyQuotesInput validates JSON and pipe-delimited inputs and supports standalone verify_quotes", () => {
  const validLines = parseVerifyQuotesInput("2017 INSC 801 | Privacy is intrinsic to life\nIPC s. 420 | Cheating");
  assert.equal(validLines.error, null);
  assert.equal(validLines.quotes.length, 2);

  const validJson = parseVerifyQuotesInput('[{"citation":"2017 INSC 801","quote":"Privacy is intrinsic"}]');
  assert.equal(validJson.error, null);
  assert.deepEqual(validJson.quotes, [{ citation: "2017 INSC 801", quote: "Privacy is intrinsic" }]);

  const badJson = parseVerifyQuotesInput('[{"citation": "2017 INSC 801"}');
  assert.ok(badJson.error && /JSON is invalid/i.test(badJson.error));
  assert.equal(badJson.quotes.length, 0);

  const missingQuoteField = parseVerifyQuotesInput('[{"citation": "2017 INSC 801"}]');
  assert.ok(missingQuoteField.error);

  const missingPipe = parseVerifyQuotesInput("2017 INSC 801 Privacy is intrinsic");
  assert.ok(missingPipe.error && /citation \| verbatim quote/i.test(missingPipe.error));

  const standalonePayload = buildBriefAuditPayload({
    verifyQuotesText: "2017 INSC 801 | Privacy is intrinsic to life",
  });
  assert.deepEqual(standalonePayload, {
    commercial_safe_only: false,
    verify_quotes: [{ citation: "2017 INSC 801", quote: "Privacy is intrinsic to life" }],
  });
});

test("fetchJson and postJson retry once on 502/503/504 and transient network errors", async () => {
  const originalFetch = globalThis.fetch;
  try {
    let getCalls = 0;
    globalThis.fetch = (async () => {
      getCalls++;
      if (getCalls === 1) {
        return new Response("Bad Gateway", { status: 502, statusText: "Bad Gateway" });
      }
      return new Response(JSON.stringify({ items: [], total: 0 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }) as typeof fetch;

    const tools = await fetchJson<{ items: unknown[]; total: number }>("/api/tools", { retryDelayMs: 0 });
    assert.equal(getCalls, 2);
    assert.equal(tools.total, 0);

    let netCalls = 0;
    globalThis.fetch = (async () => {
      netCalls++;
      if (netCalls === 1) {
        throw new TypeError("Failed to fetch");
      }
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }) as typeof fetch;

    const postRes = await postJson<{ ok: boolean }>(
      "/api/mcp-preview/call",
      { tool: "corpus_status", arguments: {} },
      { retryDelayMs: 0 },
    );
    assert.equal(netCalls, 2);
    assert.equal(postRes.ok, true);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("fetchJson and postJson never retry 4xx errors or caller AbortError", async () => {
  const originalFetch = globalThis.fetch;
  try {
    let clientErrCalls = 0;
    globalThis.fetch = (async () => {
      clientErrCalls++;
      return new Response(JSON.stringify({ detail: "Invalid query" }), {
        status: 422,
        statusText: "Unprocessable Entity",
        headers: { "Content-Type": "application/json" },
      });
    }) as typeof fetch;

    await assert.rejects(
      () => postJson("/api/audit-brief", { text: "bad" }, { retryDelayMs: 0 }),
      /Invalid query/,
    );
    assert.equal(clientErrCalls, 1, "4xx must not be retried");

    let abortCalls = 0;
    const ac = new AbortController();
    globalThis.fetch = (async (_input, init) => {
      abortCalls++;
      assert.ok(init?.signal);
      ac.abort();
      throw new DOMException("Aborted", "AbortError");
    }) as typeof fetch;

    await assert.rejects(
      () => postJson("/api/mcp-preview/call", { tool: "corpus_status" }, { signal: ac.signal, retryDelayMs: 0 }),
      (err: Error) => err.name === "AbortError",
    );
    assert.equal(abortCalls, 1, "caller AbortError must not be retried");
  } finally {
    globalThis.fetch = originalFetch;
  }
});


test("postJson and fetchJson abort retry backoff immediately when caller AbortSignal fires", async () => {
  const originalFetch = globalThis.fetch;
  let calls = 0;
  const ac = new AbortController();
  globalThis.fetch = (async () => {
    calls += 1;
    setTimeout(() => ac.abort(new DOMException("Aborted", "AbortError")), 10);
    return new Response(JSON.stringify({ detail: "Upstream busy" }), {
      status: 503,
      headers: { "Content-Type": "application/json", "Retry-After": "30" },
    });
  }) as typeof fetch;

  try {
    const start = Date.now();
    await assert.rejects(
      () => postJson("/api/corpus/audit-citations", { text: "IPC 302" }, { signal: ac.signal }),
      (err: unknown) => err instanceof DOMException && err.name === "AbortError",
    );
    const elapsed = Date.now() - start;
    assert.equal(calls, 1);
    assert.ok(elapsed < 1000, `expected immediate abort instead of 30s backoff, got ${elapsed}ms`);

    const ac2 = new AbortController();
    let getCalls = 0;
    globalThis.fetch = (async () => {
      getCalls += 1;
      setTimeout(() => ac2.abort(new DOMException("Aborted", "AbortError")), 10);
      return new Response("busy", { status: 503 });
    }) as typeof fetch;
    await assert.rejects(
      () => fetchJson("/api/corpus/status", { signal: ac2.signal }),
      (err: unknown) => err instanceof DOMException && err.name === "AbortError",
    );
    assert.equal(getCalls, 1);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("fetchJson parses JSON error body preserving code, error, message, and detail", async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = (async () =>
      new Response(JSON.stringify({ code: "invalid_filter", detail: "bad court code" }), {
        status: 400,
        statusText: "Bad Request",
        headers: { "Content-Type": "application/json" },
      })) as typeof fetch;

    await assert.rejects(
      () => fetchJson("/api/judgments?court=BAD", { retryDelayMs: 0 }),
      (err: unknown) =>
        err instanceof Error &&
        err.message === "invalid_filter: bad court code" &&
        (err as { code?: string }).code === "invalid_filter",
    );

    globalThis.fetch = (async () =>
      new Response(JSON.stringify({ message: "rate_limited", detail: "too many requests" }), {
        status: 429,
        statusText: "Too Many Requests",
        headers: { "Content-Type": "application/json" },
      })) as typeof fetch;

    await assert.rejects(
      () => fetchJson("/api/acts", { retryDelayMs: 0 }),
      /rate_limited: too many requests/,
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});
