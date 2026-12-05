"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useChat } from "@/lib";
import { api, type PreviewHealthResponse } from "@/lib/api";
import {
  AUDITOR_MAX_CHARS,
  SAMPLE_AUDIT_BRIEF,
  formatModelDisplayName,
  isNvidiaHealth,
} from "@/lib/chat/studio-helpers";
import AskTab from "./AskTab";
import DirectMcpRunnerTab from "./DirectMcpRunnerTab";
import BriefAuditorTab from "./BriefAuditorTab";

type StudioTab = "ask" | "runner" | "auditor";

const TABS: ReadonlyArray<{ id: StudioTab; label: string }> = [
  { id: "ask", label: "Ask" },
  { id: "runner", label: "Direct MCP Runner" },
  { id: "auditor", label: "Brief Citation Auditor" },
];

const FALLBACK_MODEL_ID = "nvidia/nemotron-3.5-lightning-30b-a3b";

export default function McpPreviewPanel() {
  const [activeTab, setActiveTab] = useState<StudioTab>("ask");
  const [health, setHealth] = useState<PreviewHealthResponse | null>(null);
  const [healthLoading, setHealthLoading] = useState(true);
  const [auditorText, setAuditorText] = useState<string>(SAMPLE_AUDIT_BRIEF);
  const [auditorHandoffNonce, setAuditorHandoffNonce] = useState(0);
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);

  // Own useChat at the panel level so conversation state and active SSE
  // streaming stay intact when switching between Ask, Runner, and Auditor.
  const chat = useChat();

  useEffect(() => {
    let active = true;
    api
      .previewHealth()
      .then((data) => {
        if (active) setHealth(data);
      })
      .catch(() => {
        /* leave health as null on offline/static dev */
      })
      .finally(() => {
        if (active) setHealthLoading(false);
      });
    return () => {
      active = false;
    };
  }, []);

  const modelId = health?.model || FALLBACK_MODEL_ID;
  const modelName = formatModelDisplayName(modelId);
  const showNvidia = isNvidiaHealth(health);
  const aiDisabled = health !== null && health.ai_enabled === false;
  const canReset = chat.messages.length > 0 || !!chat.error;

  const openAuditorWithDraft = useCallback((draftText?: string) => {
    if (draftText && draftText.trim()) {
      setAuditorText(draftText.slice(0, AUDITOR_MAX_CHARS));
      setAuditorHandoffNonce((n) => n + 1);
    }
    setActiveTab("auditor");
  }, []);

  const handleTabKeyDown = (idx: number, e: React.KeyboardEvent<HTMLButtonElement>) => {
    let nextIdx: number | null = null;
    if (e.key === "ArrowRight") nextIdx = (idx + 1) % TABS.length;
    else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + TABS.length) % TABS.length;
    else if (e.key === "Home") nextIdx = 0;
    else if (e.key === "End") nextIdx = TABS.length - 1;
    if (nextIdx === null) return;
    e.preventDefault();
    const nextTab = TABS[nextIdx];
    setActiveTab(nextTab.id);
    tabRefs.current[nextIdx]?.focus();
  };

  return (
    <div className={`chat-shell${activeTab === "ask" && chat.isStreaming ? " chat-streaming" : ""}`}>
      <div className="chat-head mcp-panel-head">
        <div
          className="mcp-panel-tabs"
          role="tablist"
          aria-label="Nyaya MCP Workspace Modes"
        >
          {TABS.map((t, idx) => {
            const selected = activeTab === t.id;
            return (
              <button
                key={t.id}
                ref={(el) => {
                  tabRefs.current[idx] = el;
                }}
                type="button"
                role="tab"
                id={`mcp-panel-tab-${t.id}`}
                aria-selected={selected}
                aria-controls={`mcp-panel-view-${t.id}`}
                tabIndex={selected ? 0 : -1}
                className={`mcp-panel-tab${selected ? " active" : ""}`}
                onClick={() => setActiveTab(t.id)}
                onKeyDown={(e) => handleTabKeyDown(idx, e)}
              >
                {t.id === "ask" && (
                  <span
                    className={`status-dot ${chat.isStreaming ? "live" : ""}`}
                    aria-hidden="true"
                  />
                )}
                <span>{t.label}</span>
              </button>
            );
          })}
        </div>

        <div className="ch-meta">
          {activeTab === "ask" && (
            <>
              {showNvidia ? (
                <a
                  href={`https://build.nvidia.com/${modelId}`}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="powered-by"
                  title={modelId}
                  aria-label={`Powered by NVIDIA ${modelName}`}
                >
                  <span className="pb-label" aria-hidden="true">Powered by</span>
                  {/* eslint-disable-next-line @next/next/no-img-element */}
                  <img className="ch-logo" src="/nvidia.svg" alt="" height="14" aria-hidden="true" />
                  <span className="model-full" aria-hidden="true">{modelName}</span>
                  <span className="model-short" aria-hidden="true">
                    {modelName.split(" ").slice(-2).join(" ")}
                  </span>
                </a>
              ) : aiDisabled ? (
                <span className="mcp-head-badge" title={health?.reason || "AI Preview unconfigured"}>
                  AI off · tools live
                </span>
              ) : health?.ai_enabled ? (
                <span className="mcp-model-meta" title={modelId}>
                  <span className="sr-only">{modelName}</span>
                  <span className="model-full" aria-hidden="true">{modelName}</span>
                  <span className="model-short" aria-hidden="true">
                    {modelName.split(" ").slice(-2).join(" ")}
                  </span>
                </span>
              ) : null}
              <button
                type="button"
                className="new-chat-btn"
                onClick={chat.reset}
                disabled={chat.isStreaming || !canReset}
                aria-label="Start a new chat"
                title="Start a new chat"
              >
                <svg
                  viewBox="0 0 24 24"
                  width="14"
                  height="14"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  aria-hidden="true"
                >
                  <path d="M12 5v14M5 12h14" />
                </svg>
                <span className="nc-label">New chat</span>
              </button>
            </>
          )}

          {activeTab === "runner" && (
            <span className="mcp-head-badge">15 tools · zero-LLM</span>
          )}

          {activeTab === "auditor" && (
            <span className="mcp-head-badge">verify_citations · 50k chars</span>
          )}
        </div>
      </div>

      <div
        id="mcp-panel-view-ask"
        role="tabpanel"
        aria-labelledby="mcp-panel-tab-ask"
        hidden={activeTab !== "ask"}
        className="mcp-tabpanel"
      >
        <AskTab
          chat={chat}
          health={health}
          healthLoading={healthLoading}
          onOpenRunner={() => setActiveTab("runner")}
          onOpenAuditor={openAuditorWithDraft}
        />
      </div>

      <div
        id="mcp-panel-view-runner"
        role="tabpanel"
        aria-labelledby="mcp-panel-tab-runner"
        hidden={activeTab !== "runner"}
        className="mcp-tabpanel"
      >
        <DirectMcpRunnerTab />
      </div>

      <div
        id="mcp-panel-view-auditor"
        role="tabpanel"
        aria-labelledby="mcp-panel-tab-auditor"
        hidden={activeTab !== "auditor"}
        className="mcp-tabpanel"
      >
        <BriefAuditorTab
          key={auditorHandoffNonce}
          text={auditorText}
          onTextChange={setAuditorText}
        />
      </div>
    </div>
  );
}
