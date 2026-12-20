# nyaya-web

Next.js 16 + React 19 static-export frontend (**v2.2.0**) for [nyaya](../README.md). Builds into static HTML/CSS/JS (`web/out/`) served from the same Starlette origin (`mcp/nyaya/http_app.py`) as the MCP server, `/api/*` REST routes, and native `/preview` 15-tool studio.

## Routes

| Route | Purpose | Data Source |
|---|---|---|
| `/` | Home workspace: capabilities summary, live corpus counters, stdio/HTTP MCP config generator, and 3-tab MCP Preview Studio (`Ask` up to 16,000 chars, zero-LLM `Direct MCP Runner` across all 15 tools, and zero-LLM `Brief Citation Auditor` up to 50,000 chars) | `/api/corpus-status`, `/api/tools`, `/api/mcp-preview/call`, `/api/audit-brief`, `/preview/health`, `/preview/turn` (SSE v2) |
| `/corpus/` | Open-India-Law corpus explorer with category/status/commercial-safe filters, deep-link highlighting (`?act=...&ref=...`), and licensing notice | `/api/corpus-status`, `/api/acts`, build-time `corpus-stats.json` |
| `/citations/` | Interactive citation anatomy (`nyaya/citations.py`), supported Indian citation formats, 4-stage verification pipeline, and audit status reference | Static documentation |
| `/architecture/` | Embedded & object-storage architecture overview, interactive pipeline stages, runtime/governance stack, MCP config, and live tool/resource/prompt surface | `/api/tools` (with `MCP_TOOLS_FALLBACK`) |
| `/faq/` | Frequently asked questions on setup, data scope, and usage; emits FAQPage JSON-LD via `StructuredData` | Static documentation |
| `/privacy/` | Privacy policy | Static documentation |
| `/terms/` | Terms of use | Static documentation |
| `/disclaimer/` | Disclaimer and licensing notice | Static documentation |
| `/accessibility/` | Accessibility statement | Static documentation |
| `/contact/` | Contact information | Static documentation |

## Tech Stack

- **Framework:** Next.js `^16.4.6` (`output: "export"`, `trailingSlash: true`, `images.unoptimized: true`, `productionBrowserSourceMaps: false`), React `^19.0.0`, TypeScript `5.9.3`
- **Data Fetching & Rendering:** `swr` `2.5.1` (`src/lib/swr.ts`, `src/lib/api.ts`), `react-markdown` `^10.1.0` + `remark-gfm` `^4.0.1`
- **SEO & Assets:** `next-sitemap` `^4.2.3` (`next-sitemap.config.cjs`), `scripts/generate-corpus-stats.ts`, `scripts/generate-og.ts`
- **Quality & Testing:** ESLint 9 flat config (`eslint.config.mjs` with `eslint-config-next`, `@typescript-eslint`, `react-hooks`, `jsx-a11y`), `tsx` + `node:test` (`tests/*.test.ts`)

## Quickstart (Local Development)

Run the Python HTTP backend on `:8000` (from `mcp/`) and the Next.js dev server on `:3000`:

```bash
# Terminal 1: start the backend (from mcp/)
cd mcp
uv sync --extra http --dev
uv run nyaya-mcp --transport http --host 127.0.0.1 --port 8000

# Terminal 2: start the frontend dev server (from web/)
cd web
npm install
npm run dev
```

During `npm run dev`, `next.config.mjs` proxies `/api/:path*`, `/mcp`, and `/preview/:path*` to `http://localhost:8000/...`. In production builds (`output: "export"`), Starlette serves `web/out/` directly from the same origin.

## Runtime Behavior (Zero Build-Time Feature Flags)

No `NEXT_PUBLIC_*` build flags are required. The 3-tab `McpPreviewPanel` (`Ask`, `Direct MCP Runner`, `Brief Citation Auditor`) always renders on `/`:
- `Direct MCP Runner` (`/api/mcp-preview/call`) and `Brief Citation Auditor` (`/api/audit-brief`) operate deterministically with zero LLM keys.
- `Ask` checks `GET /preview/health` at runtime (`ai_enabled`) and gracefully displays an unconfigured notice with quick-switch buttons to `Direct MCP Runner` and `Brief Citation Auditor` when no API key is set on the server.

## Build-Time Data & Asset Generators

- `npm run generate:corpus-stats` runs `tsx scripts/generate-corpus-stats.ts`, fetching live `/api/corpus-status` by default (override via `NYAYA_CORPUS_STATUS_URL`; pass `--offline` to skip network fetch or `--from-manifest <path>` to read a JSON file) and gracefully falling back to `BASELINE_COUNTS` & `CURATED` (`src/lib/data.ts`) and `API_VERSION` (`src/lib/site.ts`) to emit `src/data/corpus-stats.json` and `public/corpus-stats.json`.
- `npx tsx scripts/generate-og.ts` deterministically regenerates `public/og-default.png` (`1200x630`).
- `next-sitemap.config.cjs` emits `sitemap.xml` and `robots.txt` into `out/` during `npm run build`. Keep `siteUrl` in `next-sitemap.config.cjs` synchronized with `SITE` in `src/lib/site.ts`.

## Scripts, Linting & Testing

```bash
cd web
npx eslint .      # ESLint 9 flat config (also `npm run lint`)
npm run typecheck # tsc --noEmit + tsconfig.test.json
npm test          # Runs generate:corpus-stats + 22 node:test suites via tsx
npm run test:ui   # Runs 4 Vitest UI suites in tests/ui/
npm run build     # Runs generate:corpus-stats + next build + next-sitemap -> out/
```

## Project Structure

```text
web/
├── public/                     # Static icons, og-default.png, generated corpus-stats.json
├── scripts/
│   ├── generate-corpus-stats.ts # Emits src/data/corpus-stats.json + public/corpus-stats.json
│   └── generate-og.ts          # Generates 1200x630 PNG OG image
├── src/
│   ├── app/                    # App Router pages (/, /corpus/, /citations/, /architecture/, /faq/, /privacy/, /terms/, /disclaimer/, /accessibility/, /contact/)
│   ├── components/             # UI, chat, MCP config/tools, corpus table, and JSON-LD components
│   ├── data/corpus-stats.json  # Build-time CorpusStatusResponse snapshot
│   └── lib/                    # API client, SWR hooks, curated metadata, schemas, preview session state
├── tests/                      # 22 node:test unit suites + 4 Vitest UI suites (`tests/ui/`)
├── eslint.config.mjs           # ESLint 9 flat configuration
├── next.config.mjs             # Static export + dev-only proxy rewrites
└── next-sitemap.config.cjs     # Sitemap & robots.txt configuration
```
