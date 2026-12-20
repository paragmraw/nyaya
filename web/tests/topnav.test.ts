// Unit & structural tests for Concept C navigation (src/lib/nav.ts,
// src/components/Topnav.tsx, and src/app/globals.css).
//
// Run with:  npx tsx --test tests/topnav.test.ts

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import {
  getRouteMeta,
  isNavLinkActive,
  LEGAL_LINKS,
  normalizePathname,
  PRIMARY_NAV_LINKS,
  ROUTE_META,
} from "../src/lib/nav";

const ROOT = join(import.meta.dirname, "..");
const SRC = join(ROOT, "src");
const APP = join(SRC, "app");

function collectRoutes(dir: string, prefix: string): string[] {
  const routes: string[] = [];
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    if (statSync(full).isDirectory()) {
      routes.push(...collectRoutes(full, `${prefix}${entry}/`));
    } else if (entry === "page.tsx") {
      routes.push(`/${prefix}`);
    }
  }
  return routes;
}

test("normalizePathname canonicalizes root, missing, and trailing slashes", () => {
  assert.equal(normalizePathname("/"), "/");
  assert.equal(normalizePathname(""), "/");
  assert.equal(normalizePathname(null), "/");
  assert.equal(normalizePathname(undefined), "/");
  assert.equal(normalizePathname("/corpus"), "/corpus/");
  assert.equal(normalizePathname("/corpus/"), "/corpus/");
  assert.equal(normalizePathname("/faq"), "/faq/");
});

test("isNavLinkActive matches '/' strictly and section routes by normalized prefix", () => {
  assert.equal(isNavLinkActive("/", "/"), true);
  assert.equal(isNavLinkActive("/", ""), true);
  assert.equal(isNavLinkActive("/", "/corpus"), false);
  assert.equal(isNavLinkActive("/", "/corpus/"), false);
  assert.equal(isNavLinkActive("/", "/faq/"), false);

  assert.equal(isNavLinkActive("/corpus/", "/corpus"), true);
  assert.equal(isNavLinkActive("/corpus/", "/corpus/"), true);
  assert.equal(isNavLinkActive("/corpus/", "/corpus/bns/"), true);
  assert.equal(isNavLinkActive("/corpus/", "/"), false);
  assert.equal(isNavLinkActive("/corpus/", "/citations/"), false);
});

test("ROUTE_META and getRouteMeta cover all 10 routes in src/app", () => {
  const routes = collectRoutes(APP, "").sort();
  assert.equal(routes.length, 10, `expected 10 app routes, found ${routes.length}: ${routes}`);

  for (const route of routes) {
    assert.ok(
      Object.prototype.hasOwnProperty.call(ROUTE_META, route),
      `ROUTE_META is missing ${route}`,
    );
    const meta = getRouteMeta(route);
    assert.ok(meta.label.trim().length > 0, `empty label for ${route}`);
    assert.ok(meta.description.trim().length > 0, `empty description for ${route}`);

    // Also verify non-trailing-slash lookup resolves to the same metadata.
    if (route !== "/") {
      const noSlash = route.slice(0, -1);
      assert.deepEqual(getRouteMeta(noSlash), meta);
    }
  }

  assert.deepEqual(getRouteMeta("/unknown-route"), {
    label: "unknown-route",
    description: "",
  });
});

test("Topnav.tsx preserves structural, accessibility, and Concept C invariants", () => {
  const topnav = readFileSync(join(SRC, "components", "Topnav.tsx"), "utf8");

  assert.ok(topnav.includes('aria-label="Primary"'), 'missing aria-label="Primary"');
  assert.ok(topnav.includes('aria-label="Breadcrumb"'), 'missing aria-label="Breadcrumb"');

  // Original calligraphic /logo.svg asset (inverted/blended for light & dark themes)
  assert.ok(topnav.includes('src="/logo.svg"'), "Topnav must render /logo.svg");
  assert.ok(!topnav.includes("BrandMark"), "Topnav must not use custom BrandMark SVG");

  // McpConfig popover integration
  assert.ok(
    topnav.includes('<McpConfig variant="block" />'),
    'Topnav must render <McpConfig variant="block" />',
  );

  // LEGAL_LINKS & PRIMARY_NAV_LINKS coverage
  assert.ok(topnav.includes("LEGAL_LINKS"), "Topnav must consume LEGAL_LINKS");
  assert.ok(topnav.includes("PRIMARY_NAV_LINKS"), "Topnav must consume PRIMARY_NAV_LINKS");
  const routes = collectRoutes(APP, "");
  assert.equal(PRIMARY_NAV_LINKS.length, 4);
  for (const link of PRIMARY_NAV_LINKS) {
    assert.ok(routes.includes(link.href), `PRIMARY_NAV_LINKS route missing: ${link.href}`);
  }
  assert.equal(LEGAL_LINKS.length, 6);
  for (const link of LEGAL_LINKS) {
    assert.ok(routes.includes(link.href), `LEGAL_LINKS route missing: ${link.href}`);
    assert.ok(link.note.trim().length > 0, `LEGAL_LINKS note empty for ${link.href}`);
  }

  // Keyboard / focus trap / inertness contracts
  assert.match(topnav, /Escape/);
  assert.match(topnav, /focus\(\)/);
  assert.match(topnav, /preventDefault/);
  assert.ok(
    topnav.includes("inert={!menuOpen || undefined}"),
    "mobile drawer must stay inert when closed",
  );
  assert.ok(
    topnav.includes("--offline-only") && topnav.includes("NYAYA_OFFLINE_ONLY=1"),
    "Topnav legal popover must qualify offline stdio behavior with --offline-only / NYAYA_OFFLINE_ONLY=1",
  );
});

test("globals.css fixes no-JS dark theme icon fallback and styles Topnav classes", () => {
  const css = readFileSync(join(APP, "globals.css"), "utf8");

  const darkFallbackBlock = css.match(
    /@media\s*\(prefers-color-scheme:\s*dark\)\s*\{(?:[^{}]|\{[^}]*\})*html:not\(\[data-theme="light"\]\):not\(\[data-theme="dark"\]\)(?:[^{}]|\{[^}]*\})*\}/,
  );
  assert.ok(darkFallbackBlock, "missing @media (prefers-color-scheme: dark) no-JS fallback block");

  assert.match(
    darkFallbackBlock[0],
    /html:not\(\[data-theme="light"\]\):not\(\[data-theme="dark"\]\)\s+\.theme-icon-moon\s*\{\s*display:\s*none;\s*\}/,
    "no-JS dark theme fallback must hide .theme-icon-moon",
  );
  assert.match(
    darkFallbackBlock[0],
    /html:not\(\[data-theme="light"\]\):not\(\[data-theme="dark"\]\)\s+\.theme-icon-sun\s*\{\s*display:\s*block;\s*\}/,
    "no-JS dark theme fallback must show .theme-icon-sun",
  );

  assert.match(
    css,
    /\.topnav\s+\.logo\s+img\s*\{[^}]*mix-blend-mode:\s*multiply;/,
    "light mode .topnav .logo img must use mix-blend-mode: multiply",
  );
  assert.match(
    css,
    /html\[data-theme="dark"\]\s+\.topnav\s+\.logo\s+img\s*\{[^}]*invert\(1\)[^}]*mix-blend-mode:\s*screen;/,
    "dark mode .topnav .logo img must invert(1) and use mix-blend-mode: screen",
  );
  assert.match(
    css,
    /@media\s*\(prefers-color-scheme:\s*dark\)\s*\{[\s\S]*html:not\(\[data-theme="light"\]\)\s+\.topnav\s+\.logo\s+img\s*\{[^}]*invert\(1\)[^}]*mix-blend-mode:\s*screen;/,
    "OS dark preference fallback must invert(1) and use mix-blend-mode: screen on .topnav .logo img",
  );

  for (const selector of [
    ".topnav-home",
    ".topnav-sticky.scrolled",
    ".topnav-context",
    ".topnav-popover",
    ".topnav-mcp-popover",
    ".topnav-legal-popover",
    ".mobile-nav.open",
    ".mobile-nav-links",
  ]) {
    assert.ok(css.includes(selector), `globals.css missing selector ${selector}`);
  }
});
