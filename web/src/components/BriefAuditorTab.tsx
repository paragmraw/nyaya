"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { BriefAuditFinding, BriefAuditPayload, BriefAuditResponse } from "@/lib";
import { api } from "@/lib/api";
import {
  AUDITOR_MAX_CHARS,
  SAMPLE_AUDIT_BRIEF,
  buildBriefAuditPayload,
  buildCorpusHrefFromFinding,
  buildJsonRpcPreview,
  formatDurationMs,
  formatValidityAlert,
  parseVerifyQuotesInput,
} from "@/lib/chat/studio-helpers";

function isAbortError(err: unknown): boolean {
  return Boolean(err && typeof err === "object" && (err as { name?: unknown }).name === "AbortError");
}

function formatCandidateLabel(cand: Record<string, unknown>): string {
  const title = typeof cand.title === "string" ? cand.title.trim() : "";
  const neutral = typeof cand.neutral_citation === "string" ? cand.neutral_citation.trim() : "";
  const reporter =
    Array.isArray(cand.reporter_citations) && typeof cand.reporter_citations[0] === "string"
      ? cand.reporter_citations[0].trim()
      : "";
  const caseId = typeof cand.case_id === "string" ? cand.case_id.trim() : "";
  const court = typeof cand.court === "string" ? cand.court.trim() : "";
  const date = typeof cand.decision_date === "string" ? cand.decision_date.trim() : "";
  const cite = neutral || reporter || caseId;
  const parts = [title, cite, court, date].filter(Boolean);
  return parts.length > 0 ? parts.join(" · ") : JSON.stringify(cand);
}

const STATUS_BADGE_CLASS: Record<string, string> = {
  VERIFIED: "audit-pill ok",
  QUOTE_VERIFIED: "audit-pill ok",
  VERIFIED_REPEALED: "audit-pill warn",
  VERIFIED_STRUCK_DOWN_OR_READ_DOWN: "audit-pill err",
  QUOTE_MISMATCH: "audit-pill err",
  COMMERCIAL_LICENSE_BLOCKED: "audit-pill err",
  NOT_FOUND_IN_CORPUS: "audit-pill muted",
  INVALID_STATUTORY_REF: "audit-pill muted",
  AMBIGUOUS: "audit-pill warn",
};

function FindingCard({ finding }: { finding: BriefAuditFinding }) {
  const corpusHref = buildCorpusHrefFromFinding(finding);
  const pillClass = STATUS_BADGE_CLASS[finding.status] ?? "audit-pill muted";
  const rec = finding.canonical_record;
  const recLabel = rec
    ? [
        typeof rec.act === "string" ? rec.act : null,
        typeof rec.ref === "string" ? `s. ${rec.ref}` : null,
        typeof rec.title === "string" ? rec.title : null,
        typeof rec.neutral_citation === "string" ? rec.neutral_citation : null,
        typeof rec.court === "string" ? rec.court : null,
      ]
        .filter(Boolean)
        .join(" · ")
    : null;

  const validityStatus = finding.validity?.status;
  const validityText = formatValidityAlert(finding.validity);
  const hasValidityAlert =
    finding.status === "VERIFIED_REPEALED" ||
    finding.status === "VERIFIED_STRUCK_DOWN_OR_READ_DOWN" ||
    (validityStatus && validityStatus !== "in_force");

  return (
    <div className="audit-finding">
      <div className="af-head">
        <div className="af-cite-wrap">
          <code className="af-cite">{finding.raw_citation}</code>
          <span className={pillClass}>{finding.status}</span>
        </div>
        {corpusHref && (
          <a href={corpusHref} className="af-corpus-link">
            View in Corpus →
          </a>
        )}
      </div>

      {recLabel && <div className="af-canonical">{recLabel}</div>}

      {hasValidityAlert && finding.validity && (
        <div className="af-validity-alert">
          <strong>Validity ({validityStatus || finding.status}):</strong>{" "}
          {validityText || "Check statutory transition or judicial status in the corpus."}
        </div>
      )}

      {finding.coverage_note && <p className="af-note">{finding.coverage_note}</p>}

      {finding.matched_excerpt && (
        <blockquote className="af-excerpt">
          {finding.matched_para_num != null && (
            <span className="af-para">Para {finding.matched_para_num}: </span>
          )}
          {finding.matched_excerpt}
        </blockquote>
      )}

      {Array.isArray(finding.candidates) && finding.candidates.length > 0 && (
        <div className="af-candidates">
          <div className="af-candidates-title">
            Candidate matches ({finding.candidates.length}):
          </div>
          <ul className="af-candidates-list">
            {finding.candidates.map((cand, idx) => (
              <li key={idx}>{formatCandidateLabel(cand)}</li>
            ))}
          </ul>
        </div>
      )}

      {(finding.cited_by_count != null || finding.provenance) && (
        <div className="af-meta">
          {finding.cited_by_count != null && (
            <span>
              Cited by {finding.cited_by_count}
              {finding.cited_by_larger_bench_count != null
                ? ` (${finding.cited_by_larger_bench_count} larger bench)`
                : ""}{" "}
              · unverified_automated
            </span>
          )}
          {finding.provenance?.license_spdx && (
            <span
              className={`badge-commercial ${
                finding.provenance.commercial_safe === false ? "badge-nc" : "badge-safe"
              }`}
            >
              {finding.provenance.license_spdx}
            </span>
          )}
        </div>
      )}
    </div>
  );
}

export default function BriefAuditorTab({
  text: controlledText,
  onTextChange,
}: {
  text?: string;
  onTextChange?: (next: string) => void;
}) {
  const [uncontrolledText, setUncontrolledText] = useState<string>(SAMPLE_AUDIT_BRIEF);
  const text = controlledText !== undefined ? controlledText : uncontrolledText;
  const setText = useCallback(
    (next: string) => {
      if (onTextChange) onTextChange(next);
      else setUncontrolledText(next);
    },
    [onTextChange],
  );
  const [checkDate, setCheckDate] = useState<string>("");
  const [commercialSafeOnly, setCommercialSafeOnly] = useState(false);
  const [citationsText, setCitationsText] = useState<string>("");
  const [verifyQuotesText, setVerifyQuotesText] = useState<string>("");
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<BriefAuditResponse | null>(null);
  const [lastPayload, setLastPayload] = useState<BriefAuditPayload | null>(null);
  const [viewMode, setViewMode] = useState<"formatted" | "raw">("formatted");
  const [copied, setCopied] = useState(false);
  const abortRef = useRef<AbortController | null>(null);
  const runSeqRef = useRef(0);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    };
  }, []);

  const runAuditWith = useCallback(
    async (payload: BriefAuditPayload) => {
      if (
        !payload.text &&
        (!payload.citations || payload.citations.length === 0) &&
        (!payload.verify_quotes || payload.verify_quotes.length === 0)
      ) {
        return;
      }
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      const seq = ++runSeqRef.current;
      setRunning(true);
      setError(null);
      setLastPayload(payload);
      try {
        const res = await api.auditBrief(payload, { signal: controller.signal });
        if (seq !== runSeqRef.current || controller.signal.aborted) return;
        setResult(res);
      } catch (err) {
        if (isAbortError(err) || controller.signal.aborted || seq !== runSeqRef.current) return;
        setError(err instanceof Error ? err.message : "Failed to audit brief.");
      } finally {
        if (seq === runSeqRef.current) {
          abortRef.current = null;
          setRunning(false);
        }
      }
    },
    [],
  );

  const handleAudit = () => {
    if (running) return;
    const quoteCheck = parseVerifyQuotesInput(verifyQuotesText);
    if (quoteCheck.error) {
      setError(quoteCheck.error);
      return;
    }
    const payload = buildBriefAuditPayload({
      text,
      checkDate,
      commercialSafeOnly,
      citationsText,
      verifyQuotesText,
    });
    void runAuditWith(payload);
  };

  const summaryCounts = useMemo(() => {
    const s = result?.summary ?? {};
    const keys = [
      "VERIFIED",
      "VERIFIED_REPEALED",
      "VERIFIED_STRUCK_DOWN_OR_READ_DOWN",
      "NOT_FOUND_IN_CORPUS",
    ];
    for (const k of Object.keys(s)) {
      if (!keys.includes(k) && (s[k] ?? 0) > 0) keys.push(k);
    }
    return keys.map((k) => ({ key: k, count: s[k] ?? 0 }));
  }, [result]);

  const rpcPreview = useMemo(() => {
    if (!result) return null;
    return buildJsonRpcPreview({
      name: "verify_citations",
      args: (lastPayload ?? {}) as Record<string, unknown>,
      raw_json: result,
      duration_ms: result.duration_ms,
      jsonrpc_request: result.jsonrpc_request,
      jsonrpc_response: result.jsonrpc_response,
    });
  }, [result, lastPayload]);

  const copyPayload = useMemo(() => {
    if (!result) return "";
    if (viewMode === "raw" && rpcPreview) return JSON.stringify(rpcPreview, null, 2);
    return JSON.stringify(result, null, 2);
  }, [result, rpcPreview, viewMode]);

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

  const canSubmit = Boolean(text.trim() || citationsText.trim() || verifyQuotesText.trim()) && !running;
  const durationText = formatDurationMs(result?.duration_ms);

  return (
    <div className="mcp-tab-view">
      <div className="studio-scroll">
        {/* Draft Brief Input Card */}
        <div className="studio-card">
          <div className="auditor-label-row">
            <label htmlFor="auditor-draft-text" className="studio-label">
              Draft Brief or Research Note (up to 50,000 chars · Zero-LLM)
            </label>
            <div className="auditor-label-actions">
              <button
                type="button"
                className="auditor-link-btn"
                onClick={() => setText(SAMPLE_AUDIT_BRIEF)}
              >
                Load sample
              </button>
              <button
                type="button"
                className="auditor-link-btn"
                onClick={() => {
                  setText("");
                  setResult(null);
                  setError(null);
                }}
              >
                Clear
              </button>
              <span className="studio-counter">
                {text.length.toLocaleString()} / {AUDITOR_MAX_CHARS.toLocaleString()}
              </span>
            </div>
          </div>

          <textarea
            id="auditor-draft-text"
            rows={5}
            maxLength={AUDITOR_MAX_CHARS}
            className="studio-textarea"
            placeholder="Paste a draft petition, legal memo, or list of citations to audit against SQLite + Bucket indices…"
            value={text}
            onChange={(e) => setText(e.target.value)}
          />

          <div className="auditor-controls">
            <label className="auditor-date-field">
              <span>Check as of:</span>
              <input
                type="date"
                className="studio-input studio-input-date"
                value={checkDate}
                onChange={(e) => setCheckDate(e.target.value)}
              />
            </label>
            <label className="studio-check-pill">
              <input
                type="checkbox"
                checked={commercialSafeOnly}
                onChange={(e) => setCommercialSafeOnly(e.target.checked)}
              />
              <span>Commercial-safe only</span>
            </label>
            <button
              type="button"
              className="btn btn-primary studio-btn-sm auditor-submit-btn"
              disabled={!canSubmit}
              onClick={handleAudit}
            >
              {running ? "Auditing…" : "Audit Citations"}
            </button>
          </div>

          <details className="auditor-advanced">
            <summary>Advanced: Explicit citations[] &amp; verify_quotes[] (optional)</summary>
            <div className="auditor-advanced-grid">
              <div className="studio-field">
                <label htmlFor="auditor-explicit-cits" className="studio-label">
                  Explicit citations (comma or newline separated, max 50)
                </label>
                <input
                  id="auditor-explicit-cits"
                  type="text"
                  className="studio-input"
                  placeholder="e.g. BNS s.103, Art. 21, 2020 INSC 449"
                  value={citationsText}
                  onChange={(e) => setCitationsText(e.target.value)}
                />
              </div>
              <div className="studio-field">
                <label htmlFor="auditor-verify-quotes" className="studio-label">
                  Quote verification (citation | quote per line, or JSON, max 10)
                </label>
                <textarea
                  id="auditor-verify-quotes"
                  rows={2}
                  className="studio-textarea"
                  placeholder="2017 INSC 801 | Privacy is an intrinsic part of life"
                  value={verifyQuotesText}
                  onChange={(e) => setVerifyQuotesText(e.target.value)}
                />
              </div>
            </div>
          </details>
        </div>

        {error && (
          <div className="studio-error-banner" role="alert">
            {error}
          </div>
        )}

        {/* Status Count Pills */}
        {result && (
          <div className="auditor-summary-bar" aria-live="polite">
            <div className="auditor-pills">
              {summaryCounts.map(({ key, count }) => (
                <span key={key} className={STATUS_BADGE_CLASS[key] ?? "audit-pill muted"}>
                  {key}: {count}
                </span>
              ))}
            </div>
            <span className="studio-meta-note">
              as of {result.checked_as_of} · {result.precedent_status}
              {durationText ? ` · ${durationText}` : ""}
            </span>
          </div>
        )}

        {/* Findings Output Card */}
        <div className="studio-card studio-output-card">
          <div className="studio-output-head">
            <div className="studio-output-title-wrap">
              <span className="studio-output-title">verify_citations · findings</span>
              {result && (
                <span className="studio-ms-pill">{result.findings.length} findings</span>
              )}
            </div>
            <div className="studio-output-actions">
              <button
                type="button"
                className={`mcp-tab${viewMode === "formatted" ? " active" : ""}`}
                aria-pressed={viewMode === "formatted"}
                onClick={() => setViewMode("formatted")}
              >
                Findings
              </button>
              <button
                type="button"
                className={`mcp-tab${viewMode === "raw" ? " active" : ""}`}
                aria-pressed={viewMode === "raw"}
                onClick={() => setViewMode("raw")}
              >
                Raw JSON-RPC 2.0
              </button>
              {result && (
                <button type="button" className="mcp-copy" onClick={() => void handleCopy()}>
                  {copied ? "Copied" : "Copy"}
                </button>
              )}
            </div>
          </div>

          <div className="studio-output-body">
            {!result ? (
              <p className="studio-empty">
                Paste a legal draft or load the sample brief above and click <strong>Audit Citations</strong> to flag repealed provisions, struck-down laws, and non-existent citations via <code>POST /api/audit-brief</code>.
              </p>
            ) : viewMode === "raw" && rpcPreview ? (
              <pre className="studio-pre">{JSON.stringify(rpcPreview, null, 2)}</pre>
            ) : result.findings.length === 0 ? (
              <p className="studio-empty">No citations detected in the submitted text.</p>
            ) : (
              <div className="audit-findings-list">
                {result.findings.map((f, idx) => (
                  <FindingCard key={`${f.raw_citation}-${idx}`} finding={f} />
                ))}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
