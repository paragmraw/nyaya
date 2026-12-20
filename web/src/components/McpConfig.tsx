"use client";

import {
  Fragment,
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import {
  DEFAULT_SUB_MODE,
  getMcpGuideView,
  MCP_CLIENT_TABS,
  type McpClientId,
  type McpStepPart,
  type McpSubModeId,
} from "@/lib/mcp-guides";

type Variant = "promo" | "block";

function fallbackCopy(text: string) {
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand("copy");
  } catch {
    // ignore
  }
  document.body.removeChild(ta);
}

const McpIcon = () => (
  <svg
    fill="currentColor"
    fillRule="evenodd"
    viewBox="0 0 24 24"
    width="1em"
    height="1em"
    style={{ flex: "none", lineHeight: 1 }}
    aria-hidden="true"
  >
    <title>ModelContextProtocol</title>
    <path d="M15.688 2.343a2.588 2.588 0 00-3.61 0l-9.626 9.44a.863.863 0 01-1.203 0 .823.823 0 010-1.18l9.626-9.44a4.313 4.313 0 016.016 0 4.116 4.116 0 011.204 3.54 4.3 4.3 0 013.609 1.18l.05.05a4.115 4.115 0 010 5.9l-8.706 8.537a.274.274 0 000 .393l1.788 1.754a.823.823 0 010 1.18.863.863 0 01-1.203 0l-1.788-1.753a1.92 1.92 0 010-2.754l8.706-8.538a2.47 2.47 0 000-3.54l-.05-.049a2.588 2.588 0 00-3.607-.003l-7.172 7.034-.002.002-.098.097a.863.863 0 01-1.204 0 .823.823 0 010-1.18l7.273-7.133a2.47 2.47 0 00-.003-3.537z" />
    <path d="M14.485 4.703a.823.823 0 000-1.18.863.863 0 00-1.204 0l-7.119 6.982a4.115 4.115 0 000 5.9 4.314 4.314 0 006.016 0l7.12-6.982a.823.823 0 000-1.18.863.863 0 00-1.204 0l-7.119 6.982a2.588 2.588 0 01-3.61 0 2.47 2.47 0 010-3.54l7.12-6.982z" />
  </svg>
);

const CopyIcon = () => (
  <svg
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
    aria-hidden="true"
    focusable="false"
  >
    <rect x="9" y="9" width="13" height="13" rx="2" />
    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
  </svg>
);

function ClientTabIcon({ client }: { client: McpClientId }) {
  switch (client) {
    case "local":
      return (
        <svg
          width="13"
          height="13"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
          focusable="false"
        >
          <rect x="2" y="3" width="20" height="18" rx="2.5" />
          <path d="m7 9 3 3-3 3" />
          <path d="M13 15h4" />
        </svg>
      );
    case "remote":
      return (
        <svg
          width="13"
          height="13"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.9"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
          focusable="false"
        >
          <circle cx="12" cy="12" r="9.5" />
          <path d="M2.5 12h19" />
          <path d="M12 2.5a13 13 0 0 1 0 19" />
          <path d="M12 2.5a13 13 0 0 0 0 19" />
        </svg>
      );
    case "claude":
      return (
        <svg
          width="13"
          height="13"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="2.1"
          strokeLinecap="round"
          aria-hidden="true"
          focusable="false"
        >
          <path d="M12 2.5v5.2" />
          <path d="M12 16.3v5.2" />
          <path d="M3.8 7.2l4.5 2.6" />
          <path d="M15.7 14.2l4.5 2.6" />
          <path d="M3.8 16.8l4.5-2.6" />
          <path d="M15.7 9.8l4.5-2.6" />
          <circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none" />
        </svg>
      );
    case "gemini":
      return (
        <svg
          width="13"
          height="13"
          viewBox="0 0 24 24"
          fill="currentColor"
          aria-hidden="true"
          focusable="false"
        >
          <path d="M12 2c.6 5.2 4.8 9.4 10 10-5.2.6-9.4 4.8-10 10-.6-5.2-4.8-9.4-10-10 5.2-.6 9.4-4.8 10-10z" />
        </svg>
      );
    case "chatgpt":
      return (
        <svg
          width="13"
          height="13"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.75"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
          focusable="false"
        >
          <path d="M10.2 10.95V6.2a3.2 3.2 0 0 1 4.8-2.77l2.8 1.62" />
          <path d="M10.2 10.95V6.2a3.2 3.2 0 0 1 4.8-2.77l2.8 1.62" transform="rotate(60 12 12)" />
          <path d="M10.2 10.95V6.2a3.2 3.2 0 0 1 4.8-2.77l2.8 1.62" transform="rotate(120 12 12)" />
          <path d="M10.2 10.95V6.2a3.2 3.2 0 0 1 4.8-2.77l2.8 1.62" transform="rotate(180 12 12)" />
          <path d="M10.2 10.95V6.2a3.2 3.2 0 0 1 4.8-2.77l2.8 1.62" transform="rotate(240 12 12)" />
          <path d="M10.2 10.95V6.2a3.2 3.2 0 0 1 4.8-2.77l2.8 1.62" transform="rotate(300 12 12)" />
        </svg>
      );
  }
}

function renderJsonHighlighted(jsonText: string) {
  return jsonText.split("\n").map((line, i) => {
    const parts: React.ReactNode[] = [];
    const re = /("[^"]+")(\s*:)?(\s*("[^"]*"))?/g;
    let last = 0;
    let m: RegExpExecArray | null;
    let k = 0;
    while ((m = re.exec(line)) !== null) {
      if (m.index > last) parts.push(<span key={`t${k++}`}>{line.slice(last, m.index)}</span>);
      parts.push(
        <span className="k" key={`k${k++}`}>
          {m[1]}
        </span>,
      );
      if (m[2]) parts.push(<span key={`c${k++}`}>{m[2]}</span>);
      if (m[4]) {
        parts.push(
          <span className="s" key={`s${k++}`}>
            {m[4]}
          </span>,
        );
      }
      last = m.index + m[0].length;
    }
    if (last < line.length) parts.push(<span key={`r${k++}`}>{line.slice(last)}</span>);
    return (
      <span key={i}>
        {parts}
        {"\n"}
      </span>
    );
  });
}

function renderStepPart(part: McpStepPart, index: number) {
  if ("strong" in part) {
    return <strong key={index}>{part.strong}</strong>;
  }
  if ("code" in part) {
    return <code key={index}>{part.code}</code>;
  }
  return <Fragment key={index}>{part.text}</Fragment>;
}

const subscribeOrigin = () => () => {};
const getClientOrigin = () => window.location.origin;
const getServerOrigin = () => null;

export default function McpConfig({ variant = "promo" }: { variant?: Variant }) {
  // Render with the canonical SITE placeholder on SSR and swap to
  // window.location.origin on hydration to avoid hydration mismatches.
  const origin = useSyncExternalStore(subscribeOrigin, getClientOrigin, getServerOrigin);
  const isProd = process.env.NODE_ENV === "production";
  const uid = useId();

  const [activeClient, setActiveClient] = useState<McpClientId>("remote");
  const [subModes, setSubModes] = useState<Partial<Record<McpClientId, McpSubModeId>>>(() => ({
    ...DEFAULT_SUB_MODE,
  }));
  const [commercialSafeOnly, setCommercialSafeOnly] = useState(false);
  const [copied, setCopied] = useState(false);

  const tabRefs = useRef<(HTMLButtonElement | null)[]>([]);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current) {
        clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  const activeTabMeta = useMemo(
    () => MCP_CLIENT_TABS.find((t) => t.id === activeClient) ?? MCP_CLIENT_TABS[0],
    [activeClient],
  );
  const activeSubMode = subModes[activeClient] ?? DEFAULT_SUB_MODE[activeClient];

  const view = useMemo(
    () =>
      getMcpGuideView(activeClient, activeSubMode, {
        origin,
        isProd,
        commercialSafeOnly,
      }),
    [activeClient, activeSubMode, origin, isProd, commercialSafeOnly],
  );

  const highlightedJson = useMemo(() => {
    if (view.snippetKind !== "json") return null;
    return renderJsonHighlighted(view.snippet);
  }, [view.snippetKind, view.snippet]);

  const onCopy = useCallback(async () => {
    const text = view.snippet;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        fallbackCopy(text);
      }
    } catch {
      fallbackCopy(text);
    }
    setCopied(true);
    if (copyTimerRef.current) {
      clearTimeout(copyTimerRef.current);
    }
    copyTimerRef.current = setTimeout(() => {
      setCopied(false);
    }, 1500);
  }, [view.snippet]);

  const selectClient = useCallback((client: McpClientId) => {
    setActiveClient(client);
    setCopied(false);
  }, []);

  const handleTabKeyDown = useCallback(
    (idx: number, e: React.KeyboardEvent<HTMLButtonElement>) => {
      let nextIdx: number | null = null;
      if (e.key === "ArrowRight") nextIdx = (idx + 1) % MCP_CLIENT_TABS.length;
      else if (e.key === "ArrowLeft") {
        nextIdx = (idx - 1 + MCP_CLIENT_TABS.length) % MCP_CLIENT_TABS.length;
      } else if (e.key === "Home") nextIdx = 0;
      else if (e.key === "End") nextIdx = MCP_CLIENT_TABS.length - 1;
      if (nextIdx === null) return;
      e.preventDefault();
      const nextTab = MCP_CLIENT_TABS[nextIdx];
      selectClient(nextTab.id);
      tabRefs.current[nextIdx]?.focus();
    },
    [selectClient],
  );

  const panelId = `${uid}-panel`;
  const activeTabId = `${uid}-tab-${activeClient}`;

  const configBox = (
    <div className={variant === "promo" ? "mcp-config" : "mcp-config-block"}>
      <div className="mcp-tabs-bar">
        <div className="mcp-tabs" role="tablist" aria-label="MCP client or transport">
          {MCP_CLIENT_TABS.map((t, idx) => {
            const isActive = activeClient === t.id;
            const showDivider = idx > 0 && t.group !== MCP_CLIENT_TABS[idx - 1].group;
            return (
              <Fragment key={t.id}>
                {showDivider && <span className="mcp-tab-sep" aria-hidden="true" />}
                <button
                  ref={(el) => {
                    tabRefs.current[idx] = el;
                  }}
                  type="button"
                  role="tab"
                  id={`${uid}-tab-${t.id}`}
                  aria-selected={isActive}
                  aria-controls={panelId}
                  tabIndex={isActive ? 0 : -1}
                  className={`mcp-tab${isActive ? " active" : ""}`}
                  onClick={() => selectClient(t.id)}
                  onKeyDown={(e) => handleTabKeyDown(idx, e)}
                >
                  <ClientTabIcon client={t.id} />
                  <span>{t.label}</span>
                </button>
              </Fragment>
            );
          })}
        </div>
      </div>

      <div className="mcp-guide-panel" role="tabpanel" id={panelId} aria-labelledby={activeTabId}>
        {activeTabMeta.subModes && activeTabMeta.subModes.length > 0 && (
          <div className="mcp-subtabs" role="group" aria-label="Setup method">
            {activeTabMeta.subModes.map((sm) => {
              const pressed = activeSubMode === sm.id;
              return (
                <button
                  key={sm.id}
                  type="button"
                  className={`mcp-subtab${pressed ? " active" : ""}`}
                  aria-pressed={pressed}
                  onClick={() => {
                    setSubModes((prev) => ({
                      ...prev,
                      [activeClient]: sm.id,
                    }));
                    setCopied(false);
                  }}
                >
                  {sm.label}
                </button>
              );
            })}
          </div>
        )}

        {view.metaFields && view.metaFields.length > 0 && (
          <div className="mcp-meta-strip">
            {view.metaFields.map((field) => (
              <span className="mcp-meta-pill" key={field.label}>
                <span className="mcp-meta-label">{field.label}:</span>{" "}
                <strong>{field.value}</strong>
              </span>
            ))}
          </div>
        )}

        <div className="mcp-snippet-box">
          <div className="mcp-snippet-head">
            <div className="mcp-snippet-meta">
              <span className="mcp-snippet-label">{view.snippetLabel}</span>
              <span className="mcp-snippet-badge">{view.badge}</span>
            </div>
            <div className="mcp-snippet-actions">
              <button
                className={`mcp-copy${copied ? " copied" : ""}`}
                type="button"
                onClick={onCopy}
                aria-label={view.copyAriaLabel}
              >
                <CopyIcon />
                <span className="cp-label">{copied ? "Copied" : "Copy"}</span>
              </button>
              <span className="copy-status" role="status">
                {copied ? `${view.snippetLabel} copied to clipboard` : ""}
              </span>
            </div>
          </div>

          {view.snippetKind === "json" ? (
            <pre className="mcp-json" id={variant === "block" ? "mcp-json" : undefined}>
              {highlightedJson}
            </pre>
          ) : view.snippetKind === "bash" ? (
            <pre className="mcp-cmd" id={variant === "block" ? "mcp-json" : undefined}>
              <span className="mcp-cmd-prompt" aria-hidden="true">
                {"$ "}
              </span>
              {view.snippet}
            </pre>
          ) : (
            <pre className="mcp-url" id={variant === "block" ? "mcp-json" : undefined}>
              {view.snippet}
            </pre>
          )}
        </div>

        {view.steps.length > 0 && (
          <ol className="mcp-steps">
            {view.steps.map((step, idx) => (
              <li className="mcp-step" key={idx}>
                <span className="mcp-step-num" aria-hidden="true">
                  {String(idx + 1).padStart(2, "0")}
                </span>
                <span className="mcp-step-body">
                  {step.parts.map((part, pIdx) => renderStepPart(part, pIdx))}
                </span>
              </li>
            ))}
          </ol>
        )}

        <div className="mcp-tip">
          {view.supportsCommercialSafe && (
            <label className="mcp-safe-toggle">
              <input
                type="checkbox"
                checked={commercialSafeOnly}
                onChange={(e) => {
                  setCommercialSafeOnly(e.target.checked);
                  setCopied(false);
                }}
              />
              <span>
                Commercial-safe only (<code>NYAYA_COMMERCIAL_SAFE_ONLY=1</code>)
              </span>
            </label>
          )}
          <span className="mcp-tip-note">{view.tip}</span>
        </div>
      </div>
    </div>
  );

  if (variant === "promo") {
    return (
      <div className="mcp-card" style={{ marginTop: "var(--gap-md)", flexShrink: 0 }}>
        <div className="mcp-header">
          <span className="mcp-ico" aria-hidden="true">
            <McpIcon />
          </span>
          <div className="mcp-meta">
            <div className="mcp-title-row">
              <span className="mcp-title">Connect MCP server</span>
              <span className="mcp-tag">15 tools · stdio / http</span>
            </div>
            <p className="mcp-desc">
              Connect Nyaya to <b>Claude</b>, <b>Gemini</b>, <b>ChatGPT</b>, <b>Cursor</b>, or any MCP client via hosted HTTP (<code>/mcp</code>) or local <code>stdio</code> (zero secrets, private briefs).
            </p>
          </div>
        </div>
        {configBox}
      </div>
    );
  }

  return configBox;
}
