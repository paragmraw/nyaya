"use client";

import { useEffect, useRef } from "react";
import { BalanceIcon } from "./icons";
import ChatComposer from "./ChatComposer";
import ChatMessageView, { phaseLabel } from "./ChatMessage";
import { RetryButton } from "./ErrorRow";
import { createAutoScroller, type AutoScroller } from "@/lib/chat/auto-scroll";
import type { PreviewHealthResponse, UseChat } from "@/lib";
import { PERSONA_STARTERS } from "@/lib/chat/studio-helpers";

const GREETING =
  "Hello. I'm Nyaya v2.2. Ask a legal question or paste a multi-paragraph fact pattern (up to 16,000 chars). Every call runs through Nyaya's 15 FastMCP tools so you can inspect tool arguments, latency, and JSON-RPC 2.0 responses, or switch to Direct MCP Runner and Brief Citation Auditor for zero-LLM deterministic checks.";

export default function AskTab({
  chat,
  health,
  healthLoading = false,
  onOpenRunner,
  onOpenAuditor,
}: {
  chat: UseChat;
  health: PreviewHealthResponse | null;
  healthLoading?: boolean;
  onOpenRunner: () => void;
  onOpenAuditor: (draftText?: string) => void;
}) {
  const { messages, isStreaming, error, send, cancel, retry } = chat;
  const bodyRef = useRef<HTMLDivElement>(null);

  const aiDisabled = health !== null && health.ai_enabled === false;
  const composerDisabled = isStreaming || aiDisabled || healthLoading;
  const showGreeting = !messages.some((m) => m.role === "user");
  const canRetry = !!error && !isStreaming;
  const unavailable = !!error && /temporarily unavailable/i.test(error);

  const lastMsg = messages[messages.length - 1];
  const liveText = isStreaming
    ? lastMsg?.role === "assistant" && lastMsg.status
      ? phaseLabel(lastMsg.status)
      : "Nyaya is responding…"
    : lastMsg?.role === "assistant" && lastMsg.content
      ? "Response complete."
      : "";

  const scrollerRef = useRef<AutoScroller | null>(null);
  useEffect(() => {
    const el = bodyRef.current;
    if (!el) return;
    const scroller = createAutoScroller();
    scrollerRef.current = scroller;
    scroller.attach(el);
    return () => scroller.detach();
  }, []);
  useEffect(() => {
    scrollerRef.current?.onContentChanged();
  }, [messages, isStreaming]);

  return (
    <div className="mcp-tab-view">
      {aiDisabled && (
        <div className="preview-health-banner" role="status">
          <div className="phb-text">
            <strong>AI Preview unconfigured on this server.</strong> Direct MCP Runner (15 tools) and Brief Citation Auditor (50,000 chars) work with zero API keys.
          </div>
          <div className="phb-actions">
            <button type="button" className="phb-btn" onClick={onOpenRunner}>
              Open Direct MCP Runner
            </button>
            <button type="button" className="phb-btn" onClick={() => onOpenAuditor("")}>
              Open Brief Auditor
            </button>
          </div>
        </div>
      )}

      <div className="chat-body" id="chatBody" ref={bodyRef} aria-label="Ask conversation">
        {showGreeting ? (
          <div className="msg bot">
            <div className="avatar" aria-hidden="true"><BalanceIcon /></div>
            <div className="bubble">
              {GREETING}
              <span className="cite">
                <strong>Coverage:</strong> Constitution (106 Amds) · BNS/BNSS/BSA ↔ IPC/CrPC/IEA · IT Act 1961↔2025 · 37 Legislatures · 12 Regulators · 24 Tribunals · SC &amp; 25 HCs
              </span>
              <div
                className="suggest-row"
                role="group"
                aria-label="Persona starter scenarios"
              >
                {PERSONA_STARTERS.map((s) => (
                  <button
                    key={s.id}
                    type="button"
                    className="suggest-chip"
                    disabled={composerDisabled}
                    onClick={() => void send(s.prompt)}
                  >
                    {s.label}
                  </button>
                ))}
              </div>
            </div>
          </div>
        ) : (
          messages.map((m, i) => (
            <ChatMessageView
              key={m.id}
              msg={m}
              isStreaming={isStreaming && i === messages.length - 1}
              onRetry={m.role === "assistant" && i === messages.length - 1 ? retry : undefined}
            />
          ))
        )}
        <div className="sr-only" role="status" aria-live="polite" aria-atomic="true">
          {liveText}
        </div>
      </div>

      <div className="chat-foot">
        <ChatComposer
          onSend={(text) => void send(text)}
          onStop={cancel}
          disabled={composerDisabled}
          isStreaming={isStreaming}
          disabledHint={
            aiDisabled
              ? "AI Preview is unconfigured (ai_enabled=false). Use Direct MCP Runner or Brief Citation Auditor tabs."
              : healthLoading
                ? "Checking preview status..."
                : undefined
          }
          placeholder={
            unavailable
              ? "Nyaya is unavailable right now; you can still retry or send anyway."
              : undefined
          }
          onOpenAuditor={(draft) => onOpenAuditor(draft)}
        />
        <div className="composer-hint">
          <span className="status-dot" />
          <span className="composer-hint-copy">
            <span>FastMCP 15-tool preview</span>
            <span aria-hidden="true"> · </span>
            <span>not legal advice</span>
            <span aria-hidden="true"> · </span>
            <span>verify citations before filing</span>
            {error ? (
              <>
                <span aria-hidden="true"> · </span>
                <span>{error}</span>
              </>
            ) : null}
          </span>
          {canRetry && (
            <RetryButton
              onClick={retry}
              label="Retry"
              title="Retry last message"
              style={{ marginLeft: 8 }}
            />
          )}
        </div>
      </div>
    </div>
  );
}
