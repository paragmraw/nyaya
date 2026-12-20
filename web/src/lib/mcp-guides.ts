// Pure data and builder helpers for MCP client setup guides.
//
// Zero React or DOM imports so Node/tsx unit tests can import and validate
// every tab, sub-mode, snippet, and security invariant directly.

import { SITE } from "./site";

export type McpClientId = "local" | "remote" | "claude" | "gemini" | "chatgpt";

export type McpSubModeId =
  | "claude-web"
  | "claude-code"
  | "claude-desktop-local"
  | "gemini-app"
  | "gemini-cli-http"
  | "gemini-cli-local"
  | "gemini-settings"
  | "chatgpt-web"
  | "chatgpt-codex";

export type McpSnippetKind = "json" | "bash" | "url";

export type McpStepPart =
  | { text: string }
  | { strong: string }
  | { code: string };

export interface McpGuideStep {
  parts: McpStepPart[];
}

export interface McpMetaField {
  label: string;
  value: string;
}

export interface McpSubModeOption {
  id: McpSubModeId;
  label: string;
}

export interface McpClientTab {
  id: McpClientId;
  label: string;
  group: "transport" | "harness";
  subModes?: readonly McpSubModeOption[];
}

export interface McpGuideView {
  client: McpClientId;
  subMode?: McpSubModeId;
  badge: string;
  snippetLabel: string;
  snippetKind: McpSnippetKind;
  snippet: string;
  copyAriaLabel: string;
  supportsCommercialSafe: boolean;
  metaFields?: McpMetaField[];
  steps: McpGuideStep[];
  tip: string;
}

export const MCP_CLIENT_TABS: readonly McpClientTab[] = [
  {
    id: "local",
    label: "Local",
    group: "transport",
  },
  {
    id: "remote",
    label: "Remote",
    group: "transport",
  },
  {
    id: "claude",
    label: "Claude",
    group: "harness",
    subModes: [
      { id: "claude-web", label: "Claude.ai / Desktop" },
      { id: "claude-code", label: "Claude Code CLI" },
      { id: "claude-desktop-local", label: "Desktop Local (stdio)" },
    ],
  },
  {
    id: "gemini",
    label: "Gemini",
    group: "harness",
    subModes: [
      { id: "gemini-app", label: "Gemini Web / Desktop" },
      { id: "gemini-cli-http", label: "CLI (HTTP)" },
      { id: "gemini-cli-local", label: "CLI (Local)" },
      { id: "gemini-settings", label: "settings.json" },
    ],
  },
  {
    id: "chatgpt",
    label: "ChatGPT",
    group: "harness",
    subModes: [
      { id: "chatgpt-web", label: "ChatGPT Web / App" },
      { id: "chatgpt-codex", label: "Codex CLI" },
    ],
  },
];

export const DEFAULT_SUB_MODE: Partial<Record<McpClientId, McpSubModeId>> = {
  claude: "claude-web",
  gemini: "gemini-app",
  chatgpt: "chatgpt-web",
};

const INSECURE_ORIGIN_SNIPPET = JSON.stringify(
  {
    error: "INSECURE_ORIGIN",
    message: "MCP URL must be HTTPS in production.",
  },
  null,
  2,
);

const t = (text: string): McpStepPart => ({ text });
const s = (strong: string): McpStepPart => ({ strong });
const c = (code: string): McpStepPart => ({ code });

export function resolveMcpEndpoint(
  origin: string | null,
  isProd: boolean,
): { url: string; insecureError: boolean } {
  const effectiveOrigin = (origin ?? SITE).replace(/\/+$/, "");
  let isHttp = false;
  let isLoopback = false;
  try {
    const parsed = new URL(effectiveOrigin);
    isHttp = parsed.protocol === "http:";
    const host = parsed.hostname.toLowerCase();
    isLoopback =
      host === "localhost" ||
      host === "127.0.0.1" ||
      host === "::1" ||
      host === "[::1]";
  } catch {
    isHttp = effectiveOrigin.trim().toLowerCase().startsWith("http:");
    isLoopback = false;
  }
  const insecureError = isProd && isHttp && !isLoopback;
  return {
    url: `${effectiveOrigin}/mcp`,
    insecureError,
  };
}

export function buildLocalMcpJson(commercialSafeOnly: boolean): string {
  const serverCfg: {
    command: string;
    args: string[];
    env?: Record<string, string>;
  } = {
    command: "uv",
    args: ["run", "--directory", "/path/to/nyaya/mcp", "nyaya-mcp"],
  };
  if (commercialSafeOnly) {
    serverCfg.env = { NYAYA_COMMERCIAL_SAFE_ONLY: "1" };
  }
  return JSON.stringify(
    {
      mcpServers: {
        nyaya: serverCfg,
      },
    },
    null,
    2,
  );
}

export function buildRemoteMcpJson(endpointUrl: string): string {
  // Omit non-standard `transport` keys; generic mcpServers clients expect `url`
  // (Claude Code adds `type: "http"`, Gemini CLI uses `httpUrl`, and Antigravity
  // uses `serverUrl`).
  return JSON.stringify(
    {
      mcpServers: {
        nyaya: {
          url: endpointUrl,
        },
      },
    },
    null,
    2,
  );
}

export function buildGeminiSettingsJson(endpointUrl: string): string {
  // Gemini CLI expects `httpUrl` for Streamable HTTP; `url` is treated as SSE
  // and silently reports Disconnected.
  return JSON.stringify(
    {
      mcpServers: {
        nyaya: {
          httpUrl: endpointUrl,
        },
      },
    },
    null,
    2,
  );
}

export function buildGeminiLocalCommand(commercialSafeOnly: boolean): string {
  return commercialSafeOnly
    ? "gemini mcp add -s user -e NYAYA_COMMERCIAL_SAFE_ONLY=1 nyaya -- uv run --directory /path/to/nyaya/mcp nyaya-mcp"
    : "gemini mcp add -s user nyaya -- uv run --directory /path/to/nyaya/mcp nyaya-mcp";
}

function resolveSubMode(
  client: McpClientId,
  subMode: McpSubModeId | undefined,
): McpSubModeId | undefined {
  const tab = MCP_CLIENT_TABS.find((item) => item.id === client);
  if (!tab?.subModes || tab.subModes.length === 0) {
    return undefined;
  }
  if (subMode && tab.subModes.some((opt) => opt.id === subMode)) {
    return subMode;
  }
  return DEFAULT_SUB_MODE[client] ?? tab.subModes[0].id;
}

function withRemoteGuard(
  endpoint: { url: string; insecureError: boolean },
  normalKind: McpSnippetKind,
  normalSnippet: string,
): { snippetKind: McpSnippetKind; snippet: string } {
  if (endpoint.insecureError) {
    return {
      snippetKind: "json",
      snippet: INSECURE_ORIGIN_SNIPPET,
    };
  }
  return {
    snippetKind: normalKind,
    snippet: normalSnippet,
  };
}

export function getMcpGuideView(
  client: McpClientId,
  subMode: McpSubModeId | undefined,
  opts: { origin: string | null; isProd: boolean; commercialSafeOnly: boolean },
): McpGuideView {
  const endpoint = resolveMcpEndpoint(opts.origin, opts.isProd);
  const resolvedSubMode = resolveSubMode(client, subMode);

  if (client === "local") {
    return {
      client: "local",
      badge: "stdio · local",
      snippetLabel: "mcp.json",
      snippetKind: "json",
      snippet: buildLocalMcpJson(opts.commercialSafeOnly),
      copyAriaLabel: "Copy local MCP config JSON",
      supportsCommercialSafe: true,
      steps: [
        {
          parts: [
            t("Add "),
            c("mcpServers.nyaya"),
            t(" to your editor's MCP config (Cursor "),
            c("~/.cursor/mcp.json"),
            t(", Windsurf, or Antigravity "),
            c("mcp_config.json"),
            t("). For OpenCode ("),
            c("opencode.json"),
            t(" / "),
            c("opencode.jsonc"),
            t("), use "),
            c("mcp.servers.nyaya"),
            t(" with "),
            c('type: "local"'),
            t(" and "),
            c('command: ["uv", "run", "--directory", "/path/to/nyaya/mcp", "nyaya-mcp"]'),
            t("."),
          ],
        },
        {
          parts: [
            t("Save and reload MCP servers. Requires "),
            c("uv"),
            t(" on your "),
            c("PATH"),
            t(" and a local clone of the repo (replace "),
            c("/path/to/nyaya/mcp"),
            t(" with its path). Auto-download on first run only occurs when "),
            c("NYAYA_MANIFEST_URL"),
            t(" is configured (and not offline); otherwise run "),
            c("nyaya-mcp sync"),
            t(" with "),
            c("NYAYA_MANIFEST_URL"),
            t(" set, or point "),
            c("--data-dir"),
            t(" at a local pack."),
          ],
        },
      ],
      tip: "Zero API keys required; client briefs stay local. Commercial mode excludes CC-BY-NC datasets (DDL 81M and ILDC).",
    };
  }

  if (client === "remote") {
    const guarded = withRemoteGuard(
      endpoint,
      "json",
      buildRemoteMcpJson(endpoint.url),
    );
    return {
      client: "remote",
      badge: "Streamable HTTP",
      snippetLabel: "mcp.json",
      snippetKind: guarded.snippetKind,
      snippet: guarded.snippet,
      copyAriaLabel: "Copy remote MCP config JSON",
      supportsCommercialSafe: false,
      metaFields: [
        { label: "Endpoint", value: "/mcp" },
        { label: "Auth", value: "None" },
        { label: "Tools", value: "15 read-only" },
      ],
      steps: [
        {
          parts: [
            t("Paste "),
            c("mcpServers.nyaya"),
            t(" into any Streamable HTTP MCP client config pointing to "),
            c(endpoint.url),
            t("."),
          ],
        },
        {
          parts: [
            t("Reload your client to access all 15 read-only legal research tools, 9 resources, and 4 practitioner prompts with no API key."),
          ],
        },
      ],
      tip: 'Generic mcpServers format (no non-standard "transport" key). Use "type": "http" for Claude Code .mcp.json, "httpUrl" for Gemini CLI, or "serverUrl" for Antigravity. Pass commercial_safe_only: true per call when required.',
    };
  }

  if (client === "claude") {
    if (resolvedSubMode === "claude-code") {
      const guarded = withRemoteGuard(
        endpoint,
        "bash",
        `claude mcp add --transport http nyaya ${endpoint.url}`,
      );
      return {
        client: "claude",
        subMode: "claude-code",
        badge: "CLI · HTTP",
        snippetLabel: "Terminal command",
        snippetKind: guarded.snippetKind,
        snippet: guarded.snippet,
        copyAriaLabel: "Copy Claude Code MCP command",
        supportsCommercialSafe: false,
        steps: [
          {
            parts: [
              t("Run the command above in your shell (add "),
              c("--scope user"),
              t(" to enable Nyaya across all projects)."),
            ],
          },
          {
            parts: [
              t("Prefer local stdio instead of hosted HTTP? Run "),
              c("claude mcp add nyaya -- uv run --directory /path/to/nyaya/mcp nyaya-mcp"),
              t(" (add "),
              c("-e NYAYA_COMMERCIAL_SAFE_ONLY=1"),
              t(" before "),
              c("--"),
              t(" to exclude CC-BY-NC datasets)."),
            ],
          },
          {
            parts: [
              t("Start "),
              c("claude"),
              t(" and run "),
              c("/mcp"),
              t(" to verify "),
              c("nyaya"),
              t(" is connected."),
            ],
          },
        ],
        tip: "Claude Code saves project HTTP configs in .mcp.json or user-wide configs in ~/.claude.json with --scope user.",
      };
    }

    if (resolvedSubMode === "claude-desktop-local") {
      return {
        client: "claude",
        subMode: "claude-desktop-local",
        badge: "stdio · local",
        snippetLabel: "claude_desktop_config.json",
        snippetKind: "json",
        snippet: buildLocalMcpJson(opts.commercialSafeOnly),
        copyAriaLabel: "Copy Claude Desktop local MCP config JSON",
        supportsCommercialSafe: true,
        steps: [
          {
            parts: [
              t("In Claude Desktop, open "),
              s("Settings -> Developer -> Edit Config"),
              t("."),
            ],
          },
          {
            parts: [
              t("Open "),
              c("~/Library/Application Support/Claude/claude_desktop_config.json"),
              t(" (macOS) or "),
              c("%APPDATA%\\Claude\\claude_desktop_config.json"),
              t(" (Windows)."),
            ],
          },
          {
            parts: [
              t("Save the "),
              c("mcpServers.nyaya"),
              t(" block above into your configuration file."),
            ],
          },
          {
            parts: [
              t("Fully quit and reopen Claude Desktop so it launches "),
              c("nyaya-mcp"),
              t(" locally via "),
              c("uv"),
              t("."),
            ],
          },
        ],
        tip: "Works on every Claude plan including Free; client briefs never leave your machine. Commercial mode sets NYAYA_COMMERCIAL_SAFE_ONLY=1.",
      };
    }

    const guarded = withRemoteGuard(endpoint, "url", endpoint.url);
    return {
      client: "claude",
      subMode: "claude-web",
      badge: "Streamable HTTP",
      snippetLabel: "Connector URL",
      snippetKind: guarded.snippetKind,
      snippet: guarded.snippet,
      copyAriaLabel: "Copy Claude connector URL",
      supportsCommercialSafe: false,
      metaFields: [
        { label: "Name", value: "Nyaya" },
        { label: "Auth", value: "None" },
        { label: "Transport", value: "Streamable HTTP" },
      ],
      steps: [
        {
          parts: [
            t("Open Claude.ai or Claude Desktop and go to "),
            s("Settings -> Connectors"),
            t("."),
          ],
        },
        {
          parts: [
            t("Click "),
            s("Add custom connector"),
            t(" and enter "),
            c("Nyaya"),
            t(" as the connector name."),
          ],
        },
        {
          parts: [
            t("Paste "),
            c(endpoint.url),
            t(" as the URL, leave authentication as "),
            s("None"),
            t(", and save."),
          ],
        },
        {
          parts: [
            t("Open a chat and verify Nyaya's 15 read-only legal research tools appear under connectors."),
          ],
        },
        {
          parts: [
            t("Custom remote connectors require a paid Claude plan (Pro, Max, Team, or Enterprise). Free users should switch to "),
            s("Desktop Local (stdio)"),
            t(" above."),
          ],
        },
      ],
      tip: "Once added on Claude.ai, the connector syncs across web, desktop, and mobile. Pass commercial_safe_only: true per call when needed.",
    };
  }

  if (client === "gemini") {
    if (resolvedSubMode === "gemini-app") {
      const guarded = withRemoteGuard(endpoint, "url", endpoint.url);
      return {
        client: "gemini",
        subMode: "gemini-app",
        badge: "Remote · HTTP",
        snippetLabel: "Server URL",
        snippetKind: guarded.snippetKind,
        snippet: guarded.snippet,
        copyAriaLabel: "Copy Gemini MCP server URL",
        supportsCommercialSafe: false,
        metaFields: [
          { label: "Name", value: "Nyaya" },
          { label: "Auth", value: "None" },
          { label: "Transport", value: "Streamable HTTP" },
        ],
        steps: [
          {
            parts: [
              t("Open "),
              s("Gemini"),
              t(" on the web ("),
              c("gemini.google.com"),
              t(") or in the "),
              s("Gemini desktop app"),
              t(", then go to "),
              s("Settings -> Connected Apps"),
              t("."),
            ],
          },
          {
            parts: [
              t("Click "),
              s("Add custom app"),
              t(" (or "),
              s("Custom MCP Server"),
              t("), set "),
              s("Name"),
              t(" to "),
              c("Nyaya"),
              t(", and paste the "),
              s("MCP Server URL"),
              t(" above."),
            ],
          },
          {
            parts: [
              t("Leave authentication blank ("),
              s("No authentication"),
              t("; all 15 Nyaya tools are read-only) and save. Connected apps sync across Gemini web, desktop, and mobile."),
            ],
          },
          {
            parts: [
              t("For "),
              s("Google Antigravity"),
              t(" desktop/IDE, open "),
              s("MCP Servers -> Manage MCP Servers -> View raw config"),
              t(" and add "),
              c(`"serverUrl": "${endpoint.url}"`),
              t(" inside "),
              c("~/.gemini/config/mcp_config.json"),
              t("."),
            ],
          },
        ],
        tip: "Custom MCP apps require Gemini Apps Activity enabled on a supported personal or Google Workspace account (Workspace admins must allow custom apps; availability varies by plan and region). For Gemini CLI, Code Assist (VS Code / JetBrains), or local stdio, switch tabs above.",
      };
    }

    if (resolvedSubMode === "gemini-cli-local") {
      return {
        client: "gemini",
        subMode: "gemini-cli-local",
        badge: "CLI · stdio",
        snippetLabel: "Terminal command",
        snippetKind: "bash",
        snippet: buildGeminiLocalCommand(opts.commercialSafeOnly),
        copyAriaLabel: "Copy Gemini CLI local MCP command",
        supportsCommercialSafe: true,
        steps: [
          {
            parts: [
              t("With "),
              c("uv"),
              t(" installed and a local clone of the repo, run the command above (replacing "),
              c("/path/to/nyaya/mcp"),
              t(") to register "),
              c("nyaya-mcp"),
              t(" over local stdio."),
            ],
          },
          {
            parts: [
              t("Start "),
              c("gemini"),
              t(" and run "),
              c("/mcp"),
              t(" to verify "),
              c("nyaya"),
              t(" shows "),
              s("Ready"),
              t("."),
            ],
          },
          {
            parts: [
              t("Queries run locally against the Nyaya corpus with zero API keys for retrieval."),
            ],
          },
        ],
        tip: "Saves under -s user (~/.gemini/settings.json). Commercial mode adds -e NYAYA_COMMERCIAL_SAFE_ONLY=1 to exclude CC-BY-NC datasets.",
      };
    }

    if (resolvedSubMode === "gemini-settings") {
      const guarded = withRemoteGuard(
        endpoint,
        "json",
        buildGeminiSettingsJson(endpoint.url),
      );
      return {
        client: "gemini",
        subMode: "gemini-settings",
        badge: "httpUrl · JSON",
        snippetLabel: "settings.json",
        snippetKind: guarded.snippetKind,
        snippet: guarded.snippet,
        copyAriaLabel: "Copy Gemini settings.json MCP config",
        supportsCommercialSafe: false,
        steps: [
          {
            parts: [
              t("Add "),
              c("mcpServers.nyaya"),
              t(" to "),
              c("~/.gemini/settings.json"),
              t(" (user scope) or "),
              c(".gemini/settings.json"),
              t(" (project scope) for "),
              s("Gemini CLI"),
              t(" and "),
              s("Gemini Code Assist"),
              t(" (VS Code / JetBrains)."),
            ],
          },
          {
            parts: [
              s("Important: "),
              t("Gemini CLI requires "),
              c('"httpUrl"'),
              t(" for Streamable HTTP. Using "),
              c('"url"'),
              t(" silently falls back to legacy SSE and shows "),
              s("Disconnected"),
              t("."),
            ],
          },
          {
            parts: [
              t("Restart "),
              c("gemini"),
              t(" and run "),
              c("/mcp"),
              t(" to confirm "),
              c("nyaya"),
              t(" is "),
              s("Ready"),
              t("."),
            ],
          },
        ],
        tip: 'Always verify the property is named "httpUrl" (not "url") when editing Gemini CLI settings.json directly.',
      };
    }

    const guarded = withRemoteGuard(
      endpoint,
      "bash",
      `gemini mcp add --transport http nyaya ${endpoint.url} -s user`,
    );
    return {
      client: "gemini",
      subMode: "gemini-cli-http",
      badge: "CLI · HTTP",
      snippetLabel: "Terminal command",
      snippetKind: guarded.snippetKind,
      snippet: guarded.snippet,
      copyAriaLabel: "Copy Gemini CLI HTTP MCP command",
      supportsCommercialSafe: false,
      steps: [
        {
          parts: [
            t("Install Gemini CLI if needed: "),
            c("npm i -g @google/gemini-cli"),
            t("."),
          ],
        },
        {
          parts: [
            t("Run the command above ("),
            c("-s user"),
            t(" writes to "),
            c("~/.gemini/settings.json"),
            t(" for all projects)."),
          ],
        },
        {
          parts: [
            t("Launch "),
            c("gemini"),
            t(" and run "),
            c("/mcp"),
            t(" to confirm "),
            c("nyaya"),
            t(" reports "),
            s("Ready"),
            t("."),
          ],
        },
        {
          parts: [
            t("Ask a statute or precedent question, such as "),
            c("Compare BNS s. 103 with IPC s. 302"),
            t(" or "),
            c("Verify 2017 INSC 801"),
            t("."),
          ],
        },
      ],
      tip: "Gemini CLI writes Streamable HTTP servers with httpUrl automatically when --transport http is passed.",
    };
  }

  // client === "chatgpt"
  if (resolvedSubMode === "chatgpt-codex") {
    const guarded = withRemoteGuard(
      endpoint,
      "bash",
      `codex mcp add nyaya --url ${endpoint.url}`,
    );
    return {
      client: "chatgpt",
      subMode: "chatgpt-codex",
      badge: "CLI · HTTP",
      snippetLabel: "Terminal command",
      snippetKind: guarded.snippetKind,
      snippet: guarded.snippet,
      copyAriaLabel: "Copy Codex CLI MCP command",
      supportsCommercialSafe: false,
      steps: [
        {
          parts: [
            t("Run the command above to add "),
            c("[mcp_servers.nyaya]"),
            t(" to "),
            c("~/.codex/config.toml"),
            t("."),
          ],
        },
        {
          parts: [
            t("To run locally over stdio instead, use "),
            c("codex mcp add nyaya -- uv run --directory /path/to/nyaya/mcp nyaya-mcp"),
            t("."),
          ],
        },
        {
          parts: [
            t("Run "),
            c("codex mcp list"),
            t(" to verify the Nyaya server is registered."),
          ],
        },
      ],
      tip: "Codex CLI stores both remote --url and local stdio MCP entries in ~/.codex/config.toml under [mcp_servers.nyaya].",
    };
  }

  const guarded = withRemoteGuard(endpoint, "url", endpoint.url);
  return {
    client: "chatgpt",
    subMode: "chatgpt-web",
    badge: "Developer Mode",
    snippetLabel: "MCP Server URL",
    snippetKind: guarded.snippetKind,
    snippet: guarded.snippet,
    copyAriaLabel: "Copy ChatGPT MCP server URL",
    supportsCommercialSafe: false,
    metaFields: [
      { label: "Name", value: "Nyaya Indian Law" },
      { label: "Auth", value: "No authentication" },
      { label: "Mode", value: "Developer Mode" },
    ],
    steps: [
      {
        parts: [
          t("Enable "),
          s("Developer Mode"),
          t(" under "),
          s("Settings -> Connectors -> Advanced settings"),
          t("."),
        ],
      },
      {
        parts: [
          t("Back in "),
          s("Settings -> Connectors"),
          t(", click "),
          s("Create"),
          t(" and name it "),
          c("Nyaya Indian Law"),
          t("."),
        ],
      },
      {
        parts: [
          t("Paste "),
          c(endpoint.url),
          t(" as the MCP Server URL and select "),
          s("No authentication"),
          t("."),
        ],
      },
      {
        parts: [
          t("Accept the custom connector trust notice and finish creating the connector."),
        ],
      },
      {
        parts: [
          t("In the chat composer "),
          c("+"),
          t(" menu, turn on "),
          s("Developer Mode"),
          t(" and toggle "),
          c("Nyaya Indian Law"),
          t(" on."),
        ],
      },
    ],
    tip: "ChatGPT Connectors require a remote HTTPS endpoint (not local stdio) and a supported plan (Plus, Pro, Business, Enterprise, or Edu).",
  };
}
