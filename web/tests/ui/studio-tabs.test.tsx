import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import AskTab from "@/components/AskTab";
import BriefAuditorTab from "@/components/BriefAuditorTab";
import DirectMcpRunnerTab from "@/components/DirectMcpRunnerTab";
import McpPreviewPanel from "@/components/McpPreviewPanel";
import type { UseChat } from "@/lib";
import { MCP_TOOLS_FALLBACK } from "@/lib/data";

function createFetchMock() {
  return vi.fn().mockImplementation(async (input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input.toString();

    if (url.startsWith("/preview/health")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          status: "healthy",
          ai_enabled: true,
          model: "nvidia/nemotron-3.5-lightning-30b-a3b",
          provider_base_url: "https://integrate.api.nvidia.com/v1",
          is_nvidia: true,
        }),
      } as unknown as Response;
    }

    if (url.startsWith("/api/tools")) {
      return {
        ok: true,
        status: 200,
        json: async () => MCP_TOOLS_FALLBACK,
      } as unknown as Response;
    }

    if (url.startsWith("/api/mcp-preview/call")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          tool: "corpus_status",
          is_error: false,
          duration_ms: 14,
          summary: "41,190 provisions and 48,131 SC judgments indexed",
          result: {
            central_acts: 1569,
            sc_judgments: 48131,
          },
        }),
      } as unknown as Response;
    }

    if (url.startsWith("/api/audit-brief")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          checked_as_of: "2026-12-12",
          precedent_status: "verified",
          duration_ms: 18,
          summary: {
            VERIFIED: 0,
            VERIFIED_REPEALED: 1,
            VERIFIED_STRUCK_DOWN_OR_READ_DOWN: 0,
            NOT_FOUND_IN_CORPUS: 0,
          },
          findings: [
            {
              raw_citation: "IPC Section 420",
              status: "VERIFIED_REPEALED",
              canonical_record: { act: "IPC", ref: "420", title: "Cheating" },
              validity: {
                status: "repealed",
                repeal_date: "2024-07-01",
                replaced_by: [{ act: "BNS", ref: "318(4)" }],
              },
              coverage_note: "IPC s. 420 was repealed effective July 2024.",
            },
          ],
        }),
      } as unknown as Response;
    }

    return {
      ok: false,
      status: 404,
      statusText: "Not Found",
      json: async () => ({ detail: "Not found" }),
    } as unknown as Response;
  });
}

describe("3-Tab MCP Preview Studio", () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    window.sessionStorage.clear();
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    window.sessionStorage.clear();
    vi.restoreAllMocks();
  });

  it("switches between Ask, Direct MCP Runner, and Brief Citation Auditor tabs in McpPreviewPanel", async () => {
    globalThis.fetch = createFetchMock();
    const user = userEvent.setup();

    render(<McpPreviewPanel />);

    const tablist = screen.getByRole("tablist", { name: "Nyaya MCP Workspace Modes" });
    const askTab = within(tablist).getByRole("tab", { name: "Ask" });
    const runnerTab = within(tablist).getByRole("tab", { name: "Direct MCP Runner" });
    const auditorTab = within(tablist).getByRole("tab", { name: "Brief Citation Auditor" });

    expect(askTab).toHaveAttribute("aria-selected", "true");
    expect(runnerTab).toHaveAttribute("aria-selected", "false");
    expect(document.getElementById("mcp-panel-view-ask")).not.toHaveAttribute("hidden");
    expect(document.getElementById("mcp-panel-view-runner")).toHaveAttribute("hidden");

    await user.click(runnerTab);
    expect(runnerTab).toHaveAttribute("aria-selected", "true");
    expect(askTab).toHaveAttribute("aria-selected", "false");
    expect(document.getElementById("mcp-panel-view-runner")).not.toHaveAttribute("hidden");
    expect(document.getElementById("mcp-panel-view-ask")).toHaveAttribute("hidden");

    await user.click(auditorTab);
    expect(auditorTab).toHaveAttribute("aria-selected", "true");
    expect(document.getElementById("mcp-panel-view-auditor")).not.toHaveAttribute("hidden");

    auditorTab.focus();
    await user.keyboard("{ArrowLeft}");
    expect(runnerTab).toHaveAttribute("aria-selected", "true");
  });

  it("selects and runs a tool in DirectMcpRunnerTab and renders structured + raw output", async () => {
    const fetchMock = createFetchMock();
    globalThis.fetch = fetchMock;
    const user = userEvent.setup();

    render(<DirectMcpRunnerTab />);

    const catGroup = screen.getByRole("group", { name: "Filter MCP tools by category" });
    await user.click(within(catGroup).getByRole("button", { name: /Analytics & Meta/i }));

    const select = screen.getByRole("combobox", { name: /MCP Tool/i });
    await user.selectOptions(select, "corpus_status");

    await user.click(screen.getByRole("button", { name: "Run MCP Tool" }));

    await waitFor(() => {
      expect(screen.getByText(/41,190 provisions and 48,131 SC judgments indexed/i)).toBeInTheDocument();
    });

    expect(screen.getByText("central_acts")).toBeInTheDocument();
    expect(screen.getByText("1569")).toBeInTheDocument();

    const callInvocation = fetchMock.mock.calls.find(([url]) =>
      String(url).startsWith("/api/mcp-preview/call"),
    );
    expect(callInvocation).toBeDefined();
    expect(JSON.parse(String(callInvocation?.[1]?.body))).toMatchObject({ tool: "corpus_status" });

    await user.click(screen.getByRole("button", { name: "Raw JSON-RPC 2.0" }));
    expect(screen.getByText(/"jsonrpc": "2\.0"/)).toBeInTheDocument();
  });

  it("submits brief text in BriefAuditorTab and displays findings", async () => {
    const fetchMock = createFetchMock();
    globalThis.fetch = fetchMock;
    const user = userEvent.setup();

    render(<BriefAuditorTab />);

    const textarea = screen.getByLabelText(/Draft Brief or Research Note/i);
    await user.clear(textarea);
    await user.type(textarea, "FIR alleges cheating under IPC Section 420.");

    await user.click(screen.getByRole("button", { name: "Audit Citations" }));

    await waitFor(() => {
      expect(screen.getByText("IPC Section 420")).toBeInTheDocument();
    });

    expect(screen.getByText("VERIFIED_REPEALED")).toBeInTheDocument();
    expect(screen.getByText(/Replaced by BNS s\. 318\(4\)/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /View in Corpus/i })).toHaveAttribute(
      "href",
      "/corpus/?act=IPC&ref=420",
    );

    const auditCall = fetchMock.mock.calls.find(([url]) =>
      String(url).startsWith("/api/audit-brief"),
    );
    expect(auditCall).toBeDefined();
    expect(JSON.parse(String(auditCall?.[1]?.body))).toMatchObject({
      text: "FIR alleges cheating under IPC Section 420.",
    });
  });

  it("submits prompt in AskTab and surfaces >4k char handoff banner to Brief Auditor", async () => {
    const user = userEvent.setup();
    const send = vi.fn().mockResolvedValue(undefined);
    const onOpenRunner = vi.fn();
    const onOpenAuditor = vi.fn();

    const chat: UseChat = {
      messages: [],
      isStreaming: false,
      error: null,
      send,
      cancel: vi.fn(),
      reset: vi.fn(),
      retry: vi.fn(),
    };

    render(
      <AskTab
        chat={chat}
        health={{
          status: "healthy",
          ai_enabled: true,
          model: "nvidia/nemotron-3.5-lightning-30b-a3b",
          provider_base_url: "https://integrate.api.nvidia.com/v1",
          is_nvidia: true,
        }}
        healthLoading={false}
        onOpenRunner={onOpenRunner}
        onOpenAuditor={onOpenAuditor}
      />,
    );

    const textbox = screen.getByRole("textbox", { name: "Ask Nyaya a legal question" });
    await user.type(textbox, "What is BNS section 103?");
    await user.click(screen.getByRole("button", { name: "Send" }));

    expect(send).toHaveBeenCalledWith("What is BNS section 103?");

    const longDraft = "X".repeat(4005);
    await user.click(textbox);
    await user.paste(longDraft);

    expect(screen.getByText(/Input exceeds 4,000 chars/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Open in Auditor/i }));
    expect(onOpenAuditor).toHaveBeenCalledWith(longDraft);
  });
});
