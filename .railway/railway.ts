import { defineRailway, github, preserve, project, service } from "railway/iac";

// Railway IaC (https://docs.railway.com/infrastructure-as-code), the replacement
// for the deprecated railway.toml Config-as-Code, which Railway stops reading
// on 2026-12-01.
//
// Single-service Railway architecture (database-free, sleep-on-idle, v2.2.0):
// - One service, one origin: the root multi-stage Dockerfile builds the Next.js
//   SPA (Node 26 stage) and the Python 3.12 Debian-slim MCP runtime with a baked
//   read-only SQLite core (corpus-v2026.12.01-v22: 363,448 citation edges,
//   48,131 SC judgments, 41,190 provisions, 43 daily cause lists, 89 courts,
//   9 nyaya:// resources incl. fir-portals), pre-installed DuckDB httpfs
//   extension, tesseract-ocr, and pre-cached BAAI/bge-small-en-v1.5 ONNX
//   embeddings in /app/models (`FASTEMBED_CACHE_PATH=/app/models`), then serves
//   the SPA + REST + /mcp + /preview from a single uvicorn process
//   (`nyaya.cli --transport http`).
// - Attach a Railway Storage Bucket (Tigris S3, private) to this service and
//   set the dashboard deployment region to `asia-southeast1` (Singapore) for
//   minimal RTT to Indian users and AWS `ap-south-1` (Mumbai) Open Data PDFs.
// - The server is stateless (`stateless_http=True`): safe to scale `replicas`
//   later without code changes; multi-replica deployments should also configure
//   REDIS_URL for cross-replica rate limiting (mcp/nyaya/ratelimit.py).
//
// Managed with `railway config plan` (dry run) and `railway config apply`.
//
// NOTE: reconciled against the live project via `railway config plan`. The
// builder (DOCKERFILE, root Dockerfile, auto-detected), deployment region
// (`asia-southeast1`), restart policy (ON_FAILURE, max 3 retries), and
// healthcheck interval (30 s) are dashboard service settings; verify them in
// the service Settings panel. Always review `railway config plan --detailed-exit-code`
// before applying: variables absent from `env` are deleted on apply.

export default defineRailway(() =>
  project("nyaya", {
    resources: [
      service("nyaya", {
        source: github("paragmraw/nyaya", { branch: "main" }),
        healthcheck: "/health",
        healthcheckTimeout: 60,
        replicas: 1,
        // Keep sleep-on-idle (sleepApplication) and IPv6 egress enabled.
        deploy: { sleepApplication: true, ipv6EgressEnabled: true },
        env: {
          // Railway Storage Bucket (Tigris S3) cold tiers: 6 LanceDB tables (2,277,037
          // chunks total: `core_provisions` 40,939, `sc_chunks` 115,486,
          // `hc_hot_chunks` 200,000, `cad_debates` 45,022, `tribunal_chunks` 813,250
          // with float16 `BAAI/bge-small-en-v1.5` embeddings + native Rust BM25 FTS;
          // `state_acts_regulators` 1,062,340 BM25 FTS only), compacted ZSTD Parquet
          // partitions (102,663,418 rows / 442 partitions: 20,853,976 HC, 80,935,944
          // DDL District, 813,215 Tribunals, 48,131 SC, 12,152 Regulators), and
          // `current/cause_lists.jsonl` daily cache. preserve() keeps the live
          // credentials configured in Railway Variables.
          NYAYA_BUCKET_ENDPOINT: preserve(),
          NYAYA_BUCKET_NAME: preserve(),
          NYAYA_BUCKET_ACCESS_KEY_ID: preserve(),
          NYAYA_BUCKET_SECRET_ACCESS_KEY: preserve(),
          NYAYA_BUCKET_REGION: "auto",
          NYAYA_BUCKET_URL_STYLE: "vhost",
          // Build-time SQLite core release artifact (Dockerfile Stage 2b); preserve()
          // keeps the release URL and SHA-256 configured in Railway Variables.
          NYAYA_CORE_SQLITE_URL: preserve(),
          NYAYA_CORE_SQLITE_SHA256: preserve(),
          // Right-most trusted proxy hop count (1 behind Railway edge).
          // Header trust is an explicit opt-in; direct deployments leave both at 0.
          NYAYA_TRUSTED_PROXY_HOPS: "1",
          NYAYA_TRUST_PROXY_HEADERS: "1",
          NYAYA_TRUSTED_PROXY_CIDRS: preserve(),
          // FastMCP Host/Origin allowlists (defaults in mcp/nyaya/config.py).
          NYAYA_ALLOWED_HOSTS: preserve(),
          NYAYA_ALLOWED_ORIGINS: preserve(),
          // The container listens on 0.0.0.0 behind the Railway edge.
          NYAYA_ALLOW_DIRECT_EXPOSURE: "1",
          // Core runtime flags & overrides; preserve() keeps live Railway Variables.
          NYAYA_LOG_LEVEL: preserve(),
          NYAYA_MANIFEST_URL: preserve(),
          NYAYA_MANIFEST_TTL_S: preserve(),
          NYAYA_OFFLINE_ONLY: preserve(),
          NYAYA_MAX_PDF_BYTES: preserve(),
          // Capability auth & public-access flags (optional operator API key).
          NYAYA_OPERATOR_API_KEY: preserve(),
          NYAYA_REQUIRE_API_KEY: preserve(),
          NYAYA_PREVIEW_PUBLIC: preserve(),
          NYAYA_LIVE_DOCKET_PUBLIC: preserve(),
          // Academic/research-inclusive default (CC-BY-NC-SA-4.0 hosted corpus due to
          // DDL 81M & ILDC/IL-TUR tagged commercial_safe=false); set "true" for
          // commercial-only CC-BY-4.0 lock (see DATA_LICENSE.md).
          NYAYA_COMMERCIAL_SAFE_ONLY: "false",
          // v2.2.0 defaults: 15-page bounded Apache-2.0 OCR (`tesseract-ocr`) and
          // hybrid BM25 + float16 `BAAI/bge-small-en-v1.5` ONNX RRF (pre-cached at
          // `/app/models` via Dockerfile `FASTEMBED_CACHE_PATH`, zero API keys).
          NYAYA_ENABLE_OCR: "true",
          NYAYA_HYBRID_SEARCH: "true",
          NYAYA_EMBEDDING_ENDPOINT: preserve(),
          NYAYA_EMBEDDING_MODEL: preserve(),
          // Optional BYO official/licensed live docket adapter (get_cause_list live=true).
          NYAYA_LIVE_DOCKET_API_URL: preserve(),
          NYAYA_LIVE_DOCKET_API_KEY: preserve(),
          // Optional Redis URL for multi-replica rate limiting.
          REDIS_URL: preserve(),
          // Optional OpenAI-compatible AI key for the /preview Ask tab
          // (NYAYA_PREVIEW_API_KEY, NVIDIA_API_KEY, or OPENAI_API_KEY).
          // Core MCP retrieval, Direct MCP Runner (15 tools), and Brief Citation
          // Auditor (50k chars) operate deterministically with zero API keys.
          NVIDIA_API_KEY: preserve(),
          OPENAI_API_KEY: preserve(),
          NYAYA_PREVIEW_API_KEY: preserve(),
          NYAYA_PREVIEW_BASE_URL: preserve(),
          NYAYA_PREVIEW_MODEL: preserve(),
          NYAYA_PREVIEW_TEMPERATURE: preserve(),
          NYAYA_PREVIEW_MAX_TOKENS: preserve(),
          NYAYA_PREVIEW_TIMEOUT_S: preserve(),
          NYAYA_PREVIEW_TURN_BUDGET_S: preserve(),
          NYAYA_PREVIEW_MAX_HISTORY: preserve(),
          NYAYA_PREVIEW_MAX_TOOL_ROUNDS: preserve(),
          NYAYA_PREVIEW_MAX_TOOL_CHARS: preserve(),
          NYAYA_PREVIEW_TOOL_TIMEOUT_S: preserve(),
          NYAYA_PREVIEW_MAX_TOTAL_TOOL_CHARS: preserve(),
          NYAYA_PREVIEW_MAX_CONTEXT_CHARS: preserve(),
          NYAYA_PREVIEW_SSE_KEEPALIVE_S: preserve(),
          NYAYA_PREVIEW_THINKING: preserve(),
        },
      }),
    ],
  }),
);
