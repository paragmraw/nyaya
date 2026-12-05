"use client";

// Tool-call chips + expandable result panel for an assistant message.
// Reads structured tool_result fields (raw_json, is_error, duration_ms)
// directly rather than parsing human prose summary strings.

import { useEffect, useRef, useState } from "react";
import type { ChatToolEvent } from "@/lib";
import { buildJsonRpcPreview, formatDurationMs } from "@/lib/chat/studio-helpers";

// Build a compact label for a tool chip, showing the most relevant arg.
function toolArgsLabel(name: string, args?: Record<string, unknown>): string {
  if (!args) return name;
  const act = args.act || args.act_short_name;
  const section = args.section_number || args.article_number || args.section || args.ref;
  const source = args.source;
  const identifier = args.identifier || args.citation;
  const query = args.query;
  if (typeof source === "string" && source) return `${name}(${source})`;
  if (typeof identifier === "string" && identifier) return `${name}(${identifier})`;
  if (act && section) return `${name}(${act} s.${section})`;
  if (query) {
    // Cap at 30 chars, but avoid cutting mid-word: when truncating, drop the
    // trailing partial word so the label reads cleanly with the ellipsis.
    const q = String(query);
    const shown = q.length > 30 ? `${q.slice(0, 30).replace(/\s+\S*$/, "")}…` : q;
    return `${name}("${shown}")`;
  }
  if (act) return `${name}(${act})`;
  if (section) return `${name}(s.${section})`;
  return name;
}

// Render a tool-result value as a compact, readable string.
function formatToolValue(v: unknown): string {
  if (v == null) return "N/A";
  if (typeof v === "string") return v;
  if (typeof v === "number" || typeof v === "boolean") return String(v);
  try {
    return JSON.stringify(v);
  } catch {
    return String(v);
  }
}

// ToolChip: an interactive pill for a single tool call.
//  - running -> animated spinner, non-interactive
//  - done + detail -> clickable, expands formatted + JSON-RPC 2.0 panel
function ToolChipView({
  tool,
  isOpen,
  onToggle,
}: {
  tool: ChatToolEvent;
  isOpen: boolean;
  onToggle: () => void;
}) {
  const isRunning = tool.state === "start";
  const hasDetail =
    !isRunning &&
    (Boolean(tool.summary) || tool.raw_json !== undefined || Boolean(tool.jsonrpc_response));
  const durationText = formatDurationMs(tool.duration_ms);
  return (
    <button
      type="button"
      className={`tool-chip ${isRunning ? "running" : "done"}${tool.is_error ? " error" : ""}${isOpen ? " open" : ""}`}
      onClick={hasDetail ? onToggle : undefined}
      disabled={isRunning || !hasDetail}
      aria-expanded={hasDetail ? isOpen : undefined}
      aria-label={`Tool ${tool.name}${isRunning ? " (running)" : tool.is_error ? " (error)" : " (complete)"}`}
    >
      <span className="tool-chip-icon" aria-hidden="true">
        {isRunning ? (
          <span className="tool-chip-spinner" />
        ) : tool.is_error ? (
          <svg viewBox="0 0 24 24" width="10" height="10" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round">
            <path d="M18 6 6 18M6 6l12 12" />
          </svg>
        ) : (
          <svg viewBox="0 0 24 24" width="10" height="10" fill="none" stroke="currentColor" strokeWidth="3.5" strokeLinecap="round" strokeLinejoin="round">
            <path d="M5 12l5 5L20 6" />
          </svg>
        )}
      </span>
      <span className="tool-chip-name">{toolArgsLabel(tool.name, tool.args)}</span>
      {durationText && <span className="tool-chip-ms">{durationText}</span>}
      {hasDetail && (
        <span className="tool-chip-caret" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="9" height="9" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
            <path d="M6 9l6 6 6-6" />
          </svg>
        </span>
      )}
    </button>
  );
}

// ToolResultPanel: expandable inspector with Formatted vs Raw JSON-RPC 2.0 toggle
// and copy button, reading tool.raw_json directly without JSON.parse(tool.summary).
function ToolResultPanel({ tool, onClose }: { tool: ChatToolEvent; onClose: () => void }) {
  const [viewMode, setViewMode] = useState<"formatted" | "raw">("formatted");
  const [copied, setCopied] = useState(false);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    };
  }, []);

  const durationText = formatDurationMs(tool.duration_ms);
  const structuredObj =
    tool.raw_json && typeof tool.raw_json === "object" && !Array.isArray(tool.raw_json)
      ? (tool.raw_json as Record<string, unknown>)
      : null;
  const entries = structuredObj ? Object.entries(structuredObj) : [];
  const rpcPayload = buildJsonRpcPreview(tool);
  const copySource =
    viewMode === "raw"
      ? JSON.stringify(rpcPayload, null, 2)
      : tool.raw_json !== undefined
        ? JSON.stringify(tool.raw_json, null, 2)
        : tool.summary || "";

  const handleCopy = async () => {
    try {
      await navigator.clipboard?.writeText(copySource);
    } catch {
      /* clipboard blocked */
    }
    setCopied(true);
    if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    copyTimerRef.current = setTimeout(() => setCopied(false), 1400);
  };

  return (
    <div
      className={`tool-panel${tool.is_error ? " is-error" : ""}`}
      role="region"
      aria-label={`${tool.name} result`}
    >
      <div className="tool-panel-head">
        <div className="tool-panel-title-wrap">
          <span className="tool-panel-title">
            {tool.name}
            {durationText ? ` · ${durationText}` : " · result"}
          </span>
          {tool.is_error && <span className="tool-error-badge">error</span>}
        </div>
        <div className="tool-panel-actions">
          <button
            type="button"
            className={`tool-view-btn${viewMode === "formatted" ? " active" : ""}`}
            aria-pressed={viewMode === "formatted"}
            onClick={() => setViewMode("formatted")}
          >
            Formatted
          </button>
          <button
            type="button"
            className={`tool-view-btn${viewMode === "raw" ? " active" : ""}`}
            aria-pressed={viewMode === "raw"}
            onClick={() => setViewMode("raw")}
          >
            Raw JSON-RPC 2.0
          </button>
          <button type="button" className="tool-copy-btn" onClick={handleCopy}>
            {copied ? "Copied" : "Copy"}
          </button>
          <button type="button" className="tool-panel-close" onClick={onClose} aria-label="Collapse">
            <svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M6 6l12 12M18 6L6 18" />
            </svg>
          </button>
        </div>
      </div>

      {viewMode === "raw" ? (
        <pre className="tool-panel-raw tool-panel-pre">{JSON.stringify(rpcPayload, null, 2)}</pre>
      ) : (
        <div className="tool-panel-body">
          {tool.summary && (
            <div className="tool-panel-summary">
              <strong>summary:</strong> {tool.summary}
            </div>
          )}
          {tool.args && Object.keys(tool.args).length > 0 && (
            <div className="tool-panel-args">
              <strong>args:</strong> <code>{JSON.stringify(tool.args)}</code>
            </div>
          )}
          {entries.length > 0 ? (
            <dl className="tool-panel-fields">
              {entries.map(([k, v]) => (
                <div key={k} className="tool-field">
                  <dt>{k}</dt>
                  <dd>{formatToolValue(v)}</dd>
                </div>
              ))}
            </dl>
          ) : tool.raw_json !== undefined ? (
            <pre className="tool-panel-raw">{JSON.stringify(tool.raw_json, null, 2)}</pre>
          ) : null}
        </div>
      )}
    </div>
  );
}

// The chips row for one assistant message, plus the single expanded panel.
// Shown above content for prominence during streaming.
export default function ToolChips({ tools }: { tools: ChatToolEvent[] }) {
  const [expanded, setExpanded] = useState<string | null>(null);
  if (tools.length === 0) return null;
  return (
    <div className="tools" aria-label="Tool calls">
      <div className="tool-chips">
        {tools.map((t) => (
          <ToolChipView
            key={t.id}
            tool={t}
            isOpen={expanded === t.id}
            onToggle={() => setExpanded((cur) => (cur === t.id ? null : t.id))}
          />
        ))}
      </div>
      {expanded && (() => {
        const t = tools.find((x) => x.id === expanded);
        if (!t) return null;
        return <ToolResultPanel tool={t} onClose={() => setExpanded(null)} />;
      })()}
    </div>
  );
}