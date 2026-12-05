"use client";

// McpPreviewPanel is the client-only workbench on the home page: it opens
// the SSE stream for Ask, reads sessionStorage, and drives the zero-LLM
// Direct MCP Runner and Brief Citation Auditor tabs.
// CapTable and McpConfig are SSR-safe (no mount-time browser state) and are
// imported directly by app/page.tsx so their markup is server-rendered.
import dynamic from "next/dynamic";

const McpPreviewPanel = dynamic(
  () => import("@/components/McpPreviewPanel").then((mod) => mod.default),
  {
    ssr: false,
    loading: () => <div className="chat-shell" style={{ height: "100%", minHeight: 300 }} />,
  },
);

export { McpPreviewPanel };