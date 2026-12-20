# nyaya

An open-source Indian legal research platform and [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server. Search Indian statutes, constitutional amendments, criminal-code transitions, tribunal/regulatory instruments, and Supreme Court & High Court judgments with citation verification, without running an external database or needing API keys for local use.

**Live Explorer:** [nyaya.parag.tech](https://nyaya.parag.tech) · **Remote MCP:** `https://nyaya.parag.tech/mcp` · **Docs:** [MCP Server](mcp/README.md) · [Web Frontend](web/README.md) · [Trusted Sources](TRUSTED_SOURCES.md) · [Data License](DATA_LICENSE.md) · [Security](SECURITY.md)

[![SC Judgments](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.sc_judgments&label=SC+Judgments&color=1f6feb)](https://nyaya.parag.tech/api/corpus-status)
[![HC Judgments](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.hc_judgments&label=HC+Judgments&color=0969da)](https://nyaya.parag.tech/api/corpus-status)
[![Tribunal Orders](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.tribunal_orders&label=Tribunal+Orders&color=8250df)](https://nyaya.parag.tech/api/corpus-status)
[![District Courts (NC)](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.district_court_records&label=District+Courts+%28NC%29&color=d97706)](https://nyaya.parag.tech/api/corpus-status)
[![Provisions](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.provisions&label=Provisions&color=059669)](https://nyaya.parag.tech/api/corpus-status)
[![Central Acts](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.central_acts&label=Central+Acts&color=0d9488)](https://nyaya.parag.tech/api/corpus-status)
[![Regulators](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.regulators&label=Regulators&color=2563eb)](https://nyaya.parag.tech/api/corpus-status)
[![Citation Edges](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.citation_edges&label=Citation+Edges&color=4f46e5)](https://nyaya.parag.tech/api/corpus-status)
[![Corpus As Of](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.as_of&label=Corpus+As+Of&color=475569)](https://nyaya.parag.tech/api/corpus-status)

---

## What is this project about?

**Nyaya** (`nyaya-mcp` v2.2) gives legal practitioners, researchers, and AI assistants deterministic, citation-grounded access to primary Indian law without requiring external vector databases or embedding APIs.

- **Comprehensive Indian legal corpus (`corpus-v2026.12.20-33`, 102.72M+ Parquet rows & 2.27M+ LanceDB chunks):**
  - **Constitution & Statutes:** Constitution of India (Amendments 1–106 + 12-volume Constituent Assembly Debates `cad_debates` with `45,022` chunks & Draft-to-Final Article mapping), `22,267` indexed acts across `49` jurisdictions (`1,571` Central Acts, `8,544` State/UT Acts, `12,152` regulator instruments; `40,582` SQLite core provisions, `507` Constitutional Articles, `99` Schedules & `40,939` `core_provisions` LanceDB vectors), **CPC First Schedule (58 Orders / 104 Rules)**, **BNS / BNSS / BSA 2023 ↔ IPC / CrPC / IEA** (**148** criminal concordance mappings with BNSS `offence_classification`) and **ITAct1961 ↔ ITAct2025** (**33** income-tax concordance mappings), point-in-time `as_of` statutory reconstruction, and a **Judicial Invalidations** registry (`9` entries, e.g., IT Act s. 66A, Electoral Bonds).
  - **Judiciary, District Courts & Cause Lists:** `48,147` (`48k+`) Supreme Court judgments with `363,448` citation graph edges (LeCNet + `38,280` S3 SC PDFs; `trace_precedent` returns raw graph edges and bench-strength comparisons without heuristic NLP treatment labels), `20,910,204` (`20.91M+`) High Court judgments and orders across 25 High Courts (41 named benches in `courts_directory.yaml`; `hot_hc_limit=200_000` in LanceDB), `80,935,944` (`80.9M+`) DDL District Court docket records (`CC-BY-NC-SA-4.0`, demographic inference columns dropped), daily CAPTCHA-free cause lists (`43` initial entries across `KAR` & `NCLAT` in `cause_lists` SQLite + Railway Bucket `current/cause_lists.jsonl` 15-min TTL cache via `.github/workflows/cause-list-refresh.yml` + optional BYO live docket adapter), and on-demand PDF text extraction from AWS Open Data & NCLAT (`pypdfium2` + 15-page bounded Apache-2.0 OCR enabled by default via `NYAYA_ENABLE_OCR=true`; scanned PDFs exceeding the 15-page bound fail closed to metadata-only for publication-ban safety).
  - **Regulators & Tribunals:** **12** financial and sectoral regulators (`12,152` instruments) and **24** tribunals & Consumer Commissions (**15** `populated` including `NCLAT`, `NCLT`, `ITAT`, `NGT`, `SAT`, `APTEL`, `CAT`, `CESTAT`, `DRT`, `CCI`, `IBBI`, `TDSAT`, `RERA`, `ATFP`, `GST_AAR`; **9** `directory_only_upstream_captcha` including `NCDRC`/`SCDRC`/`DCDRC`, `DRAT`, `AFT`, `GSTAT`, `RCT`, `CIC`, `SEBI_ADJ`; `813,215` Parquet tribunal orders / `813,250` LanceDB chunks; `89` total court directory entries in SQLite).
  - **Citation verification & parsing:** Priority-ordered Indian citation parser (`INSC`, High Court neutral citations, `AIR`, `SCC`, `SCR`, 16-char `CNR` with eCourts deep-link, court-linked FIR references, CPC Orders/Rules, Constitution Articles/Schedules, and chained statute sections) that validates claims against the corpus before surfacing results.
- **Database-free hybrid RRF by default (zero API keys):** Combines SQLite FTS5 + **6** LanceDB tables (`2,277,037` chunks: `core_provisions` `40,939`, `sc_chunks` `115,486`, `hc_hot_chunks` `200,000`, `tribunal_chunks` `813,250`, and `cad_debates` `45,022` with float16 384-dim `BAAI/bge-small-en-v1.5` ONNX embeddings + native Rust BM25 FTS; `state_acts_regulators` `1,062,340` BM25 FTS) fused via Reciprocal Rank Fusion (`k=60`) + DuckDB over ZSTD Parquet (`102,719,662` rows across `442` partitions). Pre-baked in `/app/models` via `FASTEMBED_CACHE_PATH`; falls back to `HashedNgramEmbeddingProvider` offline without cache; set `NYAYA_HYBRID_SEARCH=false` for pure lexical BM25.
- **15 MCP tools, 9 `nyaya://` resources, and 4 prompts:** Exposes structured legal lookup, batch provision/judgment retrieval, point-in-time reconstruction, criminal & income-tax comparison, precedent tracing, daily cause lists, docket analytics, draft citation auditing, and the 36-State/UT CCTNS FIR portal directory (`nyaya://directories/fir-portals`) over `stdio` or HTTP.

---

## Who is this for?

- **Lawyers, legal researchers & students:** Compare repealed IPC/CrPC/IEA provisions against BNS/BNSS/BSA 2023 or ITAct1961 against ITAct2025, reconstruct statutes `as_of` a historical date, check whether a provision has been judicially struck down, search daily cause lists, trace Supreme Court precedent chains, and audit legal drafts for hallucinated citations.
- **AI & MCP users (Claude Desktop, Cursor, IDEs):** Connect Nyaya via the hosted `/mcp` endpoint, Docker, or run locally from source (`uv run --directory mcp nyaya-mcp`).
- **Developers & legal-tech builders:** Self-host a single hardened container serving the 3-tab web explorer (AI `Ask` preview, zero-LLM `Direct MCP Runner` across all 15 tools, and `Brief Citation Auditor` up to 50,000 chars), `/api/*` JSON endpoints, `/mcp` Streamable HTTP endpoint, and `/preview/*` OpenAI-compatible SSE v2 preview, with `NYAYA_COMMERCIAL_SAFE_ONLY=1` to strictly exclude non-commercial research datasets (`DDL`, `ILDC`).

---

## How to use it?

### 1. Connect to an AI client (Hosted HTTP, Source `stdio`, or Docker)

Requires Python 3.11.5+ and [`uv`](https://docs.astral.sh/uv/) for local execution, or connect directly to the hosted Streamable HTTP endpoint (`https://nyaya.parag.tech/mcp`):

```bash
# Run from source (works immediately from a repo clone)
uv run --directory mcp nyaya-mcp
```

Add it to your MCP client configuration (Claude Desktop, Cursor, etc.) via remote HTTP or local `stdio`:

```json
{
  "mcpServers": {
    "nyaya": {
      "url": "https://nyaya.parag.tech/mcp"
    }
  }
}
```

Or local `stdio` from source:

```json
{
  "mcpServers": {
    "nyaya": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/nyaya/mcp", "nyaya-mcp"]
    }
  }
}
```

Common CLI options:

- `--commercial-safe-only` (or `NYAYA_COMMERCIAL_SAFE_ONLY=1`): exclude non-commercial datasets (`DDL` 81M District Courts, `ILDC`)
- `nyaya-mcp sync --pack core|lance|parquet|all`: pre-download and SHA-256-verify local packs from `NYAYA_MANIFEST_URL` (fails non-zero when unset unless `--fixture` is passed for development/testing)
- `--offline-only --no-download --data-dir /path/to/data`: run air-gapped using local packs only
- `NYAYA_ALLOW_DIRECT_EXPOSURE=1 nyaya-mcp --transport http --host 0.0.0.0 --port 8000`: start the HTTP server on all interfaces (binding `0.0.0.0` without a trusted proxy exits `2` unless `NYAYA_ALLOW_DIRECT_EXPOSURE=1` is set; prefer `--host 127.0.0.1` or a TLS reverse proxy)

### 2. Run locally with Docker

Runs the full stack (Web UI at `/` with zero-LLM Direct MCP Runner & Brief Citation Auditor, REST API at `/api/*`, MCP at `/mcp`, and optional AI `Ask` preview at `/preview/turn` when an OpenAI-compatible key such as `NYAYA_PREVIEW_API_KEY` or `NVIDIA_API_KEY` is set) inside a read-only container with a 1 GB memory limit and zero required secrets:

```bash
cp .env.example .env   # optional; works out of the box with zero secrets
docker compose up -d --build
```

Then open `http://localhost:8000` in your browser, or run `stdio` mode inside a hardened container:

```bash
docker build -t nyaya-mcp .
docker run --rm -i --read-only --tmpfs /tmp:size=64m -w /tmp nyaya-mcp nyaya-mcp --offline-only --no-download
```

### 3. Hosted access, local development & deployment

- **Hosted instance:** Browse the corpus explorer at [nyaya.parag.tech](https://nyaya.parag.tech) or point HTTP-capable MCP clients to `https://nyaya.parag.tech/mcp`.
- **Local development & tests:** See [`CONTRIBUTING.md`](CONTRIBUTING.md) and each component's README ([`mcp/README.md`](mcp/README.md), [`web/README.md`](web/README.md)).
- **Cloud deployment & ingestion:** Infrastructure is declared in [`.railway/railway.ts`](.railway/railway.ts) and corpus build/publish commands (`nyaya-ingest`) are documented in [`mcp/README.md`](mcp/README.md).

---

## How it is built & architecture

Nyaya is packaged as a single Python ASGI server (`mcp/`) that serves the MCP protocol, thin REST endpoints (including zero-LLM Direct MCP tool calls and 50,000-character brief auditing), an optional model-agnostic `/preview` OpenAI-compatible AI assistant, and the pre-built Next.js static frontend (`web/out/`):

```text
  MCP Clients (stdio / HTTP) ──┐
  Web Browser (/)            ──┼──▶ Starlette ASGI Server (mcp/)
  REST & Optional /preview   ──┘       ├── /mcp          (15 tools · 9 resources · 4 prompts)
                                       ├── /api/*        (REST, /api/mcp-preview/call, /api/audit-brief)
                                       ├── /preview/*    (Optional OpenAI-compatible SSE v2 AI Ask)
                                       └── /             (Next.js 16 static export)
                                              │
                 ┌────────────────────────────┼────────────────────────────┐
                 ▼                            ▼                            ▼
       Baked SQLite Core          S3-Compatible Object Storage     AWS Open Data & Portal PDFs
    (nyaya-core.sqlite, FTS5)     (LanceDB RRF + ZSTD Parquet)     (Anonymous HTTPS)
    • Statutes, CPC & CAD refs    • 6 tables (2.27M+ chunks; 5 w/  • SC, HC & NCLAT judgment PDFs
    • Concordance & Invalidations   float16 ONNX + FTS; 1 BM25)    • pypdfium2 + 15p bounded OCR
    • 363,448 citation edges      • 102.72M+ Parquet rows (442 pt) • 256 MB zstd disk LRU
    • Daily cause lists           • current/cause_lists.jsonl
```

### Repository layout

| Component | Version | Role & Stack | Documentation |
|---|---|---|---|
| [`mcp/`](mcp/) | `2.2.0` | Core `nyaya-mcp` Python package: 15 MCP tools, 9 resources, 4 prompts, REST `/api/*` (incl. `/api/mcp-preview/call` & `/api/audit-brief`), native `/preview` OpenAI-compatible 15-tool AI preview (`mcp/nyaya/preview/`), SQLite/LanceDB (float16 FastEmbed RRF)/DuckDB/PDF (15p bounded OCR)/cause-list storage layers, security/rate-limit middleware, offline retrieval eval (`mcp/eval/`), and `nyaya-ingest` CLI. | [`mcp/README.md`](mcp/README.md) |
| [`web/`](web/) | `2.2.0` | Next.js 16 + React 19 static SPA (`web/out/`) providing the 3-tab MCP Preview Studio (`Ask`, `Direct MCP Runner`, `Brief Citation Auditor`), Corpus Explorer, Citation Anatomy, and Architecture pages plus FAQ and legal/info pages (privacy, terms, disclaimer, accessibility, contact). | [`web/README.md`](web/README.md) |

---

## Licensing, Sources & Security

- **Dual licensing (Code vs. Corpus):** All `nyaya` source code (`mcp/` and `web/`) is **Apache-2.0** (see [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE)), while the default hosted `nyaya-corpus` bundle is **`CC-BY-NC-SA-4.0`** due to inclusion of `ddl_81m` (`CC-BY-NC-SA-4.0`) and `ILDC`/`IL-TUR` (`CC-BY-NC-SA-4.0` / `CC-BY-NC-4.0`). See [`DATA_LICENSE.md`](DATA_LICENSE.md) for the complete 23-dataset inventory.
- **Legal corpus & exclusions:** Primary Indian statutes and judgments are reproduced under **Indian Copyright Act, 1957 s. 52(1)(q)** and ***Eastern Book Company v. D.B. Modak*, (2008) 1 SCC 1** (commercial reporter headnotes and s. 228A / BNS s. 72 / POCSO protected orders are excluded, and `ddl_81m` religion/caste inference columns are stripped at ingest). See [`TRUSTED_SOURCES.md`](TRUSTED_SOURCES.md).
- **Commercial self-hosting:** Commercial deployments should set `NYAYA_COMMERCIAL_SAFE_ONLY=1` (or pass `--commercial-safe-only`) to exclude `commercial_safe=false` datasets (`ddl_81m`, `ildc`), yielding a commercial-safe **`CC-BY-4.0`** corpus subset.
- **Security & prompt-injection isolation:** All retrieved legal text is framed as untrusted data (`<corpus_text ... trust="untrusted_primary_law">`, OWASP LLM01). Rate limits, streaming body caps, security headers, and vulnerability reporting are documented in [`SECURITY.md`](SECURITY.md).
- **Contributing & releases:** See [`CONTRIBUTING.md`](CONTRIBUTING.md), [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md), and [`CHANGELOG.md`](CHANGELOG.md).
