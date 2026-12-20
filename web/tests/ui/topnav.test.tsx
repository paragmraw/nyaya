import type { AnchorHTMLAttributes, ReactNode } from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import Topnav from "@/components/Topnav";

let mockPathname = "/";

vi.mock("next/navigation", () => ({
  usePathname: () => mockPathname,
}));

vi.mock("next/link", () => ({
  default: ({
    href,
    children,
    ...rest
  }: AnchorHTMLAttributes<HTMLAnchorElement> & { href: string; children: ReactNode }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

vi.mock("next/image", () => ({
  default: ({
    src,
    alt,
    width,
    height,
  }: {
    src: string;
    alt: string;
    width?: number;
    height?: number;
  }) => (
    // eslint-disable-next-line @next/next/no-img-element
    <img src={src} alt={alt} width={width} height={height} />
  ),
}));

describe("Topnav", () => {
  beforeEach(() => {
    mockPathname = "/";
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
    vi.restoreAllMocks();
  });

  it("renders Primary navigation landmark and marks active link on '/'", () => {
    mockPathname = "/";
    render(<Topnav />);

    const primaryNav = screen.getByRole("navigation", { name: "Primary" });
    expect(primaryNav).toBeInTheDocument();

    const studioLink = within(primaryNav).getByRole("link", { name: "Studio" });
    const corpusLink = within(primaryNav).getByRole("link", { name: "Corpus" });
    expect(studioLink).toHaveAttribute("aria-current", "page");
    expect(corpusLink).not.toHaveAttribute("aria-current");
    expect(screen.queryByRole("navigation", { name: "Breadcrumb" })).not.toBeInTheDocument();
  });

  it("marks Corpus active with aria-current='page' and shows breadcrumb on '/corpus/'", () => {
    mockPathname = "/corpus/";
    render(<Topnav />);

    const primaryNav = screen.getByRole("navigation", { name: "Primary" });
    const studioLink = within(primaryNav).getByRole("link", { name: "Studio" });
    const corpusLink = within(primaryNav).getByRole("link", { name: "Corpus" });

    expect(corpusLink).toHaveAttribute("aria-current", "page");
    expect(studioLink).not.toHaveAttribute("aria-current");

    const breadcrumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(within(breadcrumb).getByText("Corpus")).toHaveAttribute("aria-current", "page");
  });

  it("toggles mobile menu open and closed and closes on Escape", async () => {
    const user = userEvent.setup();
    render(<Topnav />);

    const toggle = screen.getByRole("button", { name: "Toggle navigation menu" });
    const mobileNav = document.getElementById("mobile-nav");
    expect(mobileNav).not.toBeNull();
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(mobileNav).toHaveAttribute("aria-hidden", "true");
    expect(mobileNav).not.toHaveClass("open");

    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(mobileNav).toHaveAttribute("aria-hidden", "false");
    expect(mobileNav).toHaveClass("open");

    await user.keyboard("{Escape}");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(mobileNav).toHaveAttribute("aria-hidden", "true");
  });

  it("opens and closes Connect MCP and Legal & FAQ popovers", async () => {
    const user = userEvent.setup();
    mockPathname = "/";
    render(<Topnav />);

    await user.click(screen.getByRole("button", { name: /Connect MCP/i }));
    expect(screen.getByRole("dialog", { name: "Connect Nyaya MCP server" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Close Connect MCP dialog" }));
    expect(screen.queryByRole("dialog", { name: "Connect Nyaya MCP server" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Legal & FAQ/i }));
    const legalDialog = screen.getByRole("dialog", { name: "Legal and trust information" });
    expect(legalDialog).toBeInTheDocument();
    expect(legalDialog).toHaveTextContent(/--offline-only/i);
    expect(legalDialog).toHaveTextContent(/NYAYA_OFFLINE_ONLY=1/);
  });
});
