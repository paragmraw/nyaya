import { expect, test } from "@playwright/test";

test.describe("Nyaya Web Smoke E2E", () => {
  test("home page loads cleanly with Primary nav, 3-tab studio switching, Direct MCP Runner, and Brief Auditor", async ({
    page,
  }) => {
    const pageErrors: Error[] = [];
    page.on("pageerror", (err) => pageErrors.push(err));

    const response = await page.goto("/");
    expect(response?.status()).toBe(200);

    const title = await page.title();
    expect(title.trim().length).toBeGreaterThan(0);

    const primaryNav = page.getByRole("navigation", { name: "Primary" });
    await expect(primaryNav).toBeVisible();

    // 3-Tab Studio switching
    const tablist = page.getByRole("tablist", { name: "Nyaya MCP Workspace Modes" });
    const askTab = tablist.getByRole("tab", { name: "Ask" });
    const runnerTab = tablist.getByRole("tab", { name: "Direct MCP Runner" });
    const auditorTab = tablist.getByRole("tab", { name: "Brief Citation Auditor" });

    await expect(askTab).toHaveAttribute("aria-selected", "true");
    await runnerTab.click();
    await expect(runnerTab).toHaveAttribute("aria-selected", "true");

    // Direct MCP Runner executing corpus_status against /api/mcp-preview/call
    await page.locator("#runner-tool-select").selectOption("corpus_status");
    const [mcpCallResponse] = await Promise.all([
      page.waitForResponse(
        (res) => res.url().includes("/api/mcp-preview/call") && res.request().method() === "POST",
      ),
      page.getByRole("button", { name: "Run MCP Tool" }).click(),
    ]);
    expect(mcpCallResponse.status()).toBe(200);
    await expect(page.locator("#mcp-panel-view-runner .studio-output-body .studio-empty")).toHaveCount(0);

    // Switch to Brief Citation Auditor and audit an IPC Section 420 snippet against /api/audit-brief
    await auditorTab.click();
    await expect(auditorTab).toHaveAttribute("aria-selected", "true");

    const draftInput = page.locator("#auditor-draft-text");
    await draftInput.fill("The FIR alleges cheating under IPC Section 420 prior to July 2024.");

    const [auditResponse] = await Promise.all([
      page.waitForResponse(
        (res) => res.url().includes("/api/audit-brief") && res.request().method() === "POST",
      ),
      page.getByRole("button", { name: "Audit Citations" }).click(),
    ]);
    expect(auditResponse.status()).toBe(200);
    await expect(page.locator(".auditor-summary-bar")).toBeVisible();
    await expect(page.locator(".audit-finding").first()).toBeVisible();

    expect(pageErrors).toEqual([]);
  });

  test("/corpus/ loads and filters rows", async ({ page }) => {
    const pageErrors: Error[] = [];
    page.on("pageerror", (err) => pageErrors.push(err));

    const response = await page.goto("/corpus/");
    expect(response?.status()).toBe(200);

    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    const rows = page.locator(".corpus-table tbody tr");
    const totalCount = await rows.count();
    expect(totalCount).toBeGreaterThan(0);

    const catGroup = page.getByRole("group", { name: "Filter by category" });
    await catGroup.getByRole("button", { name: "Judiciary" }).click();

    const filteredCount = await rows.count();
    expect(filteredCount).toBeGreaterThan(0);
    expect(filteredCount).toBeLessThan(totalCount);

    await catGroup.getByRole("button", { name: "All" }).click();
    await expect(rows).toHaveCount(totalCount);
    expect(pageErrors).toEqual([]);
  });
});
