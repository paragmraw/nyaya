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
- DuckDB Parquet analytics (`GET /api/analytics`) and cold-tier judgment reads (`GET /api/judgments` with `high_court`/`tribunal`/`district`/`all`): `20` req/min/IP
- Preview AI turns (`POST /preview/turn`): `15` req/min/IP
- `/health`: `120` req/min/IP, answered from a 15-second single-flight snapshot so it never runs cold-tier probes per request
- Streaming body cap (`BodySizeLimitMiddleware`): `1 MB` enforced both via safe `Content-Length` parsing (invalid/negative values return HTTP `400`, never `500`) and chunked `receive` counting (`413` on overflow)
- In-flight admission control (`ConcurrencyLimitMiddleware`): global `64`, general `8`/IP, MCP `4`/IP, preview `1`/IP; excess work is rejected with `429` rather than queued
- Trusted proxy IP extraction: `X-Forwarded-For` is ignored by default (`NYAYA_TRUSTED_PROXY_HOPS=0`); it is honoured only when an operator sets one or more hops **and** enables `NYAYA_TRUST_PROXY_HEADERS`/the peer is inside `NYAYA_TRUSTED_PROXY_CIDRS`, and a shorter chain is ignored rather than clamped to the attacker-controlled left-most value. Railway defaults to one trusted hop automatically; direct deployments stay at zero.
- Loopback is exempt from rate limiting only for `/health` (container/healthcheck probes)
- Bounded memory: `InMemoryBackend` uses a thread-safe `OrderedDict` LRU capped at `50,000` keys; optional `REDIS_URL` enables shared multi-replica counters (fail-open to in-memory on Redis outages)
- Host/Origin guard: FastMCP validates the `Host` and browser `Origin` headers (`421`/`403`) against `NYAYA_ALLOWED_HOSTS` / `NYAYA_ALLOWED_ORIGINS`; CORS uses the same origin list and allows `X-Nyaya-API-Key`/`Authorization`
- Direct exposure is opt-in: binding `0.0.0.0` without a trusted proxy refuses to start unless `NYAYA_ALLOW_DIRECT_EXPOSURE=1`; the shipped container sets it because the platform proxy fronts the listener, and Compose publishes only `127.0.0.1`
- Capability authentication: `NYAYA_OPERATOR_API_KEY` + `X-Nyaya-API-Key`/Bearer gates expensive or credential-spending capabilities (`live=true` cause lists over HTTP, optionally `/preview/turn`, `/mcp`, `/api/*` via `NYAYA_REQUIRE_API_KEY=1`). Keys are compared in constant time and never embedded in the SPA.

### Security Headers & CORS (`mcp/nyaya/security_headers.py`, `mcp/nyaya/http_app.py`)

- `Content-Security-Policy` (`default-src 'self'`, `frame-ancestors 'none'`, `base-uri 'self'`, `form-action 'self'`)
- `X-Frame-Options: DENY`
- `X-Content-Type-Options: nosniff`
- `Referrer-Policy: strict-origin-when-cross-origin`
- `Permissions-Policy: camera=(), microphone=(), geolocation=()`
- `Cross-Origin-Opener-Policy: same-origin` and `Cross-Origin-Resource-Policy: same-origin`
- `Strict-Transport-Security`: `max-age=31536000; includeSubDomains` when `scheme == "https"` or `X-Forwarded-Proto: https` (when `NYAYA_TRUSTED_PROXY_HOPS > 0`)
- CORS restricted to `https://nyaya.parag.tech` (`allow_credentials=False`, `GET`/`POST`/`OPTIONS`, `Content-Type`/`Accept`)

### OWASP LLM01 & Corpus Sanitization (`mcp/nyaya/sanitize.py`)

- Primary legal text is treated as **untrusted data**, wrapped in `<corpus_text doc_id="..." source="..." license="..." commercial_safe="..." as_of="..." sha256="..." trust="untrusted_primary_law">...</corpus_text>`
- Strips C0/C1 controls, BiDi overrides, soft hyphens (`U+00AD`), mid-text BOM (`U+FEFF`), variation selectors, and Unicode Tag characters (`U+E0000–U+E007F`)
- Escapes inner breakout/control delimiters (`</corpus_text>`, `<system>`, `<instructions>`, `<|im_start|>`, `<|im_end|>`)
- Enforces statutory publication bans (sealed/in-camera orders, IPC s. 228A / BNS s. 72, POCSO, JJ Act s. 74, HIV Act s. 34) via `check_publication_ban()`

### Storage, DuckDB & Direct S3 PDF Isolation

- **SQLite Core:** Opened strictly read-only (`mode=ro&immutable=1`, `PRAGMA query_only=ON`, `mmap_size=64 MB`).
- **DuckDB Parquet:** `httpfs` pre-installed at image build time into `/app/duckdb_ext` (`autoinstall_known_extensions=false`); hard-capped at `memory_limit='256MB'`, `threads=2`, 10s `con.interrupt()` timeout, and mandatory partition guards (`QueryTooBroad`). Private Railway Bucket secrets are scoped strictly (`SCOPE 's3://<bucket>'`) so credentials never leak onto public URLs.
- **Direct S3 PDF Fetcher & Opt-in OCR (`pdf_fetcher.py`, `ingest/extract/ocr.py`):** Enforces a strict bucket/host allowlist (`indian-supreme-court-judgments`, `indian-high-court-judgments`, `ncdrc.nic.in`, `nclat.nic.in`, `efiling.nclat.gov.in`, `sci.gov.in`, `digiscr.sci.gov.in`, `egazette.gov.in`, `*.s3.ap-south-1.amazonaws.com`), strict key regex, `follow_redirects=False`, 200 MiB stream cap (configurable via `NYAYA_MAX_PDF_BYTES`), `%PDF-` magic-byte gate, `asyncio.Semaphore(4)` with bounded in-flight byte admission control, disk-streamed file-backed `pypdfium2` extraction with HTTP `Range` resume on transient stream drops, 1,200-page cap, `chars_per_page >= 50` and `printable_ratio >= 0.70` quality gates, and a 256 MB disk zstd LRU cache (`NYAYA_CACHE_DIR`). Opt-in OCR (`NYAYA_ENABLE_OCR=true`) permits only Apache-2.0 backends (`tesseract` CLI or `rapidocr_onnxruntime`).
- **BYO Live Docket URL Hygiene (`live_docket.py`, `cause_list_store.py`):** Rejects any URL containing banned scraped/unclear-rights substrings (`_BANNED_URI_SUBSTRINGS`) and restricts live docket endpoints to `http(s)` URLs.
- **License & Supply-Chain Hygiene:** CI `.github/workflows/security.yml` runs `pip-audit` on `mcp/`, `npm audit` on `web/`, `trivy` (image scan in `ci.yml`), `gitleaks`, and enforces the `license-hygiene` lockfile gate banning copyleft PDF/OCR packages (`ecourts`, `pymupdf`, `fitz`, `surya-ocr`) and legacy database/vector client drivers in `mcp/uv.lock`.

### Deployment Recommendations

- Run containers with `--read-only`, `--cap-drop=ALL`, `--security-opt no-new-privileges:true`, non-root user `nyaya` (`UID 1000`), and a disk-backed cache volume (`NYAYA_CACHE_DIR=/var/cache/nyaya` in Compose) so `tmpfs` never exhausts `mem_limit: 1g`.
- Deploy behind a TLS-terminating reverse proxy (Railway edge / Cloudflare / nginx) that enforces client header/body read timeouts, and match `NYAYA_TRUSTED_PROXY_HOPS` to your proxy chain depth (`0` if directly exposed). Direct `0.0.0.0` exposure additionally requires `NYAYA_ALLOW_DIRECT_EXPOSURE=1`; without a front proxy it is vulnerable to slowloris because uvicorn has no header-read timeout.
- Execute `nyaya-ingest` only in trusted CI or offline environments; verify `gate-pass.json` before publishing artifacts.
- Set `NYAYA_COMMERCIAL_SAFE_ONLY=1` for commercial deployments that must exclude `CC-BY-NC` datasets (`DDL 81M`, `ILDC`).
