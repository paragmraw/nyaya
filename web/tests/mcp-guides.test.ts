// Unit tests for MCP client setup guides and endpoint resolution.
//
// Run with:  npx tsx --test tests/mcp-guides.test.ts

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import {
  DEFAULT_SUB_MODE,
  MCP_CLIENT_TABS,
  buildGeminiLocalCommand,
  buildGeminiSettingsJson,
  buildLocalMcpJson,
  buildRemoteMcpJson,
  getMcpGuideView,
  resolveMcpEndpoint,
  type McpClientId,
  type McpGuideStep,
  type McpSubModeId,
} from "../src/lib/mcp-guides";
import { SITE } from "../src/lib/site";

function flattenSteps(steps: McpGuideStep[]): string {
  return steps
    .map((step) =>
      step.parts
        .map((part) => {
          if ("text" in part) return part.text;
          if ("strong" in part) return part.strong;
          return part.code;
        })
        .join(""),
    )
    .join("\n");
}

test("MCP_CLIENT_TABS exposes all 5 tabs and all 9 sub-modes with valid defaults", () => {
  assert.deepEqual(
    MCP_CLIENT_TABS.map((t) => ({ id: t.id, group: t.group })),
    [
      { id: "local", group: "transport" },
      { id: "remote", group: "transport" },
      { id: "claude", group: "harness" },
      { id: "gemini", group: "harness" },
      { id: "chatgpt", group: "harness" },
    ],
  );

  const allSubModes = MCP_CLIENT_TABS.flatMap((t) => t.subModes?.map((s) => s.id) ?? []);
  assert.deepEqual(allSubModes, [
    "claude-web",
    "claude-code",
    "claude-desktop-local",
    "gemini-app",
    "gemini-cli-http",
    "gemini-cli-local",
    "gemini-settings",
    "chatgpt-web",
    "chatgpt-codex",
  ]);

  assert.equal(DEFAULT_SUB_MODE.claude, "claude-web");
  assert.equal(DEFAULT_SUB_MODE.gemini, "gemini-app");
  assert.equal(DEFAULT_SUB_MODE.chatgpt, "chatgpt-web");
  assert.equal(DEFAULT_SUB_MODE.local, undefined);
  assert.equal(DEFAULT_SUB_MODE.remote, undefined);
});

test("resolveMcpEndpoint handles SSR null, trailing slashes, localhost, and production HTTP errors", () => {
  assert.deepEqual(resolveMcpEndpoint(null, true), {
    url: `${SITE}/mcp`,
    insecureError: false,
  });

  assert.deepEqual(resolveMcpEndpoint("https://nyaya.parag.tech/", true), {
    url: "https://nyaya.parag.tech/mcp",
    insecureError: false,
  });

  assert.deepEqual(resolveMcpEndpoint("http://localhost:3000", true), {
    url: "http://localhost:3000/mcp",
    insecureError: false,
  });

  assert.deepEqual(resolveMcpEndpoint("http://127.0.0.1:3000/", true), {
    url: "http://127.0.0.1:3000/mcp",
    insecureError: false,
  });

  assert.deepEqual(resolveMcpEndpoint("http://[::1]:3000/", true), {
    url: "http://[::1]:3000/mcp",
    insecureError: false,
  });

  assert.deepEqual(resolveMcpEndpoint("http://localhost.evil.com", true), {
    url: "http://localhost.evil.com/mcp",
    insecureError: true,
  });

  assert.deepEqual(resolveMcpEndpoint("http://evil.com/?localhost", true), {
    url: "http://evil.com/?localhost/mcp",
    insecureError: true,
  });

  assert.deepEqual(resolveMcpEndpoint("http://[invalid", true), {
    url: "http://[invalid/mcp",
    insecureError: true,
  });

  assert.deepEqual(resolveMcpEndpoint("http://insecure.invalid", true), {
    url: "http://insecure.invalid/mcp",
    insecureError: true,
  });

  assert.deepEqual(resolveMcpEndpoint("http://insecure.invalid", false), {
    url: "http://insecure.invalid/mcp",
    insecureError: false,
  });
});

test("buildLocalMcpJson builds stdio uv config with optional commercial-safe env", () => {
  const plain = JSON.parse(buildLocalMcpJson(false));
  assert.deepEqual(plain, {
    mcpServers: {
      nyaya: {
        command: "uv",
        args: ["run", "--directory", "/path/to/nyaya/mcp", "nyaya-mcp"],
      },
    },
  });

  const safe = JSON.parse(buildLocalMcpJson(true));
  assert.deepEqual(safe, {
    mcpServers: {
      nyaya: {
        command: "uv",
        args: ["run", "--directory", "/path/to/nyaya/mcp", "nyaya-mcp"],
        env: {
          NYAYA_COMMERCIAL_SAFE_ONLY: "1",
        },
      },
    },
  });
});

test("buildRemoteMcpJson sets url and omits non-standard transport key", () => {
  const parsed = JSON.parse(buildRemoteMcpJson("https://nyaya.parag.tech/mcp"));
  assert.deepEqual(parsed, {
    mcpServers: {
      nyaya: {
        url: "https://nyaya.parag.tech/mcp",
      },
    },
  });
  assert.equal("transport" in parsed.mcpServers.nyaya, false);
});

test("buildGeminiSettingsJson uses httpUrl and omits url", () => {
  const raw = buildGeminiSettingsJson("https://nyaya.parag.tech/mcp");
  const parsed = JSON.parse(raw);
  assert.deepEqual(parsed, {
    mcpServers: {
      nyaya: {
        httpUrl: "https://nyaya.parag.tech/mcp",
      },
    },
  });
  assert.equal("url" in parsed.mcpServers.nyaya, false);
});

test("buildGeminiLocalCommand formats user-scoped uv commands with optional env flag", () => {
  assert.equal(
    buildGeminiLocalCommand(false),
    "gemini mcp add -s user nyaya -- uv run --directory /path/to/nyaya/mcp nyaya-mcp",
  );
  assert.equal(
    buildGeminiLocalCommand(true),
    "gemini mcp add -s user -e NYAYA_COMMERCIAL_SAFE_ONLY=1 nyaya -- uv run --directory /path/to/nyaya/mcp nyaya-mcp",
  );
});

test("local and remote transport tabs return expected views and key instructions", () => {
  const localView = getMcpGuideView("local", undefined, {
    origin: null,
    isProd: true,
    commercialSafeOnly: true,
  });
  assert.equal(localView.client, "local");
  assert.equal(localView.subMode, undefined);
  assert.equal(localView.snippetKind, "json");
  assert.equal(localView.supportsCommercialSafe, true);
  assert.equal(localView.steps.length, 2);
  assert.match(localView.snippet, /NYAYA_COMMERCIAL_SAFE_ONLY/);
  const localText = flattenSteps(localView.steps);
  for (const term of [
    "Cursor",
    "Windsurf",
    "Antigravity",
    "OpenCode",
    "opencode.json",
    "opencode.jsonc",
    "mcp.servers.nyaya",
    'type: "local"',
    'command: ["uv", "run", "--directory", "/path/to/nyaya/mcp", "nyaya-mcp"]',
    "uv",
    "/path/to/nyaya/mcp",
    "NYAYA_MANIFEST_URL",
    "nyaya-mcp sync",
    "--data-dir",
  ]) {
    assert.ok(localText.includes(term), `local steps missing ${term}`);
  }

  const remoteView = getMcpGuideView("remote", undefined, {
    origin: null,
    isProd: true,
    commercialSafeOnly: false,
  });
  assert.equal(remoteView.client, "remote");
  assert.equal(remoteView.subMode, undefined);
  assert.equal(remoteView.snippetKind, "json");
  assert.equal(remoteView.supportsCommercialSafe, false);
  assert.equal(remoteView.steps.length, 2);
  assert.deepEqual(remoteView.metaFields, [
    { label: "Endpoint", value: "/mcp" },
    { label: "Auth", value: "None" },
    { label: "Tools", value: "15 read-only" },
  ]);
  assert.match(remoteView.snippet, /https:\/\/nyaya\.parag\.tech\/mcp/);
});

test("claude sub-modes return accurate snippets, meta fields, and instructions", () => {
  const opts = { origin: null, isProd: true, commercialSafeOnly: false };

  // Default sub-mode fallback
  const webDefault = getMcpGuideView("claude", undefined, opts);
  assert.equal(webDefault.subMode, "claude-web");
  assert.equal(webDefault.snippetKind, "url");
  assert.equal(webDefault.snippet, `${SITE}/mcp`);
  assert.equal(webDefault.supportsCommercialSafe, false);
  assert.equal(webDefault.steps.length, 5);
  assert.deepEqual(webDefault.metaFields, [
    { label: "Name", value: "Nyaya" },
    { label: "Auth", value: "None" },
    { label: "Transport", value: "Streamable HTTP" },
  ]);
  const webText = flattenSteps(webDefault.steps);
  for (const term of [
    "Settings -> Connectors",
    "Add custom connector",
    "Desktop Local (stdio)",
  ]) {
    assert.ok(webText.includes(term), `claude-web steps missing ${term}`);
  }

  const codeView = getMcpGuideView("claude", "claude-code", opts);
  assert.equal(codeView.subMode, "claude-code");
  assert.equal(codeView.snippetKind, "bash");
  assert.equal(codeView.snippet, `claude mcp add --transport http nyaya ${SITE}/mcp`);
  assert.equal(codeView.supportsCommercialSafe, false);
  assert.equal(codeView.steps.length, 3);
  const codeText = flattenSteps(codeView.steps);
  for (const term of [
    "--scope user",
    "claude mcp add nyaya -- uv run --directory /path/to/nyaya/mcp nyaya-mcp",
    "-e NYAYA_COMMERCIAL_SAFE_ONLY=1",
    "/mcp",
  ]) {
    assert.ok(codeText.includes(term), `claude-code steps missing ${term}`);
  }

  const desktopLocal = getMcpGuideView("claude", "claude-desktop-local", {
    origin: null,
    isProd: true,
    commercialSafeOnly: true,
  });
  assert.equal(desktopLocal.subMode, "claude-desktop-local");
  assert.equal(desktopLocal.snippetKind, "json");
  assert.equal(desktopLocal.supportsCommercialSafe, true);
  assert.equal(desktopLocal.steps.length, 4);
  assert.match(desktopLocal.snippet, /NYAYA_COMMERCIAL_SAFE_ONLY/);
  const desktopText = flattenSteps(desktopLocal.steps);
  for (const term of [
    "Settings -> Developer -> Edit Config",
    "claude_desktop_config.json",
    "%APPDATA%\\Claude\\claude_desktop_config.json",
    "mcpServers.nyaya",
  ]) {
    assert.ok(desktopText.includes(term), `claude-desktop-local steps missing ${term}`);
  }
});

test("gemini sub-modes return accurate snippets and httpUrl warning", () => {
  const opts = { origin: null, isProd: true, commercialSafeOnly: false };

  const appDefault = getMcpGuideView("gemini", undefined, opts);
  assert.equal(appDefault.subMode, "gemini-app");
  assert.equal(appDefault.snippetKind, "url");
  assert.equal(appDefault.snippet, `${SITE}/mcp`);
  assert.equal(appDefault.supportsCommercialSafe, false);
  assert.equal(appDefault.steps.length, 4);
  assert.deepEqual(appDefault.metaFields, [
    { label: "Name", value: "Nyaya" },
    { label: "Auth", value: "None" },
    { label: "Transport", value: "Streamable HTTP" },
  ]);
  const appText = flattenSteps(appDefault.steps);
  for (const term of [
    "gemini.google.com",
    "Settings -> Connected Apps",
    "Add custom app",
    "No authentication",
    "serverUrl",
    "~/.gemini/config/mcp_config.json",
  ]) {
    assert.ok(appText.includes(term), `gemini-app steps missing ${term}`);
  }
  assert.match(appDefault.tip, /Workspace/i);

  const cliHttp = getMcpGuideView("gemini", "gemini-cli-http", opts);
  assert.equal(cliHttp.subMode, "gemini-cli-http");
  assert.equal(cliHttp.snippetKind, "bash");
  assert.equal(cliHttp.snippet, `gemini mcp add --transport http nyaya ${SITE}/mcp -s user`);
  assert.equal(cliHttp.supportsCommercialSafe, false);
  assert.equal(cliHttp.steps.length, 4);
  const httpText = flattenSteps(cliHttp.steps);
  for (const term of ["@google/gemini-cli", "-s user", "/mcp", "Ready"]) {
    assert.ok(httpText.includes(term), `gemini-cli-http steps missing ${term}`);
  }

  const cliLocal = getMcpGuideView("gemini", "gemini-cli-local", {
    origin: null,
    isProd: true,
    commercialSafeOnly: true,
  });
  assert.equal(cliLocal.subMode, "gemini-cli-local");
  assert.equal(cliLocal.snippetKind, "bash");
  assert.equal(
    cliLocal.snippet,
    "gemini mcp add -s user -e NYAYA_COMMERCIAL_SAFE_ONLY=1 nyaya -- uv run --directory /path/to/nyaya/mcp nyaya-mcp",
  );
  assert.equal(cliLocal.supportsCommercialSafe, true);
  assert.equal(cliLocal.steps.length, 3);

  const settingsView = getMcpGuideView("gemini", "gemini-settings", opts);
  assert.equal(settingsView.subMode, "gemini-settings");
  assert.equal(settingsView.snippetKind, "json");
  assert.equal(settingsView.supportsCommercialSafe, false);
  assert.equal(settingsView.steps.length, 3);
  const parsedSettings = JSON.parse(settingsView.snippet);
  assert.equal(parsedSettings.mcpServers.nyaya.httpUrl, `${SITE}/mcp`);
  assert.equal("url" in parsedSettings.mcpServers.nyaya, false);
  const settingsText = flattenSteps(settingsView.steps);
  for (const term of [
    "httpUrl",
    "Disconnected",
    "~/.gemini/settings.json",
    ".gemini/settings.json",
  ]) {
    assert.ok(settingsText.includes(term), `gemini-settings steps missing ${term}`);
  }
});

test("chatgpt sub-modes return accurate snippets, meta fields, and instructions", () => {
  const opts = { origin: null, isProd: true, commercialSafeOnly: false };

  const webView = getMcpGuideView("chatgpt", undefined, opts);
  assert.equal(webView.subMode, "chatgpt-web");
  assert.equal(webView.snippetKind, "url");
  assert.equal(webView.snippet, `${SITE}/mcp`);
  assert.equal(webView.supportsCommercialSafe, false);
  assert.equal(webView.steps.length, 5);
  assert.deepEqual(webView.metaFields, [
    { label: "Name", value: "Nyaya Indian Law" },
    { label: "Auth", value: "No authentication" },
    { label: "Mode", value: "Developer Mode" },
  ]);
  const webText = flattenSteps(webView.steps);
  for (const term of [
    "Settings -> Connectors -> Advanced settings",
    "Create",
    "No authentication",
    "Developer Mode",
  ]) {
    assert.ok(webText.includes(term), `chatgpt-web steps missing ${term}`);
  }
  assert.match(webView.tip, /remote HTTPS/i);

  const codexView = getMcpGuideView("chatgpt", "chatgpt-codex", opts);
  assert.equal(codexView.subMode, "chatgpt-codex");
  assert.equal(codexView.snippetKind, "bash");
  assert.equal(codexView.snippet, `codex mcp add nyaya --url ${SITE}/mcp`);
  assert.equal(codexView.supportsCommercialSafe, false);
  assert.equal(codexView.steps.length, 3);
  const codexText = flattenSteps(codexView.steps);
  for (const term of [
    "~/.codex/config.toml",
    "[mcp_servers.nyaya]",
    "codex mcp add nyaya -- uv run --directory /path/to/nyaya/mcp nyaya-mcp",
    "codex mcp list",
  ]) {
    assert.ok(codexText.includes(term), `chatgpt-codex steps missing ${term}`);
  }
});

test("insecure production HTTP origin forces INSECURE_ORIGIN json only on remote-HTTP views", () => {
  const insecureOpts = {
    origin: "http://prod.example.org",
    isProd: true,
    commercialSafeOnly: false,
  };
  const expectedError = JSON.stringify(
    {
      error: "INSECURE_ORIGIN",
      message: "MCP URL must be HTTPS in production.",
    },
    null,
    2,
  );

  const remoteTargets: Array<[McpClientId, McpSubModeId | undefined]> = [
    ["remote", undefined],
    ["claude", "claude-web"],
    ["claude", "claude-code"],
    ["gemini", "gemini-app"],
    ["gemini", "gemini-cli-http"],
    ["gemini", "gemini-settings"],
    ["chatgpt", "chatgpt-web"],
    ["chatgpt", "chatgpt-codex"],
  ];

  for (const [client, subMode] of remoteTargets) {
    const view = getMcpGuideView(client, subMode, insecureOpts);
    assert.equal(view.snippetKind, "json", `${client}/${subMode} should force json kind`);
    assert.equal(view.snippet, expectedError, `${client}/${subMode} should return INSECURE_ORIGIN`);
  }

  const localTargets: Array<[McpClientId, McpSubModeId | undefined]> = [
    ["local", undefined],
    ["claude", "claude-desktop-local"],
    ["gemini", "gemini-cli-local"],
  ];

  for (const [client, subMode] of localTargets) {
    const view = getMcpGuideView(client, subMode, insecureOpts);
    assert.ok(!view.snippet.includes("INSECURE_ORIGIN"), `${client}/${subMode} should stay local`);
  }
});

test("zero em dashes (\\u2014) exist in mcp-guides source, tests, or generated guide views", () => {
  const root = join(import.meta.dirname, "..");
  const libSrc = readFileSync(join(root, "src", "lib", "mcp-guides.ts"), "utf8");
  const testSrc = readFileSync(join(root, "tests", "mcp-guides.test.ts"), "utf8");
  assert.ok(!libSrc.includes("\u2014"), "em dash found in web/src/lib/mcp-guides.ts");
  assert.ok(!testSrc.includes("\u2014"), "em dash found in web/tests/mcp-guides.test.ts");

  const targets: Array<[McpClientId, McpSubModeId | undefined]> = [
    ["local", undefined],
    ["remote", undefined],
    ["claude", "claude-web"],
    ["claude", "claude-code"],
    ["claude", "claude-desktop-local"],
    ["gemini", "gemini-app"],
    ["gemini", "gemini-cli-http"],
    ["gemini", "gemini-cli-local"],
    ["gemini", "gemini-settings"],
    ["chatgpt", "chatgpt-web"],
    ["chatgpt", "chatgpt-codex"],
  ];
  for (const [client, subMode] of targets) {
    const view = getMcpGuideView(client, subMode, {
      origin: null,
      isProd: true,
      commercialSafeOnly: true,
    });
    const combined = [
      view.badge,
      view.snippetLabel,
      view.snippet,
      view.copyAriaLabel,
      view.tip,
      flattenSteps(view.steps),
      ...(view.metaFields?.flatMap((m) => [m.label, m.value]) ?? []),
    ].join("\n");
    assert.ok(!combined.includes("\u2014"), `em dash found in view ${client}/${subMode}`);
  }
});

test("McpConfig.tsx preserves WAI-ARIA tablist, keyboard nav, and SSR origin invariants", () => {
  const root = join(import.meta.dirname, "..");
  const compSrc = readFileSync(join(root, "src", "components", "McpConfig.tsx"), "utf8");
  for (const token of [
    'role="tablist"',
    'role="tab"',
    'role="tabpanel"',
    'role="status"',
    "useSyncExternalStore",
    "ArrowRight",
    "ArrowLeft",
    "Home",
    "End",
    "NYAYA_COMMERCIAL_SAFE_ONLY=1",
  ]) {
    assert.ok(compSrc.includes(token), `McpConfig.tsx missing ${token}`);
  }
  assert.ok(!compSrc.includes("dangerouslySetInnerHTML"), "McpConfig.tsx must not use dangerouslySetInnerHTML");
});

test("no mcp-guides source or generated guide view references uvx or PyPI", () => {
  const root = join(import.meta.dirname, "..");
  const libSrc = readFileSync(join(root, "src", "lib", "mcp-guides.ts"), "utf8");
  assert.doesNotMatch(libSrc, /\buvx\b/i, "found uvx reference in web/src/lib/mcp-guides.ts");
  assert.doesNotMatch(libSrc, /\bpypi\b/i, "found PyPI reference in web/src/lib/mcp-guides.ts");

  const targets: Array<[McpClientId, McpSubModeId | undefined]> = [
    ["local", undefined],
    ["remote", undefined],
    ["claude", "claude-web"],
    ["claude", "claude-code"],
    ["claude", "claude-desktop-local"],
    ["gemini", "gemini-app"],
    ["gemini", "gemini-cli-http"],
    ["gemini", "gemini-cli-local"],
    ["gemini", "gemini-settings"],
    ["chatgpt", "chatgpt-web"],
    ["chatgpt", "chatgpt-codex"],
  ];
  for (const commercialSafeOnly of [false, true]) {
    for (const [client, subMode] of targets) {
      const view = getMcpGuideView(client, subMode, {
        origin: null,
        isProd: true,
        commercialSafeOnly,
      });
      const combined = [
        view.badge,
        view.snippetLabel,
        view.snippet,
        view.copyAriaLabel,
        view.tip,
        flattenSteps(view.steps),
        ...(view.metaFields?.flatMap((m) => [m.label, m.value]) ?? []),
      ].join("\n");
      assert.doesNotMatch(
        combined,
        /\buvx\b/i,
        `found uvx reference in ${client}/${subMode} (commercialSafeOnly=${commercialSafeOnly})`,
      );
      assert.doesNotMatch(
        combined,
        /\bpypi\b/i,
        `found PyPI reference in ${client}/${subMode} (commercialSafeOnly=${commercialSafeOnly})`,
      );
    }
  }
});
