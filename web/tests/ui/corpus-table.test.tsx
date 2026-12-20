import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import CorpusTable from "@/components/CorpusTable";
import { BASELINE_COUNTS, CURATED } from "@/lib/data";

describe("CorpusTable", () => {
  const originalScrollIntoView = Element.prototype.scrollIntoView;

  beforeEach(() => {
    window.history.replaceState(null, "", "/");
    Element.prototype.scrollIntoView = vi.fn();
    if (typeof window.matchMedia !== "function") {
      Object.defineProperty(window, "matchMedia", {
        writable: true,
        value: vi.fn().mockImplementation((query: string) => ({
          matches: false,
          media: query,
          onchange: null,
          addListener: vi.fn(),
          removeListener: vi.fn(),
          addEventListener: vi.fn(),
          removeEventListener: vi.fn(),
          dispatchEvent: vi.fn(),
        })),
      });
    }
  });

  afterEach(() => {
    window.history.replaceState(null, "", "/");
    Element.prototype.scrollIntoView = originalScrollIntoView;
    vi.restoreAllMocks();
  });

  it("filters rows by category, commercial-safe, and status", async () => {
    const user = userEvent.setup();
    render(<CorpusTable acts={[{ short_name: "IPC", as_of: "2026-12-01" }]} />);

    const tbody = document.querySelector(".corpus-table tbody") as HTMLElement;
    expect(within(tbody).getAllByRole("row")).toHaveLength(CURATED.length);

    const catBar = screen.getByRole("group", { name: "Filter by category" });
    await user.click(within(catBar).getByRole("button", { name: "Judiciary" }));
    const judiciaryRows = within(tbody).getAllByRole("row");
    expect(judiciaryRows.length).toBeGreaterThan(0);
    expect(judiciaryRows.length).toBeLessThan(CURATED.length);
    for (const row of judiciaryRows) {
      expect(within(row).getByText("Judiciary")).toBeInTheDocument();
    }

    await user.click(within(catBar).getByRole("button", { name: "Commercial-Safe Only" }));
    expect(within(tbody).queryByText("Non-commercial")).not.toBeInTheDocument();

    await user.click(within(catBar).getByRole("button", { name: "All" }));
    expect(within(tbody).getAllByRole("row")).toHaveLength(CURATED.length);

    const statusBar = screen.getByRole("group", { name: "Filter by status" });
    await user.click(within(statusBar).getByRole("button", { name: "Coming" }));
    const comingRows = within(tbody).getAllByRole("row");
    expect(comingRows.length).toBeGreaterThan(0);
    for (const row of comingRows) {
      expect(within(row).getByText("Coming")).toBeInTheDocument();
    }
  });

  it("sorts rows ascending and descending when clicking column headers", async () => {
    const user = userEvent.setup();
    render(<CorpusTable acts={[]} />);

    const sourceBtn = screen.getByRole("button", { name: /Sort by Source/i });
    const sourceTh = sourceBtn.closest("th")!;
    expect(sourceTh).toHaveAttribute("aria-sort", "none");

    await user.click(sourceBtn);
    expect(sourceTh).toHaveAttribute("aria-sort", "ascending");
    const ascFirstName = document.querySelector(".corpus-table tbody tr td .ct-name")?.textContent;

    await user.click(sourceBtn);
    expect(sourceTh).toHaveAttribute("aria-sort", "descending");
    const descFirstName = document.querySelector(".corpus-table tbody tr td .ct-name")?.textContent;

    expect(ascFirstName).toBeTruthy();
    expect(descFirstName).toBeTruthy();
    expect(ascFirstName).not.toBe(descFirstName);
    expect(ascFirstName!.localeCompare(descFirstName!)).toBeLessThan(0);
  });

  it("highlights and scrolls to matching act when highlightAct is provided", () => {
    render(<CorpusTable acts={[{ short_name: "IPC", as_of: "2099-01-15" }]} highlightAct="IPC" />);

    expect(Element.prototype.scrollIntoView).toHaveBeenCalledTimes(1);
    expect(screen.getByText("2099-01-15")).toBeInTheDocument();
  });

  it("renders live counts instead of stale curated strings when counts prop is passed", () => {
    render(
      <CorpusTable
        acts={[]}
        counts={{
          ...BASELINE_COUNTS,
          sc_judgments: 48147,
          hc_judgments: 20910204,
          tribunal_orders: 813215,
          district_court_records: 80935944,
          regulators: 12152,
          populated_tribunals: 15,
          tribunals: 24,
        }}
      />,
    );

    expect(screen.getByText(/48,147 judgments/)).toBeInTheDocument();
    expect(screen.getByText(/2,09,10,204 orders\/metadata/)).toBeInTheDocument();
    expect(screen.getByText(/8,13,215 matters across 15 populated forums/)).toBeInTheDocument();
    expect(screen.getByText(/12,152 instruments/)).toBeInTheDocument();
  });
});
