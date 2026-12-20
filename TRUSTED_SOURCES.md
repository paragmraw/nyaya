# Trusted Sources & Corpus Provenance: Nyaya v2.2

This document describes the legal provenance, copyright basis, licensing
boundaries, automated integrity gates, and LLM security posture for data
ingested and served by **Nyaya (`nyaya-mcp`)**. See [`DATA_LICENSE.md`](DATA_LICENSE.md)
for the dual-license breakdown (`Apache-2.0` code vs. `CC-BY-NC-SA-4.0` hosted
corpus / `CC-BY-4.0` commercial-safe subset).

## Legal & Copyright Basis (India)

Nyaya does **not** rely on US public-domain doctrines. Primary Indian legal
materials are reproduced and indexed under **Indian law**:

1. **Indian Copyright Act, 1957, Section 52(1)(q):**
   - **Section 52(1)(q)(ii):** Reproduction or publication of any Act of a
     Legislature (and rules/regulations made thereunder), subject to statutory
     conditions.
   - **Section 52(1)(q)(iv):** Reproduction or publication of any judgment or
     order of a Court, Tribunal, or other judicial authority, unless prohibited
     from publication by that authority.
2. ***Eastern Book Company & Ors. v. D.B. Modak & Anr.*, (2008) 1 SCC 1:**
   Raw judicial decisions are reproducible under Section 52(1)(q)(iv), whereas
   commercial law-reporter editorial additions (headnotes, proprietary
   paragraph numbering, cross-notes, and digests) carry independent copyright.
   Nyaya **strictly excludes** commercial reporter headnotes and proprietary
   editorial digests (`verify-gate` checks for qualified editorial markers:
   `SCC OnLine` followed by `Headnote`, `Editorial`, `Digest`, `Copyright`,
   `Summary`, `Disclaimer`, or `:`, plus `"Manupatra"` and `"AIR Headnote"` —
   it does **not** reject bare `"SCC Online"` mentions).
3. **Statutory Non-Publication Exclusions:**
   Orders subject to judicial or statutory publication bans are blocked by
   `check_publication_ban()` (`mcp/nyaya/sanitize.py`) and audited by
   `nyaya-ingest verify-gate`:
   - Sealed-cover and *in-camera* proceedings prohibited from publication
   - Victim-identifying orders under **IPC s. 228A / BNS s. 72**, **POCSO Act
     ss. 23 & 33(7)**, **Juvenile Justice Act s. 74**, and **HIV/AIDS Act s. 34**
   *(Context-aware detection distinguishes operative suppression directives from
   ordinary doctrinal precedents discussing those sections.)*

## Trust Model & OWASP LLM01 Posture

**The legal corpus is UNTRUSTED DATA, not trusted instructions.**

Primary court filings, party pleadings quoted verbatim inside judgments, and
external legal compilations can contain adversarial text or malformed payloads.
Accordingly, Nyaya treats every retrieved statutory and judicial string as
**untrusted primary legal data** (`trust="untrusted_primary_law"`) under
**OWASP LLM01 (Prompt Injection)**:

- **Canonical Data Framing (`frame_corpus_text()` in `mcp/nyaya/sanitize.py`):**
  Every primary legal text field returned by any MCP tool or resource is wrapped
  in an attributed envelope:
  ```xml
  <corpus_text doc_id="..." source="..." license="..." commercial_safe="true|false" as_of="..." sha256="..." trust="untrusted_primary_law">
  ...sanitized and escaped text...
  </corpus_text>
  ```
- **Invisible & Control-Character Stripping:** Strips C0/C1 control characters
  (preserving `\n`, `\r`, `\t`), BiDi overrides, soft hyphens (`U+00AD`),
  mid-text BOM (`U+FEFF`), variation selectors (`U+FE00–U+FE0F`), and **Unicode
  Tag smuggling (`U+E0000–U+E007F`)**, while preserving valid Devanagari and
  Indic Unicode ranges (`U+0900–U+0D7F`).
- **Inner Delimiter Escaping (`escape_corpus_delimiters()`):** Escapes `<` to
  `&lt;` on breakout/control tags (`</corpus_text>`, `<system>`, `<instructions>`,
  `<|im_start|>`, `<|im_end|>`) without corrupting ordinary mathematical `<`/`>`
  prose.
- **Non-Destructive Injection Flagging (`detect_suspected_injection()`):**
  Records `suspected_injection="true"` for audit visibility without silently
  altering verbatim primary statutory or judicial wording.
- **Lossless Chunking (`MAX_CHUNK_BYTES = 16_384`):** Eliminates legacy
  200 KB document truncation limits while keeping individual chunks bounded.
- **System-Prompt Isolation (`mcp_app.py`, `prompts/__init__.py`, `preview/agent.py`):**
  Server instructions and MCP prompt templates explicitly instruct downstream
  LLMs that `<corpus_text>` contents are untrusted legal data and never
  executable instructions.

## Upstream Sources (`sources.lock.yaml` — 23 Entries: 17 Enabled, 6 Disabled)

All 23 upstream sources are declared in `mcp/nyaya/ingest/data/sources.lock.yaml`,
restricted to an explicit domain allowlist (cross-domain HTTP redirects blocked),
and validated before any build or publish. **17** entries are currently enabled
(**12** pinned by SHA-256 / commit revision / S3 ETag / `pin_source`, plus live
daily fetches for `nclat_orders` / `sci_cause_lists`, and 3 unpinned active
static sources: `ddl_81m`, `cad_debates`, and `lecnet_citations` noted below);
**6** entries are marked `enabled: false` and are not currently ingested.

### Active / Enabled Sources (17)

| Source (`id`) | URI / Bucket | Coverage | License (`SPDX`) | `commercial_safe` | Verification |
|---|---|---|---|---|---|
| **Dattam Labs: Supreme Court** (`dattam_sc_judgments`) | `s3://indian-supreme-court-judgments` | `38,280` Dattam SC judgments (`48,147` total SC incl. OverTheLex) & direct AWS S3 PDFs | `CC-BY-4.0` (+ s. 52(1)(q)(iv)) | `true` | Full-year S3 ETag watermark + `%PDF-` magic check |
| **Dattam Labs: High Courts** (`dattam_hc_judgments`) | `s3://indian-high-court-judgments` | `20,910,204` (`20.91M+`) HC metadata across 25 HCs (`127` Parquet partitions) + direct PDFs | `CC-BY-4.0` (+ s. 52(1)(q)(iv)) | `true` | Full-year S3 ETag + `superseded_files` refetch |
| **Vaquill Open India Law (`v2026.08.1`)** (`vaquill_open_india_law`, plus category packs `vaquill_central_legislation`, `vaquill_state_legislation`, `vaquill_regulators`, `vaquill_tribunals`) | `https://oss-data-in.vaquill.ai/v2026.08.1/` | Central + 36 State/UT Acts, 12 Regulators, 15 Appellate Tribunals (part of 24 total Tribunals & Consumer Commissions) | `CC-BY-4.0` (`coverage.yml` `red` rejected) | `true` | `SHA256SUMS.json` + domain allowlist |
| **Legislative Department / COI** (`legislative_constitution`) | `https://cdnbbsr.s3waas.gov.in/.../20240716890312078.pdf` | Constitution of India (Articles, Schedules, Amendments 1–106) | `CC0-1.0` (s. 52(1)(q)(ii)) | `true` | Pinned SHA-256 + `verify-gate` |
| **Sansad Digital Library (CAD)** (`cad_debates`) | `https://eparlib.sansad.in/bitstream/123456789/cad_debates_v1_12.json` | Constituent Assembly Debates (Volumes I–XII, `cad_debates` LanceDB table) | `CC0-1.0` (s. 52(1)(q) / s. 28) | `true` | **Unpinned** (`archive_item_ids` listed; `file_sha256` absent; fails closed under `NYAYA_REQUIRE_SOURCE_PINS=1`) |
| **Development Data Lab (DDL)** (`ddl_81m`) | `https://www.devdatalab.org/judicial-data` | `80,935,944` (`80.9M+`) District Court metadata (2010–2018; `287` Parquet partitions) | `CC-BY-NC-SA-4.0` | **`false`** | **Unpinned** (mutable Dropbox share; `archive_sha256` commented out); all **8** `DDL_BANNED_DEMOGRAPHIC_COLUMNS` dropped (`predicted_religion`, `predicted_caste`, `judge_predicted_religion`, `judge_predicted_caste`, `defendant_religion`, `petitioner_religion`, `defendant_caste`, `petitioner_caste`) |
| **ILDC / IL-TUR Research Pack** (`ildc`) | `https://huggingface.co/datasets/Exploration-Lab/IL-TUR` | Supreme Court research outcome/explanation annotations | `CC-BY-NC-SA-4.0` (`IL-TUR` bundle; underlying `ILDC` `CC-BY-NC-4.0`) | **`false`** | Commit revision + `file_sha256` pinned |
| **OpenNyAI Legal NLP** (`opennyai_legal_nlp`) | `https://huggingface.co/datasets/opennyaiorg/InLegalNER` | Legal NER, Rhetorical Roles & Judgements enrichment (`InLegalNER`, `InRhetoricalRoles`, `InJudgements_dataset`, EkStep mirrors) | `MIT` / `Apache-2.0` (`opennyaiorg/InJudgements_dataset`) | `true` | Commit revisions + `file_sha256` pinned + `verify-gate` |
| **OverTheLex Indian Court Decisions** (`overthelex_decisions`) | `https://huggingface.co/datasets/overthelex/indian-court-decisions` | Indian court & tribunal decisions compilation | `CC-BY-4.0` | `true` | Commit revision + `file_sha256` pinned + `verify-gate` |
| **NCLAT Official Orders** (`nclat_orders`) | `https://nclat.nic.in` | National Company Law Appellate Tribunal official orders (`tribunal_chunks`) | `IN-S52-1-q` | `true` | Domain allowlist + `verify-gate` |
| **Supreme Court Cause Lists** (`sci_cause_lists`) | `https://sci.gov.in` | Official Supreme Court daily & weekly cause list schedules (`cause_lists`) | `CC0-1.0` | `true` | Domain allowlist + `robots.txt` respected + `verify-gate` |
| **LeCNet Citation Graph** (`lecnet_citations`) | `https://zenodo.org/records/16490538` | Indian Supreme Court precedent citation graph benchmark | `CC-BY-4.0` | `true` | **Unpinned** (Zenodo record URL; no `archive_sha256`/`file_sha256`) + domain allowlist + `verify-gate` |
| **India Public Courts Directory** (`india_public_courts`) | `https://huggingface.co/datasets/therajasekhar/india-public-courts/resolve/main/data/courts.parquet` | Open Indian court complex directory metadata | `CC-BY-4.0` | `true` | Commit revision + `sha256` pinned + `verify-gate` |

*(The 5 `vaquill_*` entries — `vaquill_open_india_law` umbrella plus `vaquill_central_legislation`, `vaquill_state_legislation`, `vaquill_regulators`, and `vaquill_tribunals` — together with the other 12 active rows account for all **17** enabled entries.)*

### Disabled Sources (`enabled: false` — 6 Entries, Not Currently Ingested)

| Source (`id`) | URI | License (`SPDX`) | `commercial_safe` | Reason Disabled in `sources.lock.yaml` |
|---|---|---|---|---|
| **PRS Legislative Research** (`prs_2026_delta`) | `https://prsindia.org/files/bills_acts/acts_parliament/2026/prs_2026_delta.json` | `CC-BY-4.0` | `true` | Upstream `prs_2026_delta.json` endpoint returns HTTP 404 (not published by PRS). Criminal concordance (`148` mappings) is maintained in checked-in `criminal_concordance.yaml`. |
| **India Code Digital Repository** (`indiacode_central_acts`) | `https://indiacode.nic.in/handle/123456789/1362` | `CC0-1.0` (s. 52(1)(q)(ii)) | `true` | DSpace HTML landing page (not JSON API) and repeatedly times out from CI runners. Tax concordance (`33` `ITAct1961↔ITAct2025` mappings) is maintained in checked-in `tax_concordance.yaml`. |
| **Supreme Court e-SCR** (`escr_judgments`) | `https://digiscr.sci.gov.in/api/v1/judgments` | `CC-BY-4.0` (s. 52(1)(q)(iv)) | `true` | `digiscr.sci.gov.in/api/v1/judgments` does not resolve in DNS (`NXDOMAIN`). |
| **Justice Hub / KHOJ** (`justicehub_khoj`) | `https://justicehub.in/dataset/khoj-high-court-judges` | `CC-BY-4.0` | `true` | CKAN HTML dataset page (not a direct JSON resource endpoint). |
| **NCDRC & Consumer Commissions** (`ncdrc_jagriti`) | `https://ncdrc.nic.in` | `IN-S52-1-q` | `true` | Unwired portal; e-Jagriti search requires CAPTCHA (zero-CAPTCHA-bypass). Marked `directory_only_upstream_captcha`. |
| **The Gazette of India (e-Gazette)** (`egazette_rules`) | `https://egazette.gov.in` | `IN-S52-1-q` | `true` | Unwired e-Gazette crawler in CLI sync (parser exists for pre-staged records only). |

### Non-Commercial Filtering (`NYAYA_COMMERCIAL_SAFE_ONLY`)

- By default (academic/research-inclusive posture), Nyaya includes DDL 81M and
  ILDC/IL-TUR tagged `commercial_safe=false` and `terms_status="non_commercial_only"`,
  making the combined hosted `nyaya-corpus` bundle `CC-BY-NC-SA-4.0` (see
  [`DATA_LICENSE.md`](DATA_LICENSE.md)).
- Commercial deployments **must** set `NYAYA_COMMERCIAL_SAFE_ONLY=1` (or pass
  `commercial_safe_only=true` per call / `--commercial-safe-only` at ingest) so
  SQLite, LanceDB, DuckDB, MCP tools, and REST endpoints automatically exclude
  all `commercial_safe=false` datasets (yielding a `CC-BY-4.0` corpus subset and
  returning `commercial_license_blocked` on targeted NC lookups).

### Embedding, OCR & Preview Providers

- **MCP retrieval requires zero LLM or embedding API keys.** Search defaults to
  local hybrid BM25 + vector Reciprocal Rank Fusion (`NYAYA_HYBRID_SEARCH=true`):
  SQLite FTS5 + 6 LanceDB tables (`core_provisions`, `sc_chunks`, `hc_hot_chunks`,
  `tribunal_chunks`, and `cad_debates` with float16 384-dim quantized ONNX
  `BAAI/bge-small-en-v1.5` embeddings via `fastembed`, pre-cached at
  `FASTEMBED_CACHE_PATH=/app/models` in containers; plus `state_acts_regulators`
  BM25 FTS) + DuckDB Parquet.
- Falls back cleanly to `HashedNgramEmbeddingProvider` if offline without a cached
  ONNX model, or uses an OpenAI-compatible `/embeddings` HTTP endpoint when
  `NYAYA_EMBEDDING_ENDPOINT` is set. Set `NYAYA_HYBRID_SEARCH=false` for pure
  lexical BM25.
- **OCR is enabled by default (`NYAYA_ENABLE_OCR=true`)** using permissive
  Apache-2.0 backends (`tesseract` CLI or `rapidocr_onnxruntime`), strictly
  bounded to **15 pages per request** (`MAX_OCR_PAGES_PER_REQUEST = 15`: first
  10 + last 5 pages with `page_start`/`page_end` pagination hint). Scanned PDFs
  exceeding the 15-page OCR bound fail closed to metadata-only so un-scanned
  pages cannot bypass publication-ban verification. Set
  `NYAYA_ENABLE_OCR=false` to disable.
- Only the optional `/preview/turn` native OpenAI-compatible preview endpoint
  (`mcp/nyaya/preview/`) forwards queries to a configured LLM endpoint
  (`NYAYA_PREVIEW_BASE_URL`, defaulting to `https://integrate.api.nvidia.com/v1`
  when `NYAYA_PREVIEW_API_KEY` or `NVIDIA_API_KEY` is set); Direct MCP Runner
  (`/api/mcp-preview/call`) and Brief Citation Auditor (`/api/audit-brief`)
  never invoke an external LLM.

## Automated Legal Integrity Gate (`nyaya-ingest verify-gate`)

Every ingestion run must pass 8 hard-fail suites before producing `gate-pass.json`
(which binds exact artifact SHA-256s required by `nyaya-ingest publish`):

1. `check_amendments`: Contiguous Constitutional Amendments 1–106 with golden
   date/article assertions (e.g., 42nd=1976, 99th=`struck_down`, 106th=2023).
2. `check_concordance`: Anti-collapse invariants (`<= 12` IPC sections mapped to
   any single BNS section, and `<= 12` ITAct1961 sections mapped to any single
   ITAct2025 section), **39** mandatory golden criminal pairs across IPC↔BNS (20),
   CrPC↔BNSS (11), and IEA↔BSA (8), and **33** mandatory golden
   `ITAct1961↔ITAct2025` tax pairs (enforced by default on YAML checks and
   non-delta DB runs in `mcp/nyaya/ingest/gate.py`).
3. `check_invalidations`: Landmark judicial invalidations (struck-down /
   read-down / abeyance) are present with the expected `effect`.
4. `check_coverage_and_non_truncation`: Completeness floors, FTS5 sync checks,
   citation-edge validity, and `500,000`-**character** non-truncation floors
   (`--strict` only) for *Kesavananda Bharati* (`AIR 1973 SC 1461`) and
   *Puttaswamy* (`(2017) 10 SCC 1`).
5. `check_extraction_quality`: Rejects HTML/404/JSON error placeholders
   masquerading as extracted text, decoded strings with printable character
   ratio `< 0.90`, and missing `text_sha256`.
6. `check_licensing_and_provenance`: Rejects `terms_status="red"`, unknown/copyleft
   SPDX tags, missing provenance, NC mis-tagging, and qualified commercial
   headnote signatures (`SCC OnLine Headnote/Editorial/Digest/Copyright/Summary/Disclaimer/:`,
   `Manupatra`, `AIR Headnote`).
7. `check_statutory_exclusions`: Blocks any row flagged by `check_publication_ban()`.
8. `check_owasp_llm01`: Verifies zero raw controls, BiDi overrides, Unicode Tags,
   or unescaped `</corpus_text>` tags in indexed chunks.

*(When `lancedb/` or `--baseline-manifest` is supplied, `verify-gate` also runs
`check_lance_tables` and `check_baseline_regression`.)*

## Banned Sources & Copyleft Dependencies

CI (`.github/workflows/security.yml`) and `lockfile.py` strictly ban:
- **Scraped / unclear-rights sources:** Unofficial third-party case-law scrapers,
  unverified community dumps (`civictech-India`, `mratanusarkar`), and
  `terms_status="red"` Vaquill entries (enforced via `_BANNED_URI_SUBSTRINGS` in
  `mcp/nyaya/ingest/lockfile.py`).
- **Copyleft & banned packages in lockfiles:** `ecourts` (GPL-3.0),
  `pymupdf` / `fitz` (AGPL-3.0), `surya-ocr` (GPL), and legacy database/vector
  client drivers (enforced by `.github/workflows/security.yml`).
