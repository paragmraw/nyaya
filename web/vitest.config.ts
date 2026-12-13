import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  test: {
    environment: "happy-dom",
    include: ["tests/ui/**/*.test.tsx"],
    setupFiles: ["./tests/setup-ui.ts"],
    coverage: {
      provider: "v8",
      reporter: ["text", "lcov", "json-summary"],
      include: [
        "src/components/Topnav.tsx",
        "src/components/McpPreviewPanel.tsx",
        "src/components/DirectMcpRunnerTab.tsx",
        "src/components/BriefAuditorTab.tsx",
        "src/components/AskTab.tsx",
        "src/components/ChatComposer.tsx",
        "src/components/CorpusTable.tsx",
        "src/lib/chat/use-chat.ts",
      ],
      thresholds: {
        lines: 70,
        statements: 70,
      },
    },
  },
});
