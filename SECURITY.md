# Security Policy

## Supported Versions

Nyaya v2.2 security fixes are applied to `main`.

| Version | Supported |
|---|---|
| `2.2.x` | Yes (`main`) |
| `< 2.2` | End-of-life (replaced by v2.2) |

## Reporting a Vulnerability

Email **mail@parag.tech** with a description of the vulnerability, reproduction steps, and impact assessment.

- **Do not** open a public GitHub issue for security vulnerabilities.
- You will receive an acknowledgement within 48 hours.
- We will investigate and respond with a fix timeline within 7 days.
- Please do not disclose the vulnerability publicly until a fix is released.

## Security Architecture

Nyaya implements defense-in-depth at the transport, middleware, storage, and LLM-prompt layers:

### Rate Limiting & Body Caps (`mcp/nyaya/ratelimit.py`)

- Read / REST endpoints (`GET /api/*`, `GET /preview/health`): `120` req/min/IP
- MCP tool & brief-audit calls (`POST /mcp`, `POST /api/mcp-preview/call`, `POST /api/audit-brief`): `30` req/min/IP
- DuckDB Parquet analytics (`GET /api/analytics`) and cold-tier judgment reads (`GET /api/judgments` with `hc`/`high_court`/`tribunal`/`district`/`district_court`/`all`): `20` req/min/IP
- Preview AI turns (`POST /preview/*`): `15` req/min/IP
- `/health`: `120` req/min/IP, answered from a 15-second single-flight snapshot so it never runs cold-tier probes per request
- Streaming body cap (`BodySizeLimitMiddleware`): `1 MB` (`1,048,576` B) enforced both via safe `Content-Length` parsing (invalid/negative values return HTTP `400`, never `500`) and chunked `receive` counting (`413` on overflow)
- In-flight admission control (`ConcurrencyLimitMiddleware`): global `64`, general `8`/IP, MCP `4`/IP, preview `1`/IP (`POST /preview/turn`); excess work is rejected with `429` rather than queued. `RequestDeadlineMiddleware` enforces a `45.0s` deadline on non-streaming HTTP requests (`504` on timeout; exempts `/preview/turn` and `/health`)
- Trusted proxy header extraction: `X-Forwarded-For` and `X-Forwarded-Proto` are ignored by default (`NYAYA_TRUSTED_PROXY_HOPS=0`, `NYAYA_TRUST_PROXY_HEADERS=0`); they are honoured only when `NYAYA_TRUST_PROXY_HEADERS` is truthy **and** `NYAYA_TRUSTED_PROXY_HOPS >= 1` **and** the immediate socket peer is inside `NYAYA_TRUSTED_PROXY_CIDRS` (if configured). Both headers are peeled right-to-left and shorter chains fail closed (ignored rather than clamped to an attacker-controlled left-most value). On Railway (`RAILWAY_ENVIRONMENT`), defaults are `NYAYA_TRUSTED_PROXY_HOPS=1` and `NYAYA_TRUST_PROXY_HEADERS=1` with `DEFAULT_TRUSTED_PROXY_CIDRS`; direct deployments stay at zero.
- Loopback is exempt from rate limiting only for `/health` when `X-Forwarded-For` is absent (container/healthcheck probes)
- Bounded memory: `InMemoryBackend` uses a thread-safe `OrderedDict` LRU capped at `50,000` keys; optional `REDIS_URL` enables shared multi-replica counters (fail-open to in-memory on Redis outages)
- Host/Origin guard: FastMCP validates the `Host` and browser `Origin` headers (`421`/`403`) against `NYAYA_ALLOWED_HOSTS` / `NYAYA_ALLOWED_ORIGINS`; CORS uses the same origin list and allows `Content-Type`, `Accept`, `Authorization`, and `X-Nyaya-API-Key`
- Direct exposure is opt-in: binding `0.0.0.0` (or `::` / `[::]`) without a trusted proxy (`NYAYA_TRUSTED_PROXY_HOPS=0`) refuses to start (exit code `2`) unless `NYAYA_ALLOW_DIRECT_EXPOSURE=1`; the shipped container (`Dockerfile`), Compose (`docker-compose.yml`), and Railway (`.railway/railway.ts`) set `NYAYA_ALLOW_DIRECT_EXPOSURE=1` because the platform proxy or loopback-only port mapping (`127.0.0.1:8000:8000`) fronts the listener. Running `nyaya-mcp --transport http --host 0.0.0.0` directly outside those environments still requires `NYAYA_ALLOW_DIRECT_EXPOSURE=1`.
- Capability authentication: `NYAYA_OPERATOR_API_KEY` + `X-Nyaya-API-Key`/Bearer gates expensive or credential-spending capabilities (`live=true` cause lists over HTTP, optionally `/preview/turn`, `/mcp`, `/api/*` via `NYAYA_REQUIRE_API_KEY=1`). Keys are compared in constant time and never embedded in the SPA.

### Security Headers & CORS (`mcp/nyaya/security_headers.py`, `mcp/nyaya/http_app.py`)

- `Content-Security-Policy`: `default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'`
- `X-Frame-Options: DENY`
- `X-Content-Type-Options: nosniff`
- `Referrer-Policy: strict-origin-when-cross-origin`
- `Permissions-Policy: camera=(), microphone=(), geolocation=()`
- `Cross-Origin-Opener-Policy: same-origin` and `Cross-Origin-Resource-Policy: same-origin`
- `Strict-Transport-Security`: `max-age=31536000; includeSubDomains` when `scheme == "https"` or `X-Forwarded-Proto: https` (peeled right-to-left and failing closed on short chains; honoured only when `NYAYA_TRUST_PROXY_HEADERS` is truthy **and** `NYAYA_TRUSTED_PROXY_HOPS > 0` **and** the peer matches `NYAYA_TRUSTED_PROXY_CIDRS` if configured)
- CORS restricted to `NYAYA_ALLOWED_ORIGINS` (default: `https://nyaya.parag.tech`, `http://localhost:3000`, `http://127.0.0.1:3000`; `allow_credentials=False`, methods `GET`/`POST`/`OPTIONS`, allowed headers `Content-Type`, `Accept`, `Authorization`, `X-Nyaya-API-Key`, exposed header `X-Request-ID`)

### OWASP LLM01 & Corpus Sanitization (`mcp/nyaya/sanitize.py`)

- Primary legal text is treated as **untrusted data**, wrapped in `<corpus_text doc_id="..." source="..." license="..." commercial_safe="..." as_of="..." sha256="..." trust="untrusted_primary_law">...</corpus_text>`
- Strips C0/C1 controls, BiDi overrides, soft hyphens (`U+00AD`), mid-text BOM (`U+FEFF`), variation selectors, and Unicode Tag characters (`U+E0000–U+E007F`)
- Escapes inner breakout/control delimiters (`</corpus_text>`, `<system>`, `<instructions>`, `<|im_start|>`, `<|im_end|>`)
- Enforces statutory publication bans (sealed/in-camera orders, IPC s. 228A / BNS s. 72, POCSO, JJ Act s. 74, HIV Act s. 34) via `check_publication_ban()`

### Storage, DuckDB & Direct S3 PDF Isolation

- **SQLite Core:** Opened strictly read-only (`mode=ro&immutable=1`, `PRAGMA query_only=ON`, `mmap_size=64 MB`).
- **DuckDB Parquet:** `httpfs` pre-installed at image build time into `/app/duckdb_ext` (`autoinstall_known_extensions=false`); hard-capped at `memory_limit='256MB'`, `threads=2`, 10s `con.interrupt()` timeout, and mandatory partition guards (`QueryTooBroad`). Private Railway Bucket secrets are scoped strictly (`SCOPE 's3://<bucket>'`) so credentials never leak onto public URLs.
- **Direct S3 PDF Fetcher & Bounded OCR (`pdf_fetcher.py`, `ingest/extract/ocr.py`):** Enforces a strict bucket/host allowlist (`indian-supreme-court-judgments`, `indian-high-court-judgments`, `ncdrc.nic.in`, `nclat.nic.in`, `efiling.nclat.gov.in`, `sci.gov.in`, `digiscr.sci.gov.in`, `egazette.gov.in`, `*.s3.ap-south-1.amazonaws.com`), strict key regex, `follow_redirects=False`, 200 MiB stream cap (configurable via `NYAYA_MAX_PDF_BYTES`), `%PDF-` magic-byte gate, `asyncio.Condition` admission gate (`_DownloadAdmissionGate`, `max_concurrent=4`, `max_inflight_bytes=256 MiB`), disk-streamed file-backed `pypdfium2` extraction with HTTP `Range` resume on transient stream drops, 1,200-page cap, `chars_per_page >= 50` and `printable_ratio >= 0.70` quality gates, and a 256 MiB disk zstd LRU cache (`NYAYA_CACHE_DIR`). Default-enabled 15-page bounded OCR (`NYAYA_ENABLE_OCR=true`) permits only Apache-2.0 backends (`tesseract` CLI or `rapidocr_onnxruntime`); scanned PDFs exceeding the 15-page OCR bound fail closed to metadata-only so un-scanned pages can never bypass publication-ban verification.
- **BYO Live Docket URL Hygiene (`live_docket.py`, `cause_list_store.py`):** Rejects any URL containing banned scraped/unclear-rights substrings (`_BANNED_URI_SUBSTRINGS`) and restricts live docket endpoints to `http(s)` URLs.
- **License & Supply-Chain Hygiene:** CI `.github/workflows/security.yml` runs `pip-audit` on `mcp/`, `npm audit` on `web/`, `gitleaks`, and enforces the `license-hygiene` lockfile gate banning copyleft PDF/OCR packages (`ecourts`, `pymupdf`, `fitz`, `surya-ocr`) and legacy database/vector client drivers in `mcp/uv.lock`, while `.github/workflows/ci.yml` runs the `trivy` container image scan.

### Deployment Recommendations

- Run containers with `--read-only`, `--cap-drop=ALL`, `--security-opt no-new-privileges:true`, non-root user `nyaya` (`UID 1000`), and a disk-backed cache volume (`NYAYA_CACHE_DIR=/var/cache/nyaya` in Compose) so `tmpfs` never exhausts `mem_limit: 1g`.
- Deploy behind a TLS-terminating reverse proxy (Railway edge / Cloudflare / nginx) that enforces client header/body read timeouts, and match `NYAYA_TRUSTED_PROXY_HOPS` to your proxy chain depth (`0` if directly exposed). Direct `0.0.0.0` exposure additionally requires `NYAYA_ALLOW_DIRECT_EXPOSURE=1`; without a front proxy it is vulnerable to slowloris because uvicorn has no header-read timeout.
- Execute `nyaya-ingest` only in trusted CI or offline environments; verify `gate-pass.json` before publishing artifacts.
- Set `NYAYA_COMMERCIAL_SAFE_ONLY=1` for commercial deployments that must exclude `CC-BY-NC` datasets (`DDL 81M`, `ILDC`).
