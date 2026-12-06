// Shared navigation, legal/trust routes, and pathname helpers.
// Single source of truth for Topnav, Breadcrumb, and Footer.

export const PRIMARY_NAV_LINKS = [
  { href: "/", label: "Studio" },
  { href: "/corpus/", label: "Corpus" },
  { href: "/citations/", label: "Citations" },
  { href: "/architecture/", label: "Architecture" },
] as const;

export const LEGAL_LINKS = [
  { href: "/privacy/", label: "Privacy", note: "Browser sessionStorage · NVIDIA NIM preview" },
  { href: "/terms/", label: "Terms", note: "Apache-2.0 code · CC-BY / NC corpus" },
  { href: "/disclaimer/", label: "Disclaimer", note: "Not legal advice · verify before filing" },
  { href: "/faq/", label: "FAQ", note: "Coverage, OCR & rate limits" },
  { href: "/contact/", label: "Contact", note: "Maintainer email & security reporting" },
  { href: "/accessibility/", label: "Accessibility", note: "WCAG 2.2 AA practices & keyboard access" },
] as const;

export interface RouteMeta {
  label: string;
  description: string;
}

export const ROUTE_META: Record<string, RouteMeta> = {
  "/": {
    label: "Home",
    description: "Conversational Indian law studio & MCP preview",
  },
  "/corpus/": {
    label: "Corpus",
    description: "Statutes, regulators, tribunals & judgment datasets",
  },
  "/citations/": {
    label: "Citations",
    description: "Verified statutory & judicial citation grammar",
  },
  "/architecture/": {
    label: "Architecture",
    description: "Zero-database retrieval pipeline & 15 MCP tools",
  },
  "/privacy/": {
    label: "Privacy",
    description: "Browser storage, rate limits & NVIDIA NIM disclosure",
  },
  "/terms/": {
    label: "Terms",
    description: "Apache-2.0 code & CC-BY / NC corpus licenses",
  },
  "/disclaimer/": {
    label: "Disclaimer",
    description: "Research tool only; not legal advice",
  },
  "/faq/": {
    label: "FAQ",
    description: "Corpus coverage, OCR & usage limits",
  },
  "/contact/": {
    label: "Contact",
    description: "Maintainer email & security vulnerability reporting",
  },
  "/accessibility/": {
    label: "Accessibility",
    description: "Keyboard navigation, contrast & motion support",
  },
};

export function normalizePathname(pathname: string | null | undefined): string {
  if (!pathname) return "/";
  const trimmed = pathname.trim().replace(/^\/+|\/+$/g, "");
  if (!trimmed) return "/";
  return `/${trimmed}/`;
}

export function isNavLinkActive(
  href: string,
  pathname: string | null | undefined,
): boolean {
  const current = normalizePathname(pathname);
  if (href === "/") return current === "/";
  const target = normalizePathname(href);
  return current === target || current.startsWith(target);
}

export function getRouteMeta(pathname: string | null | undefined): RouteMeta {
  const normalized = normalizePathname(pathname);
  if (Object.prototype.hasOwnProperty.call(ROUTE_META, normalized)) {
    return ROUTE_META[normalized];
  }
  const segment = normalized.replace(/^\/|\/$/g, "").split("/").pop() || "";
  return { label: segment, description: "" };
}
