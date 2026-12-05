"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { MCP_TOOLS_FALLBACK, useTools, type McpCallResponse, type ToolInfo } from "@/lib";
import {
  FALLBACK_TOOL_SCHEMAS,
  TOOL_CATEGORIES,
  TOOL_PRESETS,
  buildJsonRpcPreview,
  categorizeMcpTools,
  coerceSchemaArgs,
  extractSchemaFields,
  formatDurationMs,
  formatSchemaDefaultValue,
  validateSchemaArgs,
  type ToolCategoryId,
} from "@/lib/chat/studio-helpers";
import { api } from "@/lib/api";

function isAbortError(err: unknown): boolean {
  return Boolean(err && typeof err === "object" && (err as { name?: unknown }).name === "AbortError");
}

function getInitialValuesForTool(toolName: string, schema?: Record<string, unknown>): Record<string, string | boolean> {
  const preset = TOOL_PRESETS[toolName] ?? {};
  const fields = extractSchemaFields(schema);
  const initial: Record<string, string | boolean> = {};
  for (const f of fields) {
    if (f.key === "commercial_safe_only") continue;
    if (preset[f.key] !== undefined) {
      initial[f.key] = preset[f.key];
    } else if (f.type === "boolean") {
      initial[f.key] = typeof f.defaultValue === "boolean" ? f.defaultValue : false;
    } else if (f.defaultValue !== undefined && f.defaultValue !== null) {
      initial[f.key] = formatSchemaDefaultValue(f.defaultValue);
    } else {
      initial[f.key] = "";
    }
  }
  return initial;
}

function formatResultValue(val: unknown): string {
  if (val == null) return "N/A";
  if (typeof val === "string") return val;
  if (typeof val === "number" || typeof val === "boolean") return String(val);
  try {
    return JSON.stringify(val, null, 2);
  } catch {
    return String(val);
  }
}

export default function DirectMcpRunnerTab({ initialTool = "compare_provisions" }: { initialTool?: string }) {
  const { data: toolsData } = useTools(MCP_TOOLS_FALLBACK);

  const tools = useMemo<ToolInfo[]>(() => {
    const base = toolsData?.items && toolsData.items.length > 0 ? toolsData.items : MCP_TOOLS_FALLBACK.items;
    return base.map((t) => ({
      ...t,
      input_schema: t.input_schema ?? FALLBACK_TOOL_SCHEMAS[t.name],
    }));
  }, [toolsData]);

  const grouped = useMemo(() => categorizeMcpTools(tools), [tools]);

  const [category, setCategory] = useState<ToolCategoryId>("all");
  const [selectedToolName, setSelectedToolName] = useState<string>(initialTool);
  const [commercialSafeOnly, setCommercialSafeOnly] = useState(false);
  const [valuesByTool, setValuesByTool] = useState<Record<string, Record<string, string | boolean>>>({});
  const [running, setRunning] = useState(false);
  const [runError, setRunError] = useState<string | null>(null);
  const [response, setResponse] = useState<McpCallResponse | null>(null);
  const [lastArgs, setLastArgs] = useState<Record<string, unknown>>({});
  const [viewMode, setViewMode] = useState<"formatted" | "raw">("formatted");
  const [copied, setCopied] = useState(false);
  const abortRef = useRef<AbortController | null>(null);
  const runSeqRef = useRef(0);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const filteredTools = grouped[category].length > 0 ? grouped[category] : grouped.all;

  const activeTool = useMemo(() => {
    return (
      filteredTools.find((t) => t.name === selectedToolName) ??
      tools.find((t) => t.name === selectedToolName) ??
      filteredTools[0] ??
      tools[0]
    );
  }, [filteredTools, tools, selectedToolName]);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, [activeTool?.name]);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    };
  }, []);

  const activeSchema = activeTool?.input_schema ?? FALLBACK_TOOL_SCHEMAS[activeTool?.name ?? ""];
  const fields = useMemo(() => extractSchemaFields(activeSchema), [activeSchema]);
  const visibleFields = useMemo(() => fields.filter((f) => f.key !== "commercial_safe_only"), [fields]);
  const supportsCommercialSafe = useMemo(
    () => fields.some((f) => f.key === "commercial_safe_only"),
    [fields],
  );

  const currentValues = useMemo(() => {
    if (!activeTool) return {};
    return valuesByTool[activeTool.name] ?? getInitialValuesForTool(activeTool.name, activeSchema);
  }, [activeTool, activeSchema, valuesByTool]);

  const selectTool = (nextName: string) => {
    if (nextName === selectedToolName) return;
    abortRef.current?.abort();
    abortRef.current = null;
    ++runSeqRef.current;
    setRunning(false);
    setRunError(null);
    setSelectedToolName(nextName);
  };

  const handleCategoryChange = (nextCat: ToolCategoryId) => {
    setCategory(nextCat);
    const list = grouped[nextCat];
    if (list.length > 0 && !list.some((t) => t.name === selectedToolName)) {
      selectTool(list[0].name);
    }
  };

  const handleFieldChange = (key: string, val: string | boolean) => {
    if (!activeTool) return;
    setValuesByTool((prev) => ({
      ...prev,
      [activeTool.name]: {
        ...(prev[activeTool.name] ?? getInitialValuesForTool(activeTool.name, activeSchema)),
        [key]: val,
      },
    }));
  };

  const handleResetPreset = () => {
    if (!activeTool) return;
    setValuesByTool((prev) => ({
      ...prev,
      [activeTool.name]: getInitialValuesForTool(activeTool.name, activeSchema),
    }));
  };

  const handleRun = useCallback(async () => {
    if (!activeTool || running) return;
    const validationError = validateSchemaArgs(activeSchema, currentValues);
    if (validationError) {
      setRunError(validationError);
      return;
    }
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const seq = ++runSeqRef.current;
    const args = coerceSchemaArgs(activeSchema, currentValues, commercialSafeOnly);
    setRunning(true);
    setRunError(null);
    setLastArgs(args);
    try {
      const res = await api.callMcpTool(activeTool.name, args, { signal: controller.signal });
      if (seq !== runSeqRef.current || controller.signal.aborted) return;
      setResponse(res);
    } catch (err) {
      if (isAbortError(err) || controller.signal.aborted || seq !== runSeqRef.current) return;
      setRunError(err instanceof Error ? err.message : "Failed to run MCP tool.");
    } finally {
      if (seq === runSeqRef.current) {
        abortRef.current = null;
        setRunning(false);
      }
    }
  }, [activeTool, activeSchema, commercialSafeOnly, currentValues, running]);

  const rpcPreview = useMemo(() => {
    if (!response) return null;
    return buildJsonRpcPreview({
      name: response.tool,
      args: lastArgs,
      summary: response.summary,
      raw_json: response.result,
      is_error: response.is_error,
      duration_ms: response.duration_ms,
      jsonrpc_request: response.jsonrpc_request,
      jsonrpc_response: response.jsonrpc_response,
    });
  }, [response, lastArgs]);

  const copyPayload = useMemo(() => {
    if (!response) return "";
    if (viewMode === "raw" && rpcPreview) return JSON.stringify(rpcPreview, null, 2);
    return JSON.stringify(response.result ?? response, null, 2);
  }, [response, rpcPreview, viewMode]);

  const handleCopy = async () => {
    if (!copyPayload) return;
    try {
      await navigator.clipboard?.writeText(copyPayload);
    } catch {
      /* ignore */
    }
    setCopied(true);
    if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    copyTimerRef.current = setTimeout(() => setCopied(false), 1400);
  };

  const durationText = formatDurationMs(response?.duration_ms);
  const structuredEntries =
    response?.result && typeof response.result === "object" && !Array.isArray(response.result)
      ? Object.entries(response.result as Record<string, unknown>)
      : [];

  return (
    <div className="mcp-tab-view">
      <div className="studio-scroll">
        {/* Category Filter Pills */}
        <div className="filter-bar studio-cat-bar" role="group" aria-label="Filter MCP tools by category">
          <button
            type="button"
            className={`filter-chip${category === "all" ? " active" : ""}`}
            onClick={() => handleCategoryChange("all")}
          >
            All ({grouped.all.length})
          </button>
          {TOOL_CATEGORIES.map((cat) => (
            <button
              key={cat.id}
              type="button"
              className={`filter-chip${category === cat.id ? " active" : ""}`}
              onClick={() => handleCategoryChange(cat.id)}
            >
              {cat.label} ({grouped[cat.id].length})
            </button>
          ))}
        </div>

        {/* Tool Picker & Schema Form */}
        <div className="studio-card">
          <div className="runner-select-row">
            <div className="runner-select-col">
              <label htmlFor="runner-tool-select" className="studio-label">
                MCP Tool ({filteredTools.length} shown · {tools.length} total)
              </label>
              <select
                id="runner-tool-select"
                className="studio-select"
                value={activeTool?.name ?? ""}
                onChange={(e) => selectTool(e.target.value)}
              >
                {filteredTools.map((t) => (
                  <option key={t.name} value={t.name}>
                    {t.name}
                  </option>
                ))}
              </select>
            </div>
            {supportsCommercialSafe && (
              <label className="studio-check-pill">
                <input
                  type="checkbox"
                  checked={commercialSafeOnly}
                  onChange={(e) => setCommercialSafeOnly(e.target.checked)}
                />
                <span>Commercial-safe only</span>
              </label>
            )}
          </div>

          {activeTool?.description && (
            <p className="studio-help">{activeTool.description.split("\n")[0]}</p>
          )}

          {visibleFields.length > 0 ? (
            <div className="runner-params-grid">
              {visibleFields.map((field) => {
                const val = currentValues[field.key];
                const inputId = `runner-arg-${field.key}`;
                if (field.type === "boolean") {
                  return (
                    <label key={field.key} htmlFor={inputId} className="studio-check-field">
                      <input
                        id={inputId}
                        type="checkbox"
                        checked={Boolean(val)}
                        onChange={(e) => handleFieldChange(field.key, e.target.checked)}
                      />
                      <span>
                        <code>{field.key}</code>
                        {field.description ? ` (${field.description})` : ""}
                      </span>
                    </label>
                  );
                }
                if (field.enumValues && field.enumValues.length > 0) {
                  return (
                    <div key={field.key} className="studio-field">
                      <label htmlFor={inputId} className="studio-label">
                        {field.key}
                        {field.required ? " *" : ""}
                      </label>
                      <select
                        id={inputId}
                        className="studio-select"
                        value={typeof val === "string" ? val : ""}
                        onChange={(e) => handleFieldChange(field.key, e.target.value)}
                      >
                        <option value="">(default)</option>
                        {field.enumValues.map((opt) => (
                          <option key={opt} value={opt}>
                            {opt}
                          </option>
                        ))}
                      </select>
                    </div>
                  );
                }
                if (field.key === "text") {
                  return (
                    <div key={field.key} className="studio-field studio-field-wide">
                      <label htmlFor={inputId} className="studio-label">
                        {field.key}
                        {field.required ? " *" : ""}
                      </label>
                      <textarea
                        id={inputId}
                        rows={3}
                        className="studio-textarea"
                        placeholder={field.description || field.key}
                        value={typeof val === "string" ? val : ""}
                        onChange={(e) => handleFieldChange(field.key, e.target.value)}
                      />
                    </div>
                  );
                }
                return (
                  <div key={field.key} className="studio-field">
                    <label htmlFor={inputId} className="studio-label">
                      {field.key}
                      {field.required ? " *" : ""}
                    </label>
                    <input
                      id={inputId}
                      type={field.type === "integer" || field.type === "number" ? "number" : "text"}
                      className="studio-input"
                      placeholder={
                        field.type === "array"
                          ? "Comma-separated values"
                          : field.description || field.key
                      }
                      value={typeof val === "string" ? val : ""}
                      onChange={(e) => handleFieldChange(field.key, e.target.value)}
                    />
                  </div>
                );
              })}
            </div>
          ) : (
            <p className="studio-help">This tool takes no required parameters.</p>
          )}

          <div className="studio-action-bar">
            <span className="studio-endpoint-note">
              Calls <code>POST /api/mcp-preview/call</code> -&gt; FastMCP
            </span>
            <div className="studio-btn-group">
              <button type="button" className="btn btn-secondary studio-btn-sm" onClick={handleResetPreset}>
                Reset preset
              </button>
              <button
                type="button"
                className="btn btn-primary studio-btn-sm"
                disabled={running || !activeTool}
                onClick={() => void handleRun()}
              >
                {running ? "Running…" : "Run MCP Tool"}
              </button>
            </div>
          </div>
        </div>

        {/* Execution Output */}
        {runError && (
          <div className="studio-error-banner" role="alert">
            {runError}
          </div>
        )}

        <div className="studio-card studio-output-card">
          <div className="studio-output-head">
            <div className="studio-output-title-wrap">
              <span className="studio-output-title">{response?.tool ?? activeTool?.name ?? "output"}</span>
              {durationText && <span className="studio-ms-pill">{durationText}</span>}
              {response?.is_error && <span className="tool-error-badge">error</span>}
            </div>
            <div className="studio-output-actions">
              <button
                type="button"
                className={`mcp-tab${viewMode === "formatted" ? " active" : ""}`}
                aria-pressed={viewMode === "formatted"}
                onClick={() => setViewMode("formatted")}
              >
                Formatted
              </button>
              <button
                type="button"
                className={`mcp-tab${viewMode === "raw" ? " active" : ""}`}
                aria-pressed={viewMode === "raw"}
                onClick={() => setViewMode("raw")}
              >
                Raw JSON-RPC 2.0
              </button>
              {response && (
                <button type="button" className="mcp-copy" onClick={() => void handleCopy()}>
                  {copied ? "Copied" : "Copy"}
                </button>
              )}
            </div>
          </div>

          <div className="studio-output-body" aria-live="polite">
            {!response ? (
              <p className="studio-empty">
                Select any of the 15 FastMCP tools above and click <strong>Run MCP Tool</strong> to inspect deterministic JSON output without an LLM.
              </p>
            ) : viewMode === "raw" && rpcPreview ? (
              <pre className="studio-pre">{JSON.stringify(rpcPreview, null, 2)}</pre>
            ) : (
              <div className="studio-formatted-out">
                {response.summary && (
                  <div className="tool-panel-summary">
                    <strong>summary:</strong> {response.summary}
                  </div>
                )}
                {structuredEntries.length > 0 ? (
                  <dl className="studio-kv">
                    {structuredEntries.map(([k, v]) => (
                      <div key={k} className="studio-kv-row">
                        <dt>{k}</dt>
                        <dd>
                          {typeof v === "object" && v !== null ? (
                            <pre className="studio-pre studio-pre-inline">{formatResultValue(v)}</pre>
                          ) : (
                            formatResultValue(v)
                          )}
                        </dd>
                      </div>
                    ))}
                  </dl>
                ) : (
                  <pre className="studio-pre">{formatResultValue(response.result)}</pre>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
