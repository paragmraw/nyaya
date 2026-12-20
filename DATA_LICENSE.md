# Nyaya Data & Corpus Licensing (`DATA_LICENSE.md`)

## 1. Dual Licensing Overview: Source Code vs. Corpus Bundle

| Component | Scope | License | Commercial Use |
|---|---|---|---|
| **Nyaya Source Code** | All code in `mcp/` and `web/` | **Apache-2.0** (see [`LICENSE`](LICENSE)) | Permitted |
| **Hosted `nyaya-corpus` Bundle** | Default full pre-built corpus (includes DDL 81M & ILDC/IL-TUR) | **CC-BY-NC-SA-4.0** | **Non-commercial only** (due to ShareAlike + NonCommercial terms of `ddl_81m` and `ILDC`/`IL-TUR`) |
| **Commercial-Safe Corpus Subset** | Built or served with `NYAYA_COMMERCIAL_SAFE_ONLY=1` / `--commercial-safe-only` | **CC-BY-4.0** (with `CC0-1.0` & statutory `IN-S52-1-q` components) | Permitted |

All **Nyaya** software source code under `mcp/` and `web/` is licensed under the **Apache License, Version 2.0** (`Apache-2.0`).

The hosted **`nyaya-corpus`** data bundle is distributed under **`CC-BY-NC-SA-4.0`** because it bundles the **Development Data Lab (`ddl_81m`)** district court dataset (`CC-BY-NC-SA-4.0`) and **ILDC / IL-TUR** Supreme Court research annotations (`CC-BY-NC-SA-4.0` for the `IL-TUR` bundle; underlying `ILDC` annotations `CC-BY-NC-4.0`). Under the Creative Commons Attribution-NonCommercial-ShareAlike 4.0 license, the combined bundle inherits the `CC-BY-NC-SA-4.0` non-commercial and ShareAlike obligations.

---

## 2. Commercial Self-Hosting (`NYAYA_COMMERCIAL_SAFE_ONLY=1` / `--commercial-safe-only`)

Commercial operators can self-host Nyaya with a **commercial-safe (`CC-BY-4.0`)** corpus by excluding all `commercial_safe: false` datasets:

- **Runtime Enforcement:** Set `NYAYA_COMMERCIAL_SAFE_ONLY=1` (or pass `--commercial-safe-only` on the `nyaya-mcp` CLI, or `commercial_safe_only=true` per tool/REST request). This locks SQLite, LanceDB, DuckDB, MCP tools, and REST endpoints so non-commercial records (`ddl_81m`, `ildc`) are never returned and targeted lookups raise `commercial_license_blocked`.
- **Commercial-Safe Build:** Pass `--commercial-safe-only` during ingestion/export so `ddl_81m` and `ildc` are omitted from the generated artifacts entirely, yielding a `CC-BY-4.0` corpus bundle.

---

## 3. Complete Dataset License Inventory (`sources.lock.yaml`)

Every upstream dataset in [`mcp/nyaya/ingest/data/sources.lock.yaml`](mcp/nyaya/ingest/data/sources.lock.yaml) (23 entries total: **17 enabled**, **6 disabled**) carries explicit SPDX provenance and `commercial_safe` flags:

### Active / Enabled Sources (17)

| Source ID | Dataset / Portal | License (`SPDX`) | `commercial_safe` | Pinning / Status | Statutory / Attribution Basis |
|---|---|---|---|---|---|
| `dattam_sc_judgments` | Indian Supreme Court Judgments (Dattam Labs AWS Open Data) | `CC-BY-4.0` | `true` | S3 ETag watermark | Copyright Act 1957 s. 52(1)(q)(iv) + Dattam Labs CC-BY-4.0 |
| `dattam_hc_judgments` | Indian High Court Judgments (Dattam Labs AWS Open Data) | `CC-BY-4.0` | `true` | S3 ETag watermark | Copyright Act 1957 s. 52(1)(q)(iv) + Dattam Labs CC-BY-4.0 |
| `vaquill_open_india_law` | Vaquill-AI Open India Law Full Corpus Release (v2026.08.1) | `CC-BY-4.0` | `true` | `file_sha256` (`SHA256SUMS.json`) | Copyright Act 1957 s. 52(1)(q)(i)-(iv) + Vaquill AI CC-BY-4.0 |
| `vaquill_central_legislation` | India Code Central Acts (Vaquill Open India Law v2026.08.1) | `CC-BY-4.0` | `true` | `sha256` (`SHA256SUMS.json`) | Copyright Act 1957 s. 52(1)(q)(ii) + Vaquill AI CC-BY-4.0 |
| `vaquill_state_legislation` | 36 State & UT Legislation Packs (Vaquill Open India Law v2026.08.1) | `CC-BY-4.0` | `true` | `pin_source: vaquill_open_india_law` | Copyright Act 1957 s. 52(1)(q)(ii) + Vaquill AI CC-BY-4.0 |
| `vaquill_regulators` | 12 Indian Financial & Sectoral Regulators (Vaquill Open India Law v2026.08.1) | `CC-BY-4.0` | `true` | `pin_source: vaquill_open_india_law` | Copyright Act 1957 s. 52(1)(q)(i) + Vaquill AI CC-BY-4.0 |
| `vaquill_tribunals` | 15 Indian Appellate Tribunals & Quasi-Judicial Forums (Vaquill v2026.08.1) | `CC-BY-4.0` | `true` | `pin_source: vaquill_open_india_law` | Copyright Act 1957 s. 52(1)(q)(iv) + Vaquill AI CC-BY-4.0 |
| `legislative_constitution` | Constitution of India & Amendments 1–106 (Legislative Dept., MoLJ) | `CC0-1.0` | `true` | `sha256` pinned | Copyright Act 1957 s. 52(1)(q)(ii) sovereign constitutional text |
| `cad_debates` | Constituent Assembly Debates (Volumes I–XII, Lok Sabha Secretariat) | `CC0-1.0` | `true` | **Unpinned** (`archive_item_ids` listed; `file_sha256` absent) | Copyright Act 1957 s. 28 & s. 52(1)(q)(i) |
| `ddl_81m` | Development Data Lab (DDL) Indian District Court Judicial Dataset (81M Cases, 2010–2018) | `CC-BY-NC-SA-4.0` | **`false`** | **Unpinned** (mutable Dropbox share; `archive_sha256` commented out) | Academic non-commercial compilation (non-commercial + ShareAlike) |
| `ildc` | Indian Legal Documents Corpus (ILDC / IL-TUR) SC Research Annotations | `CC-BY-NC-SA-4.0` (`IL-TUR` bundle; underlying `ILDC` annotations `CC-BY-NC-4.0`) | **`false`** | Commit revision + `file_sha256` pinned | Academic non-commercial research annotations |
| `opennyai_legal_nlp` | OpenNyAI Legal NER, Rhetorical Roles & Judgements NLP Datasets | `MIT` (`InLegalNER`, `InRhetoricalRoles`, EkStep mirrors) / `Apache-2.0` (`opennyaiorg/InJudgements_dataset`) | `true` | Commit revisions + `file_sha256` pinned | OpenNyAI MIT / Apache-2.0 legal NLP datasets |
| `overthelex_decisions` | OverTheLex Indian Court Decisions (CC-BY-4.0 Compilation) | `CC-BY-4.0` | `true` | Commit revision + `file_sha256` pinned | CC-BY-4.0 Indian court decisions compilation (`overthelex/indian-court-decisions`) |
| `nclat_orders` | National Company Law Appellate Tribunal (NCLAT) Official Orders | `IN-S52-1-q` | `true` | Live daily PDF fetch (allowlisted) | Copyright Act 1957 s. 52(1)(q)(iv) official appellate orders |
| `sci_cause_lists` | Supreme Court of India Official Daily & Weekly Cause Lists | `CC0-1.0` | `true` | Live daily fetch (allowlisted; `robots.txt` respected) | Copyright Act 1957 s. 52(1)(q)(iv) official court cause list schedules |
| `lecnet_citations` | LeCNet Indian Supreme Court Citation Graph (Zenodo) | `CC-BY-4.0` | `true` | **Unpinned** (Zenodo record URL `16490538`; no `archive_sha256`/`file_sha256`) | Open academic citation graph benchmark (Harde et al., ACL JUST-NLP) |
| `india_public_courts` | India Public Courts Directory (HuggingFace) | `CC-BY-4.0` | `true` | Commit revision + `sha256` pinned | Open Indian court complex directory metadata (`therajasekhar/india-public-courts`) |

> **Unpinned sources note:** Three active static sources lack digest pins in `sources.lock.yaml`: `ddl_81m` (mutable Dropbox share; `archive_sha256` commented out), `cad_debates` (Archive.org `archive_item_ids` listed; `file_sha256` absent), and `lecnet_citations` (Zenodo record URL; no `archive_sha256`/`file_sha256`). Under `NYAYA_REQUIRE_SOURCE_PINS=1`, unpinned fetches fail closed.

### Disabled Sources (`enabled: false` — 6 Entries, Not Currently Ingested)

The following 6 entries remain declared in `sources.lock.yaml` with `enabled: false` for provenance transparency and future integration, and are **not** currently fetched by the active ingestion pipeline:

| Source ID | Dataset / Portal | License (`SPDX`) | `commercial_safe` | Reason Disabled in `sources.lock.yaml` |
|---|---|---|---|---|
| `prs_2026_delta` | PRS Legislative Research Central Acts & Criminal Sanhitas 2024–2026 Delta | `CC-BY-4.0` | `true` | Upstream `prs_2026_delta.json` endpoint returns HTTP 404 (not published by PRS). |
| `indiacode_central_acts` | India Code Digital Repository of All Central Acts | `CC0-1.0` | `true` | DSpace HTML landing page (not a JSON API) and repeatedly times out from CI runners. |
| `escr_judgments` | Supreme Court of India e-SCR Official Headnotes & Neutral Citations | `CC-BY-4.0` | `true` | `digiscr.sci.gov.in/api/v1/judgments` does not resolve in DNS (`NXDOMAIN`). |
| `justicehub_khoj` | Justice Hub KHOJ High Court Judges Directory | `CC-BY-4.0` | `true` | CKAN HTML dataset page (not a direct JSON resource endpoint). |
| `ncdrc_jagriti` | NCDRC & Consumer Commissions Orders Portal (e-Jagriti / Confonet) | `IN-S52-1-q` | `true` | Unwired portal; e-Jagriti search requires CAPTCHA (zero-CAPTCHA-bypass). |
| `egazette_rules` | The Gazette of India (e-Gazette) Central Rules, Regulations & Notifications | `IN-S52-1-q` | `true` | Unwired e-Gazette crawler in CLI sync (parser exists for pre-staged records only). |

---

## 4. Zero CAPTCHA Bypass & DPDP Act 2023 Exclusions

- **Zero CAPTCHA / Anti-Bot Bypass:** Nyaya **never** solves, automates, or bypasses CAPTCHAs, proof-of-work gates, or anti-bot protections. Portals that require CAPTCHA challenges for bulk/live queries (such as live eCourts district portals or CAPTCHA-walled tribunal portals without verified open mirrors) are marked `directory_only_upstream_captcha` in `courts_directory.yaml` and are not scraped. Live docket lookups require user-configured BYO endpoints or official public APIs.
- **DPDP Act 2023 & Statutory Privacy Exclusions:**
  - In alignment with the **Digital Personal Data Protection Act, 2023 (DPDP Act 2023)**, all **8** sensitive personal inference/demographic columns in `ddl_81m` (`DDL_BANNED_DEMOGRAPHIC_COLUMNS`: `predicted_religion`, `predicted_caste`, `judge_predicted_religion`, `judge_predicted_caste`, `defendant_religion`, `petitioner_religion`, `defendant_caste`, `petitioner_caste`) are **permanently dropped at ingest time**.
  - Raw police FIR PDFs are **never** bulk-scraped or mirrored: `nyaya://directories/fir-portals` (`mcp/nyaya/ingest/data/fir_portals_directory.yaml`) provides a directory of official CCTNS citizen portals for all 36 Indian States/UTs per *Youth Bar Association of India v. Union of India*, (2016) 9 SCC 473, while `get_judgment` surfaces only court-cited `fir_references` metadata extracted from judicial orders.
  - Statutory non-publication and victim-identity protections are enforced via `check_publication_ban()` (`mcp/nyaya/sanitize.py`) and `nyaya-ingest verify-gate`, blocking sealed-cover, *in-camera*, and identity-protected orders under **IPC s. 228A / BNS s. 72**, **POCSO Act ss. 23 & 33(7)**, **Juvenile Justice Act s. 74**, and **HIV/AIDS Act s. 34**.
  - Commercial law-reporter headnotes and proprietary editorial digests (`SCC OnLine` headnote/editorial/digest/copyright/summary/disclaimer markers, `Manupatra`, `AIR Headnote`) are excluded per *Eastern Book Company v. D.B. Modak*, (2008) 1 SCC 1.
