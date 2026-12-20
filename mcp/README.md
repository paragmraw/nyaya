# nyaya-mcp

An [MCP](https://modelcontextprotocol.io) server for Indian law (**v2.2.0**, package `nyaya-mcp`, Python `>=3.11.5`). Runs locally over `stdio` or as a stateless Railway HTTP server combining a baked SQLite FTS5 core, **6** LanceDB tables with float16 `BAAI/bge-small-en-v1.5` ONNX embeddings + native Rust BM25 RRF (`NYAYA_HYBRID_SEARCH=true` default), DuckDB compacted ZSTD Parquet, and direct AWS Open Data & NCLAT PDF extraction (`pypdfium2` + 15-page bounded Apache-2.0 OCR, `NYAYA_ENABLE_OCR=true` default). Local `stdio` (`uv run nyaya-mcp`), Docker, and hosted Streamable HTTP (`https://nyaya.parag.tech/mcp`) work immediately.

> **Not legal advice.** `nyaya-mcp` is a legal research and citation-auditing tool. Always verify primary texts against the official Gazette and check subsequent judicial treatment before filing.

[![SC Judgments](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.sc_judgments&label=SC+Judgments&color=1f6feb)](https://nyaya.parag.tech/api/corpus-status)
[![HC Judgments](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.hc_judgments&label=HC+Judgments&color=0969da)](https://nyaya.parag.tech/api/corpus-status)
[![Tribunal Orders](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.tribunal_orders&label=Tribunal+Orders&color=8250df)](https://nyaya.parag.tech/api/corpus-status)
[![District Courts (NC)](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.district_court_records&label=District+Courts+%28NC%29&color=d97706)](https://nyaya.parag.tech/api/corpus-status)
[![Provisions](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.provisions&label=Provisions&color=059669)](https://nyaya.parag.tech/api/corpus-status)
[![Central Acts](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.central_acts&label=Central+Acts&color=0d9488)](https://nyaya.parag.tech/api/corpus-status)
[![Regulators](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.regulators&label=Regulators&color=2563eb)](https://nyaya.parag.tech/api/corpus-status)
[![Citation Edges](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.counts.citation_edges&label=Citation+Edges&color=4f46e5)](https://nyaya.parag.tech/api/corpus-status)
[![Corpus As Of](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fnyaya.parag.tech%2Fapi%2Fcorpus-status&query=%24.as_of&label=Corpus+As+Of&color=475569)](https://nyaya.parag.tech/api/corpus-status)

## MCP v2.2 Surface (15 Tools · 9 Resources · 4 Prompts)

### 15 Tools

All 15 tools are read-only (`readOnlyHint=True`, `destructiveHint=False`, `idempotentHint=True`), enforce `commercial_safe_only`, attach `SourceProvenance`, and wrap primary text in `<corpus_text ... trust="untrusted_primary_law">`:

| Tool | Scope (`openWorldHint`) | Purpose |
|---|---|---|
| `search_statutes` | `True` (SQLite + Bucket LanceDB) | Hybrid BM25 + float16 ONNX RRF / exact-phrase search across Central Acts (`core_provisions`), Constitution, 36 State/UT Acts, CPC First Schedule, 12-vol CAD debates (`cad_debates`), and 12 Regulators |
| `get_provision` | `True` | Verbatim section/article/schedule/order-rule + `StatutoryValidity` envelope + top cross-links; supports optional `as_of='YYYY-MM-DD'` point-in-time reconstruction |
| `get_provisions_batch` | `False` (local SQLite core) | Partial-success batch fetch of up to 50 statutory provisions (`citations` or structured `requests`) with optional `as_of='YYYY-MM-DD'` reconstruction |
| `browse_statute` | `True` | Search statute/regulator catalog, browse Act TOC, or paginate provisions |
| `compare_provisions` | `False` (local SQLite core) | IPC↔BNS, CrPC↔BNSS, IEA↔BSA (**148** criminal mappings + BNSS `offence_classification`), and `ITAct1961↔ITAct2025` (**33** tax mappings + `ITAct2025 s.536` savings) with clause diffs & deltas |
| `cross_reference` | `False` (local SQLite core) | Bidirectional statutory and judicial citation cross-references |
| `get_provision_history` | `False` (local SQLite core) | Constitutional Amendments 1–106, statutory amendments, and judicial invalidation timelines |
| `search_judgments` | `True` | Multi-facet hybrid BM25+vector RRF search across SC (`48,147`), 25 High Courts (`20,910,204`), 24 Tribunals & Consumer Commissions (`15` `populated`), and DDL District Courts (`80,935,944`) with `include_equivalent_provisions` and `binding_for_court` |
| `get_judgment` | `True` | Windowed judgment reader (`overview`, `paragraphs`, `pages`, `search_within`, `docket` with `ecourts_url` & `fir_references`) with direct AWS S3 / NCLAT `pypdfium2` extraction and 15-page bounded Apache-2.0 OCR (scanned PDFs >15 pages fail closed to metadata-only for publication-ban safety) |
| `get_judgments_batch` | `True` | Partial-success batch fetch of up to 20 judgments (`overview`, `paragraphs`, `pages`, `docket`; max 3 cold PDF ban scans per batch), enforcing `check_publication_ban` and `<corpus_text>` framing |
| `trace_precedent` | `False` (local SQLite core) | Citation graph (`cited_by` / `cites` / `both`), larger-bench filters, and quoting paragraph excerpts; never emits heuristic NLP `treatment` labels and always returns `precedent_status="unverified_automated"` |
| `judgment_analytics` | `True` (DuckDB Parquet) | Closed-schema partition-guarded aggregations over `102,719,662` Parquet rows (`442` partitions): SC (`48,147`), HC (`20,910,204`), DDL District (`80,935,944`), Tribunals (`813,215`), and Regulators (`12,152`) (256 MB limit, 10s `con.interrupt()`) |
| `get_cause_list` | `True` | Search daily cause lists across SQLite `cause_lists`, Railway Bucket `current/cause_lists.jsonl` (15-min TTL cache; `covered_forums`, `latest_date`), or a configured BYO live docket endpoint (`live=True`) |
| `verify_citations` | `True` | Deterministic brief/citation audit (`VERIFIED`, `VERIFIED_REPEALED`, `VERIFIED_STRUCK_DOWN_OR_READ_DOWN`, `NOT_FOUND_IN_CORPUS`, `QUOTE_VERIFIED`, `QUOTE_MISMATCH`, etc.) |
| `corpus_status` | `False` (local SQLite core) | Unified coverage matrix (`cad_debates`, `cause_lists`, `populated_tribunals`), `retrieval_mode`, `COURTS` `data_status`, backend health, and dual-license `DATA_LICENSE.md` metadata |

*Corpus & reference breadth (`v2.2.0` / `corpus-v2026.12.20-33`): **89** `courts` rows in SQLite (**80** `populated`, **9** `directory_only_upstream_captcha`; **63** base entries in `courts_directory.yaml` covering SC, 25 High Courts & 41 named benches, **24** Tribunals & Consumer Commissions — 15 `populated` + 9 `directory_only_upstream_captcha` — 12 Regulators, and DDL District Courts), **36** State/UT CCTNS FIR portals in `fir_portals_directory.yaml`, **58 CPC Orders** (`104` rules), **148** criminal concordance mappings, **33** `ITAct1961↔ITAct2025` mappings, **23** `sources.lock.yaml` entries, `22,267` acts across `49` jurisdictions (`1,571` central, `8,544` state, `12,152` regulator instruments), `40,582` SQLite core provisions (`507` Constitutional Articles, `99` Schedules), `48,147` SC judgments (`48k+`), `20,910,204` HC judgments (`20.91M+`), `813,215` Parquet tribunal orders (`813,250` LanceDB chunks), `80,935,944` DDL District Court records (`80.9M+`), `45,022` `cad_debates` chunks, `363,448` citation edges, `43` daily cause-list entries (`KAR`: `12`, `NCLAT`: `31`), and `9` judicial invalidations.*

### 9 `nyaya://` Resources

- `nyaya://corpus/status`
- `nyaya://statutes`
- `nyaya://statute/{act}`
- `nyaya://provision/{act}/{ref}`
- `nyaya://amendment/{act}/{number}`
- `nyaya://judgment/{identifier}`
- `nyaya://judgment/{identifier}/paragraphs/{start}-{end}` *(capped at 30 paragraphs, 24,000 characters by default, 30,000-character maximum)*
- `nyaya://courts` *(Supreme Court, 25 High Courts & 41 named benches, 24 Tribunals & Consumer Commissions with `data_status`, 12 Regulators, DDL state codes; 63 directory entries)*
- `nyaya://directories/fir-portals` *(All 36 Indian States & UTs — 28 States + 8 UTs — official CCTNS police citizen FIR portals with *Youth Bar Association of India* (2016) 9 SCC 473 & DPDP Act 2023 legal notice)*

### 4 MCP Prompts

- `audit_legal_draft`: Filing-readiness citation and statutory-validity audit table
- `transition_criminal_code`: IPC/CrPC/IEA to BNS/BNSS/BSA transition matrix with BNSS s. 531 savings check
- `precedent_research_memo`: Binding SC vs binding home HC vs persuasive precedent memo
- `irac_case_brief`: Paragraph-pinned IRAC case brief with subsequent citations

## Quickstart

### Local `stdio` (zero configuration)

Local `stdio` (`uv run nyaya-mcp`), Docker, and hosted HTTP (`https://nyaya.parag.tech/mcp`) work immediately:

```bash
# Run locally from a source clone (zero API keys needed)
cd mcp
uv sync --dev
uv run nyaya-mcp

# Restrict to commercial-safe datasets only (excludes CC-BY-NC DDL 81M & ILDC)
NYAYA_COMMERCIAL_SAFE_ONLY=1 uv run nyaya-mcp --commercial-safe-only

# Pre-download and SHA-256-verify local data packs from NYAYA_MANIFEST_URL (--pack accepts core|lance|parquet|all)
# Exits non-zero if NYAYA_MANIFEST_URL is unset (pass --fixture for synthetic dev/test corpus)
NYAYA_MANIFEST_URL=https://github.com/paragmraw/nyaya/releases/latest/download/manifest.json uv run nyaya-mcp sync --pack core
uv run nyaya-mcp --offline-only --no-download
```

### Local HTTP Server (from source)

```bash
cd mcp
uv sync --extra http --dev
uv run nyaya-mcp --transport http --host 127.0.0.1 --port 8000
# Equivalent subcommand: uv run nyaya-mcp serve --host 127.0.0.1 --port 8000 (alias CLI: `nyaya`)
# -> MCP endpoint: http://127.0.0.1:8000/mcp
# -> REST API:     http://127.0.0.1:8000/api/corpus-status
# -> Health check: http://127.0.0.1:8000/health
```

Optional `.env` loading: set `NYAYA_DOTENV=1` with the `dotenv` extra (`uv sync --extra dotenv`). Real environment variables always take precedence.

### HTTP, REST & Preview Endpoints (`mcp/nyaya/http_app.py`, `mcp/nyaya/rest.py`, `mcp/nyaya/preview/routes.py`)

| Endpoint | Method | Parameters & Purpose |
|---|---|---|
| `/mcp` | `POST` | Streamable HTTP MCP JSON-RPC 2.0 endpoint (`stateless_http=True`) |
| `/health` | `GET` | Service health check (`status`, `service`, `version`, `backends`, `counts`) |
| `/api/corpus-status`, `/api/corpus-stats` | `GET` | Full `CorpusStatusResponse` (`?court=&commercial_safe_only=`) |
| `/api/acts` | `GET` | Paginated statute & regulator catalog (`?jurisdiction=&category=&q=&limit=50&offset=0&commercial_safe_only=`, `limit` clamped 1–100) |
| `/api/judgments` | `GET` | Multi-tier judgment search (`?tier=sc\|hc\|tribunal\|district\|all&court=&year_from=&year_to=&q=&limit=50&offset=0&commercial_safe_only=`; `tier` defaults to `supreme_court`, `limit` clamped 1–100 with `JudgmentSearchQuery` returning up to 25 per page) |
| `/api/analytics` | `GET` | Closed-schema DuckDB Parquet aggregations (`?dataset=sc\|hc\|district\|tribunal\|regulator&group_by=year\|disposal_nature\|court\|court_tier\|bench\|act\|case_type\|judge\|state\|district\|regulator&court=&state=&judge=&act=&year_from=&year_to=&top_n=25&commercial_safe_only=`; defaults `dataset=high_court`, `group_by=year`, `top_n` 1–100; 10s `con.interrupt()` timeout) |
| `/api/tools` | `GET` | Introspected MCP surface (`total: 15`, `resources_count: 9`, `prompts_count: 4`) with `category` and `input_schema` |
| `/api/mcp-preview/call` | `POST` | Zero-LLM deterministic invocation of any of the 15 FastMCP tools (`{"tool": ..., "arguments": {...}}`), returning `result` and JSON-RPC 2.0 envelopes |
| `/api/audit-brief` | `POST` | Zero-LLM deterministic brief citation & quote auditor (`text` up to `50,000` chars, optional `citations`, `verify_quotes`, `check_date`, `commercial_safe_only`, `compact`), stripping `<corpus_text>` tags from UI excerpts |
| `/api/health-summary` | `GET` | Always-200 health + corpus summary for frontend SWR hydration |
| `/preview/health` | `GET` | Always-200 runtime AI preview readiness probe (`status`, `ai_enabled`, `model`, `provider_base_url`, `is_nvidia_provider`, `tools_loaded`) |
| `/preview/turn` | `POST` | Optional model-agnostic OpenAI-compatible SSE v2 AI preview (`message` up to `16,000` chars, `history` up to `8` turns, all 15 FastMCP tools via `FastMCPBridge`) |
| `/openapi.json`, `/docs` | `GET` | OpenAPI 3.1.0 schema and self-contained interactive API docs |

`http_app.py` mounts `/preview/health`, `/preview/turn`, `/api/*`, and `/mcp` unconditionally (and serves the static Next.js SPA at `/` if `web/out` or `/app/web/out` exists). Zero-LLM `Direct MCP Runner` (`/api/mcp-preview/call`) and `Brief Citation Auditor` (`/api/audit-brief`) work with no API keys; `/preview/turn` requires an OpenAI-compatible API key (`NYAYA_PREVIEW_API_KEY`, `NVIDIA_API_KEY`, or `OPENAI_API_KEY`).

## Environment Variables

All runtime settings are read lazily in `mcp/nyaya/config.py` (zero import-time I/O):

| Variable | Default | Purpose |
|---|---|---|
| `NYAYA_DATA_DIR` | `/app/data` (if dir exists) else `$XDG_CACHE_HOME/nyaya/data` (`~/.cache/nyaya/data`) | Directory containing `nyaya-core.sqlite` and optional local `lancedb/` / `parquet/` / `manifest.json` |
| `NYAYA_CACHE_DIR` | `/tmp/nyaya-cache` (in container) else `$XDG_CACHE_HOME/nyaya/cache` (`~/.cache/nyaya/cache`) | Cache directory for `pdf_cache/` (256 MiB zstd LRU) and `duckdb_tmp/` |
| `NYAYA_DUCKDB_EXT_DIR` | `/app/duckdb_ext` (if dir exists) else unset | Pre-installed DuckDB `httpfs` extension directory |
| `NYAYA_COMMERCIAL_SAFE_ONLY` | `false` | Globally exclude CC-BY-NC datasets (`DDL 81M`, `ILDC`) across SQLite, LanceDB, DuckDB, MCP, and REST |
| `NYAYA_OFFLINE_ONLY` | `false` | Disable all remote S3, Railway Bucket, and manifest network fetches |
| `NYAYA_MANIFEST_URL` | unset | Public `manifest.json` URL for `nyaya-mcp sync` / startup core download and remote Parquet manifest fallback |
| `NYAYA_MANIFEST_TTL_S` | `600` (10 min) | Manifest cache TTL in seconds (`storage/__init__.py`) |
| `NYAYA_DOTENV` | unset | Set truthy (`1`/`true`) with `[dotenv]` extra to load a local `.env` |
| `NYAYA_LOG_LEVEL` | `INFO` (`WARNING`/`ERROR` in `stdio` pre-init) | Server log level |
| `XDG_CACHE_HOME` | `~/.cache` | Base directory fallback for default `NYAYA_DATA_DIR` / `NYAYA_CACHE_DIR` outside containers |
| `NYAYA_BUCKET_ENDPOINT`, `NYAYA_BUCKET_NAME`, `NYAYA_BUCKET_ACCESS_KEY_ID`, `NYAYA_BUCKET_SECRET_ACCESS_KEY` | unset | Optional Railway Storage Bucket (Tigris S3) config for remote LanceDB FTS, Parquet cold tier, and `nyaya-ingest publish` |
| `NYAYA_BUCKET_REGION`, `NYAYA_BUCKET_URL_STYLE` | `auto`, `vhost` (`vhost` \| `path`) | S3 region and addressing style (`vhost` for Railway/Tigris, `path` for MinIO) |
| `PORT` | `8000` | HTTP server bind port |
| `RAILWAY_ENVIRONMENT` | unset | Auto-set on Railway; changes default `NYAYA_TRUSTED_PROXY_HOPS` from `0` to `1` |
| `NYAYA_TRUSTED_PROXY_HOPS` | `0` (`1` if `RAILWAY_ENVIRONMENT` is set) | Right-most trusted proxy hop count for `X-Forwarded-For` / `X-Forwarded-Proto` |
| `NYAYA_TRUST_PROXY_HEADERS` | `false` (`true` when `hops > 0` unless overridden) | Must be truthy **and** `NYAYA_TRUSTED_PROXY_HOPS > 0` **and** peer in `NYAYA_TRUSTED_PROXY_CIDRS` to honour proxy headers |
| `NYAYA_TRUSTED_PROXY_CIDRS` | loopback, RFC1918, `100.64.0.0/10`, link-local, `fc00::/7`, `fd00::/8` | Comma-separated trusted proxy peer CIDRs (empty string disables CIDR matching) |
| `NYAYA_ALLOW_DIRECT_EXPOSURE` | `false` (`1` in `Dockerfile`, `docker-compose.yml`, `.railway/railway.ts`) | Required (`1`/`true`) to bind `0.0.0.0` / `::` / `[::]` when `NYAYA_TRUSTED_PROXY_HOPS=0` (otherwise exits `2`) |
| `NYAYA_ALLOWED_HOSTS` | `nyaya.parag.tech,localhost,127.0.0.1,[::1],testserver,*.up.railway.app,healthcheck.railway.app` | Comma-separated `Host` allowlist for FastMCP protection |
| `NYAYA_ALLOWED_ORIGINS` | `https://nyaya.parag.tech,http://localhost:3000,http://127.0.0.1:3000` | Comma-separated `Origin` / CORS allowlist |
| `NYAYA_OPERATOR_API_KEY` | unset | Optional operator key (`X-Nyaya-API-Key` / `Authorization: Bearer`) gating `live=true` cause lists and optionally protected routes |
| `NYAYA_REQUIRE_API_KEY` | `false` | Require `NYAYA_OPERATOR_API_KEY` for `/preview/turn`, `/mcp`, and `/api/*` |
| `NYAYA_PREVIEW_PUBLIC` | `true` | Set `false` to require `NYAYA_OPERATOR_API_KEY` on `/preview/turn` |
| `NYAYA_ENABLE_OCR` | `true` | Apache-2.0 OCR fallback (`tesseract` CLI or optional `rapidocr_onnxruntime`), bounded to 15 pages per request (first 10 + last 5); scanned PDFs >15 pages fail closed to metadata-only for publication-ban safety; set `false` to disable |
| `NYAYA_MAX_PDF_BYTES` | `209715200` (`200 MiB`) | Max streamed PDF download size in bytes (`1 MiB`–`512 MiB`) |
| `NYAYA_HYBRID_SEARCH` | `true` | Hybrid BM25 + float16 vector Reciprocal Rank Fusion via local `BAAI/bge-small-en-v1.5` ONNX (`fastembed`; falls back to `HashedNgramEmbeddingProvider` if offline without cache; set `false` for pure lexical BM25) |
| `FASTEMBED_CACHE_PATH` | `/app/models` (in container) else fastembed default | Cache directory holding pre-downloaded `BAAI/bge-small-en-v1.5` ONNX weights for offline/read-only containers |
| `NYAYA_EMBEDDING_ENDPOINT` | unset | Optional OpenAI-compatible `/embeddings` endpoint URL (overrides local FastEmbed when `NYAYA_HYBRID_SEARCH=true`) |
| `NYAYA_EMBEDDING_MODEL` | unset | Optional embedding model name for `NYAYA_EMBEDDING_ENDPOINT` |
| `NYAYA_LIVE_DOCKET_API_URL` | unset | Optional BYO official/licensed live docket & cause-list endpoint URL for `get_cause_list(live=True)` (also accepts `NYAYA_LIVE_DOCKET_URL` fallback) |
| `NYAYA_LIVE_DOCKET_API_KEY` | unset | **Required** bearer API key whenever `NYAYA_LIVE_DOCKET_API_URL` is configured (`live=True` fails unavailable without both) |
| `NYAYA_LIVE_DOCKET_PUBLIC` | `false` | Allow anonymous HTTP callers to call `get_cause_list(live=True)` without `NYAYA_OPERATOR_API_KEY` |
| `REDIS_URL` | unset | Optional Redis URL for distributed rate limiting across workers (`[http]` extra) |
| `NYAYA_PREVIEW_API_KEY` | unset | Optional API key for `/preview/turn` (falls back to `NVIDIA_API_KEY`, then `OPENAI_API_KEY`) |
| `NVIDIA_API_KEY` | unset | Optional NVIDIA API Catalog key (`nvapi-...`); fallback key for `/preview/turn` |
| `OPENAI_API_KEY` | unset | Optional OpenAI-compatible API key; final fallback for `/preview/turn` |
| `NYAYA_PREVIEW_BASE_URL` | `https://integrate.api.nvidia.com/v1` | OpenAI-compatible `/chat/completions` base URL for `/preview/turn` (NIM, OpenAI, OpenRouter, vLLM, Ollama) |
| `NYAYA_PREVIEW_MODEL` | `nvidia/nemotron-3.5-lightning-30b-a3b` | Model ID for `/preview/turn` |
| `NYAYA_PREVIEW_TEMPERATURE` | `0.1` | Sampling temperature for `/preview/turn` |
| `NYAYA_PREVIEW_MAX_TOKENS` | `6144` | Max completion tokens per LLM leg |
| `NYAYA_PREVIEW_TIMEOUT_S` | `45.0` | Per-attempt upstream LLM timeout in seconds |
| `NYAYA_PREVIEW_TURN_BUDGET_S` | `120.0` | Total multi-round turn budget in seconds |
| `NYAYA_PREVIEW_MAX_HISTORY` | `8` | Max prior conversation turns sent to `/preview/turn` |
| `NYAYA_PREVIEW_MAX_TOOL_ROUNDS` | `3` | Max tool-calling rounds per `/preview/turn` request |
| `NYAYA_PREVIEW_MAX_TOOL_CHARS` | `16000` | Structure-aware per-tool context budget (`prune_for_model`) |
| `NYAYA_PREVIEW_TOOL_TIMEOUT_S` | `45.0` | Base per-tool execution timeout in seconds so sibling tools complete in parallel (automatically scaled to `75.0s` for `get_judgment` / `get_judgments_batch` and `60.0s` for `verify_citations`, capped by remaining turn budget) |
| `NYAYA_PREVIEW_MAX_TOTAL_TOOL_CHARS` | `24000` | Aggregate tool payload character cap across parallel tool calls |
| `NYAYA_PREVIEW_MAX_CONTEXT_CHARS` | `40000` | Total synthesis prompt character budget after compacting oldest history turns |
| `NYAYA_PREVIEW_SSE_KEEPALIVE_S` | `15.0` | Keepalive `ping` event interval on `/preview/turn` |
| `NYAYA_PREVIEW_THINKING` | `false` | Enable NVIDIA NIM `chat_template_kwargs.enable_thinking` when targeting `nvidia.com` |
| `HF_TOKEN` | unset | Optional Hugging Face token for ingest backfill downloads (`nyaya-ingest`) |
| `NYAYA_DUCKDB_MEMORY_LIMIT` | unset | Override DuckDB memory cap during `nyaya-ingest` Lance/Parquet builds |
| `NYAYA_INGEST_WORKERS` | `8` | Concurrent worker count for `nyaya-ingest sync` |
| `NYAYA_PUBLIC_BASE_URL` | unset | Override public base URL when emitting release manifests in `nyaya-ingest publish` |
| `NYAYA_REQUIRE_SOURCE_PINS`, `NYAYA_UPDATE_SOURCE_PINS` | unset | Enforce or update SHA-256 pins in `sources.lock.yaml` during ingestion |
| `GITHUB_TOKEN` / `GH_TOKEN`, `GITHUB_REPOSITORY` | unset | Used by `nyaya-ingest publish --target gh-release` via `gh` CLI |

## Storage, PDF Fetcher & HTTP Security

- **3-Tier Hybrid Corpus (`mcp/nyaya/storage/`):**
  - `sqlite_store.py`: Read-only immutable SQLite FTS5 core (`nyaya-core.sqlite`) with statutes, Constitution Amendments 1–106, CPC First Schedule (58 Orders / 104 rules), 148 criminal (`IPC/CrPC/IEA ↔ BNS/BNSS/BSA`) + 33 tax (`ITAct1961 ↔ ITAct2025`) concordance mappings, judicial invalidations, point-in-time reconstruction (`point_in_time.py`), SC metadata, `cause_lists` table, citation edges (`trace_precedent` omits heuristic `treatment`), and 63-entry courts directory (`data_status`).
  - `lance_store.py`: Lazy LanceDB reader over **6** tables (`2,277,037` chunks: `core_provisions` `40,939`, `sc_chunks` `115,486`, `hc_hot_chunks` `200,000`, `tribunal_chunks` `813,250`, and `cad_debates` `45,022` with float16 384-dim `BAAI/bge-small-en-v1.5` vectors + native Rust BM25 FTS; `state_acts_regulators` `1,062,340` BM25 FTS), local or on Railway Bucket (`s3://<bucket>/lancedb`), supporting hybrid RRF (`retrieval/hybrid.py`, enabled by default via `NYAYA_HYBRID_SEARCH=true`).
  - `duckdb_store.py` & `manifest.py`: Partition-pruned DuckDB `httpfs` over compacted ZSTD Parquet (`102,719,662` rows across `442` partitions; `256MB` memory limit, `192MB` temp spill cap, `10s` `con.interrupt()` timeout). HC scans require a partition-narrowing filter (`court`, `state`, `cnr`, or `<=5`-year window; free-text `judge`/`act`/`party` do not satisfy the guard); DDL District scans (`state=*/year=*.parquet`, `287` partitions) require `state`, `cnr`, or `<=5`-year window.
- **Direct AWS S3 & Portal PDF Fetcher (`mcp/nyaya/storage/pdf_fetcher.py`):** `DirectS3PdfFetcher` fetches judgment PDFs directly over anonymous HTTPS from strictly allowlisted buckets (`indian-supreme-court-judgments`, `indian-high-court-judgments` under `data/pdf/year=...`) and official tribunal portals (incl. `efiling.nclat.gov.in`, `nclat.nic.in`), enforcing `200 MiB` (configurable via `NYAYA_MAX_PDF_BYTES`) / `1,200`-page limits, `asyncio.Condition` admission gate (`max_concurrent=4`, `max_inflight_bytes=256 MiB`), `%PDF-` magic checks, HTTP `Range` resume on transient stream drops, disk-streamed file-backed `pypdfium2` text extraction with SCR header stripping & ligature repair, **15-page bounded Apache-2.0 OCR** by default (`NYAYA_ENABLE_OCR=true`: first 10 + last 5 pages with `page_start`/`page_end` hint; scanned PDFs exceeding the 15-page bound fail closed to metadata-only for full-document publication-ban safety), and a slice/OCR-aware `256 MiB` zstd disk LRU (`lru.sqlite`).
- **HTTP Middleware (`mcp/nyaya/ratelimit.py`, `mcp/nyaya/concurrency.py`, `mcp/nyaya/security_headers.py`):** Per-IP fixed-window rate limits (`120` reads, `120` `/health`, `30` MCP `POST` including `/mcp`, `/api/mcp-preview/call`, and `/api/audit-brief`, `20` analytics, `20` heavy cold-tier `GET /api/judgments`, `15` preview AI `POST /preview/*` req/min/IP; `50k`-key LRU or Redis via `REDIS_URL`; loopback exempt **only** for `/health` without `X-Forwarded-For`), `1 MiB` (`1,048,576` B) streaming body-size cap, `ConcurrencyLimitMiddleware` (`64` global, `8`/IP general, `4`/IP MCP, `1`/IP preview `POST /preview/turn`), `RequestDeadlineMiddleware` (`45.0s` non-streaming `504`, exempting `/preview/turn` and `/health`), proxy-header trust requiring `NYAYA_TRUST_PROXY_HEADERS` truthy **and** `NYAYA_TRUSTED_PROXY_HOPS > 0` **and** peer in `NYAYA_TRUSTED_PROXY_CIDRS` (failing closed on short chains), `X-Request-ID`, and CSP/XFO/COOP/CORP/proxy-aware HSTS headers.

## Ingestion Pipeline (`nyaya-ingest`)

`nyaya-ingest` (available via `uv sync --extra ingest`) builds and verifies SQLite, LanceDB, and Parquet corpus artifacts offline or in `.github/workflows/ingest-refresh.yml` (daily cause lists also refresh via `.github/workflows/cause-list-refresh.yml`):

```bash
cd mcp
uv sync --extra ingest
uv run nyaya-ingest sync --tier daily --work-dir ./work        # Dattam SC/HC + PRS + NCLAT + cause lists (or --tier static for Vaquill/DDL/IL-TUR/CAD/LeCNet)
uv run nyaya-ingest build-citations --sqlite ./build/nyaya-core.sqlite --work-dir ./work   # LeCNet + resumable S3 SC PDF citation extraction
uv run nyaya-ingest sync-cause-lists --work-dir ./work --publish-bucket                   # Daily CAPTCHA-free cause lists -> Railway Bucket
uv run nyaya-ingest build-sqlite --work-dir ./work --out ./build/nyaya-core.sqlite        # skips loading HC/DDL rows (served from Parquet)
uv run nyaya-ingest build-lance-fts --with-embeddings --hot-hc-limit 200000 --work-dir ./work --out ./build/lancedb
uv run nyaya-ingest build-embeddings --out ./build/lancedb --vector-dtype float16         # standalone embedding backfill
uv run nyaya-ingest compact-parquet --work-dir ./work --out ./build                       # zero-OOM DuckDB streaming compaction (HC 20.91M + DDL 80.9M)
uv run nyaya-ingest verify-gate --build-dir ./build --strict   # enforces 8 Legal Integrity Gate suites & emits gate-pass.json with SHA-256s
uv run nyaya-ingest publish --build-dir ./build --target all --tag corpus-vYYYY.MM.DD       # atomic blue/green swap on Railway Bucket + GitHub Releases (dynamic UTC default tag)

# Or run the pipeline (sync -> build-sqlite -> build-lance-fts -> compact-parquet -> verify-gate -> publish):
# Note: `all` skips `build-citations`, `sync-cause-lists`, `build-embeddings`, and standalone `extract`.
uv run nyaya-ingest all --fixture --dry-run
```

Subcommands & aliases (`mcp/nyaya/ingest/cli.py`): `sync` (alias `fetch`), `extract`, `build-sqlite`, `build-lance-fts` (alias `build-lance`), `build-embeddings`, `compact-parquet` (alias `build-parquet`), `verify-gate` (alias `gate`), `publish`, `fetch-baseline`, `all`, `build-citations`, and `sync-cause-lists`.

## Client Configuration

### Local (`stdio`, Recommended for Private Client Briefs)

From a source clone (works immediately):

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

*(Commercial firms can add `"env": { "NYAYA_COMMERCIAL_SAFE_ONLY": "1" }` or append `"--commercial-safe-only"` to `"args"`.)*

### Remote (Streamable HTTP)

```json
{
  "mcpServers": {
    "nyaya": {
      "url": "https://<your-domain>/mcp"
    }
  }
}
```

### opencode / FastMCP Client

```bash
opencode mcp add nyaya -- uv run --directory /path/to/nyaya/mcp nyaya-mcp
# or remote HTTP:
opencode mcp add nyaya --transport http --url https://<your-domain>/mcp
```

```python
import asyncio
from fastmcp import Client

async def main():
    async with Client("https://<your-domain>/mcp") as client:
        tools = await client.list_tools()
        result = await client.call_tool("get_provision", {"citation": "Article 21"})
        print(len(tools), result)

asyncio.run(main())
```

## Development & Testing

```bash
cd mcp
uv sync --extra http --extra ingest --dev
uv run ruff check nyaya/ tests/ eval/
uv run mypy nyaya/
uv run pytest --cov=nyaya --cov-fail-under=78
uv run python eval/retrieval_eval.py --fixture tests/fixtures/mini_corpus
uv lock --check
```

Build the hermetic offline test corpus manually:

```bash
cd mcp
uv run python -m tests.fixtures.mini_corpus.builder /tmp/mini_corpus
uv run nyaya-mcp --transport stdio --data-dir /tmp/mini_corpus --no-download --offline-only
```

## Project Structure

```text
mcp/
├── pyproject.toml                  # nyaya-mcp package, [http]/[dotenv]/[ingest]/[dev] extras
├── uv.lock                         # Locked dependencies (verified in CI + security.yml)
├── nyaya/
│   ├── cli.py                      # nyaya-mcp / nyaya entrypoint (--transport stdio|http, sync)
│   ├── mcp_app.py                  # Import-pure create_mcp() factory (zero stdout/env side effects)
│   ├── http_app.py                 # create_http_app() Starlette stack (/health, /mcp, /api/*, /preview/*, SPA)
│   ├── server.py                   # Compatibility shim delegating to cli.py / http_app.py
│   ├── config.py                   # Runtime Settings & rate-limit configuration
│   ├── exceptions.py               # 9 canonical NyayaError subclasses
│   ├── models.py                   # v2 Pydantic schemas & CorpusStatusResponse
│   ├── citations.py                # Shared Indian legal citation parser & verifier
│   ├── sanitize.py                 # OWASP LLM01 <corpus_text> framing, Tag strip & pub-ban checks
│   ├── ratelimit.py                # Right-most XFF, 50k-key LRU, streaming BodySizeLimitMiddleware
│   ├── security_headers.py         # Pure-ASGI CSP, XFO, COOP/CORP, proxy-aware HSTS
│   ├── rest.py                     # /api/corpus-status, /acts, /judgments, /analytics, /tools, /mcp-preview/call, /audit-brief, /health-summary
│   ├── preview/                    # Native OpenAI-compatible 15-tool preview (/preview/health, /preview/turn)
│   ├── storage/                    # sqlite_store, lance_store, duckdb_store, pdf_fetcher, point_in_time, cause_list_store, live_docket, manifest, memory_backend
│   ├── retrieval/                  # query_analyzer, lexical_engine, hybrid, paragraph_bm25, ranking (RRF)
│   ├── ingest/                     # lockfile, state, fetchers/, extract/, builders/, gate, publish, data/
│   ├── tools/                      # 15 v2.2 MCP tool modules + fail-fast registry
│   ├── resources/                  # 9 nyaya:// resources (incl. fir-portals)
│   └── prompts/                    # 4 practitioner/student MCP prompts
├── eval/                           # Offline retrieval eval (retrieval_eval.py + 90-case golden.jsonl)
└── tests/                          # Offline unit, contract, preview, studio & mini_corpus fixture tests
```

## License

Code is **Apache-2.0** (`../LICENSE`). The hosted `nyaya-corpus` bundle is **CC-BY-NC-SA-4.0** due to inclusion of `ddl_81m` (`CC-BY-NC-SA-4.0`) and `ILDC`/`IL-TUR` (`CC-BY-NC-SA-4.0` / `CC-BY-NC-4.0`); commercial operators can self-host a **`CC-BY-4.0`** commercial-safe subset via `NYAYA_COMMERCIAL_SAFE_ONLY=1` / `--commercial-safe-only`. See [`../DATA_LICENSE.md`](../DATA_LICENSE.md), [`../NOTICE`](../NOTICE), and [`../TRUSTED_SOURCES.md`](../TRUSTED_SOURCES.md).
