"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { API_VERSION } from "@/lib/site";
import { REPO_URL } from "@/lib/legal-facts";
import {
  getRouteMeta,
  isNavLinkActive,
  LEGAL_LINKS,
  normalizePathname,
  PRIMARY_NAV_LINKS,
} from "@/lib/nav";
import { applyTheme, currentTheme, THEME_STORAGE_KEY } from "@/lib/theme";
import McpConfig from "@/components/McpConfig";

type PopoverKind = "legal" | "mcp";

const FOCUSABLE_SELECTOR =
  'a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])';

// Subscribe to <html data-theme> so components re-render when the theme
// changes (via the pre-paint script, the toggle, or the OS listener).
function subscribeToTheme(onChange: () => void): () => void {
  const observer = new MutationObserver(onChange);
  observer.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ["data-theme"],
  });
  window.addEventListener("storage", onChange);
  return () => {
    observer.disconnect();
    window.removeEventListener("storage", onChange);
  };
}

// Sun / moon glyphs for the theme toggle. Both icons are always rendered and
// visibility is driven purely by CSS ([data-theme] on <html>), so the markup
// matches the server HTML exactly, so there is no hydration flicker. The moon shows in
// light mode, the sun in dark mode (the icon names the current scheme).
function ThemeIcon({ variant }: { variant: "sun" | "moon" }) {
  return variant === "sun" ? (
    <svg className="theme-icon theme-icon-sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32 1.41 1.41M2 12h2m16 0h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41" />
    </svg>
  ) : (
    <svg className="theme-icon theme-icon-moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
      <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" />
    </svg>
  );
}

function BrandMark() {
  return (
    <svg
      className="logo-mark"
      width="22"
      height="22"
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
      focusable="false"
    >
      <path
        d="M12 4.5V19.5M8.5 19.5H15.5M5 7.5H19"
        stroke="currentColor"
        strokeWidth="1.75"
        strokeLinecap="round"
      />
      <path
        d="M5 7.5L3 13H7L5 7.5M3 13C3 14.1 3.9 15 5 15C6.1 15 7 14.1 7 13M19 7.5L17 13H21L19 7.5M17 13C17 14.1 17.9 15 19 15C20.1 15 21 14.1 21 13"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <circle cx="12" cy="7.5" r="2" fill="var(--accent)" />
    </svg>
  );
}

function ChevronIcon() {
  return (
    <svg
      width="12"
      height="12"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M4 6l4 4 4-4" />
    </svg>
  );
}

function PlugIcon() {
  return (
    <svg
      width="14"
      height="14"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M12 22v-5" />
      <path d="M9 8V2" />
      <path d="M15 8V2" />
      <path d="M18 8v5a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V8Z" />
    </svg>
  );
}

function GitHubIcon() {
  return (
    <svg
      width="17"
      height="17"
      viewBox="0 0 16 16"
      fill="currentColor"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.012 8.012 0 0016 8c0-4.42-3.58-8-8-8z" />
    </svg>
  );
}

function renderNavLink(
  link: { href: string; label: string },
  current: string,
  onNavigate?: () => void,
) {
  const isActive = isNavLinkActive(link.href, current);
  return (
    <Link
      key={link.href}
      href={link.href}
      className={isActive ? "active" : undefined}
      aria-current={isActive ? "page" : undefined}
      onClick={onNavigate}
    >
      {link.label}
    </Link>
  );
}

export default function Topnav() {
  const pathname = usePathname();
  const current = normalizePathname(pathname);
  const isHome = current === "/";
  const routeMeta = getRouteMeta(current);

  // Scoping open state to the active route closes drawers/popovers cleanly on
  // navigation without triggering synchronous setState inside an effect.
  const [menuPath, setMenuPath] = useState<string | null>(null);
  const [popoverState, setPopoverState] = useState<{
    kind: PopoverKind;
    path: string;
  } | null>(null);
  const [scrolled, setScrolled] = useState(false);

  const menuOpen = menuPath === current;
  const openPopover =
    popoverState && popoverState.path === current ? popoverState.kind : null;

  const headerRef = useRef<HTMLElement>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const navRef = useRef<HTMLDivElement>(null);
  const legalBtnRef = useRef<HTMLButtonElement>(null);
  const mcpBtnRef = useRef<HTMLButtonElement>(null);
  const popoverRef = useRef<HTMLDivElement>(null);

  const closeMenu = useCallback(() => setMenuPath(null), []);
  const toggleMenu = useCallback(() => {
    setPopoverState(null);
    setMenuPath((prev) => (prev === current ? null : current));
  }, [current]);

  const togglePopover = useCallback(
    (kind: PopoverKind) => {
      setMenuPath(null);
      setPopoverState((prev) =>
        prev && prev.path === current && prev.kind === kind
          ? null
          : { kind, path: current },
      );
    },
    [current],
  );

  const closeAll = useCallback(() => {
    setMenuPath(null);
    setPopoverState(null);
  }, []);

  const closePopoverAndRestore = useCallback(() => {
    const active = openPopover;
    setPopoverState(null);
    if (active === "legal") {
      legalBtnRef.current?.focus();
    } else if (active === "mcp") {
      mcpBtnRef.current?.focus();
    }
  }, [openPopover]);

  // Sticky info-page scroll elevation (passive listener, disabled on home).
  useEffect(() => {
    if (isHome) return;
    const update = () => setScrolled(window.scrollY > 8);
    const raf = requestAnimationFrame(update);
    window.addEventListener("scroll", update, { passive: true });
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("scroll", update);
    };
  }, [isHome]);

  // Move focus into mobile drawer when opened.
  useEffect(() => {
    if (!menuOpen) return;
    const raf = requestAnimationFrame(() => {
      const first = navRef.current?.querySelector<HTMLElement>(FOCUSABLE_SELECTOR);
      first?.focus();
    });
    return () => cancelAnimationFrame(raf);
  }, [menuOpen]);

  // Move focus into popover dialog when opened.
  useEffect(() => {
    if (!openPopover) return;
    const raf = requestAnimationFrame(() => {
      const first = popoverRef.current?.querySelector<HTMLElement>(FOCUSABLE_SELECTOR);
      first?.focus();
    });
    return () => cancelAnimationFrame(raf);
  }, [openPopover]);

  // Keyboard handling: Escape closes popover/menu and restores trigger focus;
  // Tab inside mobile menu traps focus between toggle and drawer items.
  useEffect(() => {
    if (!menuOpen && !openPopover) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (openPopover) {
          closePopoverAndRestore();
          return;
        }
        if (menuOpen) {
          setMenuPath(null);
          toggleRef.current?.focus();
          return;
        }
      }
      if (e.key === "Tab" && menuOpen && navRef.current) {
        const candidates = [
          toggleRef.current,
          ...Array.from(
            navRef.current.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
          ),
        ];
        const focusable = candidates.filter((el): el is HTMLElement => {
          if (!el) return false;
          const style = window.getComputedStyle(el);
          return style.display !== "none" && style.visibility !== "hidden";
        });
        if (focusable.length === 0) return;
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [menuOpen, openPopover, closePopoverAndRestore]);

  // Body scroll lock while the mobile menu is open.
  useEffect(() => {
    if (!menuOpen) return;
    const original = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = original;
    };
  }, [menuOpen]);

  // Outside pointerdown closes open mobile menu or header popover.
  useEffect(() => {
    if (!menuOpen && !openPopover) return;
    const onPointer = (e: PointerEvent) => {
      const target = e.target as Node | null;
      if (!target) return;
      if (openPopover) {
        if (
          headerRef.current?.contains(target) &&
          (popoverRef.current?.contains(target) ||
            legalBtnRef.current?.contains(target) ||
            mcpBtnRef.current?.contains(target))
        ) {
          return;
        }
        setPopoverState(null);
      }
      if (menuOpen) {
        if (toggleRef.current?.contains(target)) return;
        if (navRef.current?.contains(target)) return;
        setMenuPath(null);
      }
    };
    window.addEventListener("pointerdown", onPointer);
    return () => window.removeEventListener("pointerdown", onPointer);
  }, [menuOpen, openPopover]);

  // Theme toggle. The effective theme lives on <html data-theme> (set
  // pre-paint; globals.css implements both schemes as token redefinitions).
  const theme = useSyncExternalStore(subscribeToTheme, currentTheme, () => "light");

  useEffect(() => {
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const onChange = (e: MediaQueryListEvent) => {
      try {
        if (localStorage.getItem(THEME_STORAGE_KEY)) return;
      } catch {
        /* storage blocked, treat as unpinned */
      }
      applyTheme(e.matches ? "dark" : "light", false);
    };
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  const toggleTheme = useCallback(() => {
    applyTheme(theme === "dark" ? "light" : "dark", true);
  }, [theme]);

  return (
    <header
      ref={headerRef}
      className={`topnav ${isHome ? "topnav-home" : "topnav-sticky"}${!isHome && scrolled ? " scrolled" : ""}`}
    >
      <div className="container topnav-inner">
        <Link href="/" className="logo" aria-label="Nyaya Home">
          <BrandMark />
          <span className="logo-wordmark">Nyaya</span>
        </Link>
        <nav className="topnav-nav" aria-label="Primary">
          {PRIMARY_NAV_LINKS.map((l) => renderNavLink(l, current))}
        </nav>
        <div className="nav-right">
          {isHome && (
            <button
              type="button"
              ref={legalBtnRef}
              className={`topnav-text-btn${openPopover === "legal" ? " open" : ""}`}
              aria-expanded={openPopover === "legal"}
              aria-controls="topnav-legal-popover"
              onClick={() => togglePopover("legal")}
            >
              Legal &amp; FAQ <ChevronIcon />
            </button>
          )}
          <button
            type="button"
            ref={mcpBtnRef}
            className={`topnav-mcp-btn${openPopover === "mcp" ? " open" : ""}`}
            aria-expanded={openPopover === "mcp"}
            aria-controls="topnav-mcp-popover"
            onClick={() => togglePopover("mcp")}
          >
            <PlugIcon /> <span className="mcp-btn-full">Connect MCP</span>
            <span className="mcp-btn-short">MCP</span>
          </button>
          <a
            className="topnav-icon-btn github-link"
            href={REPO_URL}
            target="_blank"
            rel="noopener noreferrer"
            aria-label="Nyaya on GitHub"
          >
            <GitHubIcon />
          </a>
          <button
            type="button"
            className="topnav-icon-btn theme-toggle"
            onClick={toggleTheme}
            aria-label={theme === "dark" ? "Switch to light theme" : "Switch to dark theme"}
            title={theme === "dark" ? "Switch to light theme" : "Switch to dark theme"}
          >
            <ThemeIcon variant="sun" />
            <ThemeIcon variant="moon" />
          </button>
          <button
            type="button"
            ref={toggleRef}
            className="menu-toggle"
            aria-label="Toggle navigation menu"
            aria-expanded={menuOpen}
            aria-controls="mobile-nav"
            onClick={toggleMenu}
          >
            <span className="menu-bar" />
            <span className="menu-bar" />
            <span className="menu-bar" />
          </button>
        </div>
      </div>

      {!isHome && (
        <div className="topnav-context">
          <div className="container topnav-context-inner">
            <div className="topnav-context-left">
              <nav className="topnav-breadcrumb" aria-label="Breadcrumb">
                <ol className="topnav-breadcrumb-list">
                  <li className="topnav-breadcrumb-item">
                    <Link href="/" className="topnav-breadcrumb-link">
                      Home
                    </Link>
                  </li>
                  <li className="topnav-breadcrumb-item">
                    <span className="topnav-breadcrumb-sep" aria-hidden="true">
                      /
                    </span>
                    <span className="topnav-breadcrumb-current" aria-current="page">
                      {routeMeta.label}
                    </span>
                  </li>
                </ol>
              </nav>
              {routeMeta.description ? (
                <span className="topnav-context-desc">{routeMeta.description}</span>
              ) : null}
            </div>
            <Link href="/" className="topnav-studio-cta">
              &larr; Open Studio
            </Link>
          </div>
        </div>
      )}

      {openPopover === "legal" && (
        <div
          id="topnav-legal-popover"
          ref={popoverRef}
          className="topnav-popover topnav-legal-popover"
          role="dialog"
          aria-label="Legal and trust information"
        >
          <div className="topnav-popover-note">
            Research tool, not legal advice. Ask preview uses NVIDIA NIM; local uvx runs offline.
          </div>
          <div className="topnav-legal-list">
            {LEGAL_LINKS.map((item) => (
              <Link
                key={item.href}
                href={item.href}
                className="topnav-legal-item"
                onClick={closeAll}
              >
                <span className="topnav-legal-title">{item.label}</span>
                <span className="topnav-legal-desc">{item.note}</span>
              </Link>
            ))}
          </div>
          <div className="topnav-popover-foot">
            <span>v{API_VERSION}</span>
            <a href={REPO_URL} target="_blank" rel="noopener noreferrer">
              GitHub ↗
            </a>
          </div>
        </div>
      )}

      {openPopover === "mcp" && (
        <div
          id="topnav-mcp-popover"
          ref={popoverRef}
          className="topnav-popover topnav-mcp-popover"
          role="dialog"
          aria-label="Connect Nyaya MCP server"
        >
          <div className="topnav-popover-head">
            <div>
              <div className="topnav-popover-title">Connect Nyaya MCP</div>
              <div className="topnav-popover-sub">15 tools · v{API_VERSION}</div>
            </div>
            <button
              type="button"
              className="topnav-popover-close"
              aria-label="Close Connect MCP dialog"
              onClick={closePopoverAndRestore}
            >
              ×
            </button>
          </div>
          <div className="topnav-mcp-body">
            <McpConfig variant="block" />
          </div>
          <div className="topnav-popover-foot">
            <span>Claude Desktop · Cursor · Antigravity</span>
            <Link href="/architecture/" onClick={closeAll}>
              Full guide →
            </Link>
          </div>
        </div>
      )}

      <div
        className={`mobile-nav${menuOpen ? " open" : ""}`}
        id="mobile-nav"
        ref={navRef}
        inert={!menuOpen || undefined}
        aria-hidden={!menuOpen}
      >
        <div className="mobile-nav-scroll">
          <div className="mobile-nav-section">
            <div className="mobile-nav-heading">Navigate</div>
            <div className="mobile-nav-links">
              {PRIMARY_NAV_LINKS.map((l) => renderNavLink(l, current, closeMenu))}
            </div>
          </div>

          <div className="mobile-nav-section">
            <div className="mobile-mcp-card">
              <div>
                <div className="topnav-popover-title">Connect MCP</div>
                <div className="topnav-popover-sub">uvx nyaya-mcp · /mcp HTTP</div>
              </div>
              <button
                type="button"
                className="mobile-mcp-btn"
                onClick={() => {
                  setMenuPath(null);
                  setPopoverState({ kind: "mcp", path: current });
                }}
              >
                Open Config
              </button>
            </div>
          </div>

          <div className="mobile-nav-section">
            <div className="mobile-nav-heading">Trust &amp; Legal</div>
            <div className="mobile-legal-grid">
              {LEGAL_LINKS.map((item) => (
                <Link
                  key={item.href}
                  href={item.href}
                  className="mobile-legal-link"
                  onClick={closeMenu}
                >
                  {item.label}
                </Link>
              ))}
            </div>
          </div>

          <div className="mobile-nav-foot">
            <span className="meta">
              <span className="status-dot" aria-hidden="true" /> v{API_VERSION}
            </span>
            <a
              className="mobile-gh-link"
              href={REPO_URL}
              target="_blank"
              rel="noopener noreferrer"
            >
              GitHub ↗
            </a>
          </div>
        </div>
      </div>
    </header>
  );
}
