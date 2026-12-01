# Nyaya Data & Corpus Licensing (`DATA_LICENSE.md`)

## 1. Dual Licensing Overview: Source Code vs. Corpus Bundle

| Component | Scope | License | Commercial Use |
|---|---|---|---|
| **Nyaya Source Code** | All code in `mcp/`, `web/`, and `chat/` | **Apache-2.0** (see [`LICENSE`](LICENSE)) | Permitted |
| **Hosted `nyaya-corpus` Bundle** | Default full pre-built corpus (includes DDL 81M & ILDC/IL-TUR) | **CC-BY-NC-SA-4.0** | **Non-commercial only** (due to ShareAlike + NonCommercial terms of `ddl_81m` and `ILDC`/`IL-TUR`) |
| **Commercial-Safe Corpus Subset** | Built or served with `NYAYA_COMMERCIAL_SAFE_ONLY=1` / `--commercial-safe-only` | **CC-BY-4.0** (with `CC0-1.0` & statutory `IN-S52-1-q` components) | Permitted |

All **Nyaya** software source code under `mcp/`, `web/`, and `chat/` is licensed under the **Apache License, Version 2.0** (`Apache-2.0`).

The hosted **`nyaya-corpus`** data bundle is distributed under **`CC-BY-NC-SA-4.0`** because it bundles the **Development Data Lab (`ddl_81m`)** district court dataset (`CC-BY-NC-SA-4.0`) and **ILDC / IL-TUR** Supreme Court research annotations (`CC-BY-NC-4.0` / `CC-BY-NC-SA-4.0`). Under the Creative Commons Attribution-NonCommercial-ShareAlike 4.0 license, the combined bundle inherits the `CC-BY-NC-SA-4.0` non-commercial and ShareAlike obligations.

---

## 2. Commercial Self-Hosting (`NYAYA_COMMERCIAL_SAFE_ONLY=1` / `--commercial-safe-only`)

Commercial operators can self-host Nyaya with a **commercial-safe (`CC-BY-4.0`)** corpus by excluding all `commercial_safe: false` datasets:

- **Runtime Enforcement:** Set `NYAYA_COMMERCIAL_SAFE_ONLY=1` (or pass `--commercial-safe-only` on the `nyaya-mcp` CLI, or `commercial_safe_only=true` per tool/REST request). This locks SQLite, LanceDB, DuckDB, MCP tools, and REST endpoints so non-commercial records (`ddl_81m`, `ildc`) are never returned and targeted lookups raise `commercial_license_blocked`.
- **Commercial-Safe Build:** Pass `--commercial-safe-only` during ingestion/export so `ddl_81m` and `ildc` are omitted from the generated artifacts entirely, yielding a `CC-BY-4.0` corpus bundle.

---

## 3. Complete Dataset License Inventory (`sources.lock.yaml`)

Every upstream dataset in [`mcp/nyaya/ingest/data/sources.lock.yaml`](mcp/nyaya/ingest/data/sources.lock.yaml) carries explicit SPDX provenance and `commercial_safe` flags:

| Source ID | Dataset / Portal | License (`SPDX`) | `commercial_safe` | Statutory / Attribution Basis |
|---|---|---|---|---|
| `dattam_sc_judgments` | Indian Supreme Court Judgments (Dattam Labs AWS Open Data) | `CC-BY-4.0` | `true` | Copyright Act 1957 s. 52(1)(q)(iv) + Dattam Labs CC-BY-4.0 |
| `dattam_hc_judgments` | Indian High Court Judgments (Dattam Labs AWS Open Data) | `CC-BY-4.0` | `true` | Copyright Act 1957 s. 52(1)(q)(iv) + Dattam Labs CC-BY-4.0 |
| `vaquill_open_india_law` | Vaquill-AI Open India Law Full Corpus Release (v2026.08.1) | `CC-BY-4.0` | `true` | Copyright Act 1957 s. 52(1)(q)(i)-(iv) + Vaquill AI CC-BY-4.0 |
| `vaquill_central_legislation` | India Code Central Acts (Vaquill Open India Law v2026.08.1) | `CC-BY-4.0` | `true` | Copyright Act 1957 s. 52(1)(q)(ii) + Vaquill AI CC-BY-4.0 |
| `vaquill_state_legislation` | 36 State & UT Legislation Packs (Vaquill Open India Law v2026.08.1) | `CC-BY-4.0` | `true` | Copyright Act 1957 s. 52(1)(q)(ii) + Vaquill AI CC-BY-4.0 |
| `vaquill_regulators` | 12 Indian Financial & Sectoral Regulators (Vaquill Open India Law v2026.08.1) | `CC-BY-4.0` | `true` | Copyright Act 1957 s. 52(1)(q)(i) + Vaquill AI CC-BY-4.0 |
| `vaquill_tribunals` | 15 Indian Appellate Tribunals & Quasi-Judicial Forums (Vaquill v2026.08.1) | `CC-BY-4.0` | `true` | Copyright Act 1957 s. 52(1)(q)(iv) + Vaquill AI CC-BY-4.0 |
| `prs_2026_delta` | PRS Legislative Research Central Acts & Criminal Sanhitas 2024–2026 Delta | `CC-BY-4.0` | `true` | Copyright Act 1957 s. 52(1)(q)(ii) + PRS CC-BY-4.0 |
| `legislative_constitution` | Constitution of India & Amendments 1–106 (Legislative Dept., MoLJ) | `CC0-1.0` | `true` | Copyright Act 1957 s. 52(1)(q)(ii) sovereign constitutional text |
| `indiacode_central_acts` | India Code Digital Repository of All Central Acts | `CC0-1.0` | `true` | Copyright Act 1957 s. 52(1)(q)(ii) official statutory text |
| `escr_judgments` | Supreme Court of India e-SCR Official Headnotes & Neutral Citations | `CC-BY-4.0` | `true` | Copyright Act 1957 s. 52(1)(q)(iv) official court report |
| `cad_debates` | Constituent Assembly Debates (Volumes I–XII, Lok Sabha Secretariat) | `CC0-1.0` | `true` | Copyright Act 1957 s. 28 & s. 52(1)(q)(i) |
| `justicehub_khoj` | Justice Hub KHOJ High Court Judges Directory | `CC-BY-4.0` | `true` | CC-BY-4.0 open judicial demographic directory |
| `ddl_81m` | Development Data Lab (DDL) Indian District Court Judicial Dataset (81M Cases, 2010–2018) | `CC-BY-NC-SA-4.0` | **`false`** | Academic non-commercial compilation (non-commercial + ShareAlike) |
| `ildc` | Indian Legal Documents Corpus (ILDC / IL-TUR) SC Research Annotations | `CC-BY-NC-4.0` (`ILDC`) / `CC-BY-NC-SA-4.0` (`IL-TUR`) | **`false`** | Academic non-commercial research annotations |
| `ncdrc_jagriti` | NCDRC & Consumer Commissions Orders Portal (e-Jagriti / Confonet) | `IN-S52-1-q` | `true` | Copyright Act 1957 s. 52(1)(q)(iv) official judicial orders |
| `nclat_orders` | National Company Law Appellate Tribunal (NCLAT) Official Orders | `IN-S52-1-q` | `true` | Copyright Act 1957 s. 52(1)(q)(iv) official appellate orders |
| `egazette_rules` | The Gazette of India (e-Gazette) Central Rules, Regulations & Notifications | `IN-S52-1-q` | `true` | Copyright Act 1957 s. 52(1)(q)(i)-(ii) official Gazette notifications |
| `sci_cause_lists` | Supreme Court of India Official Daily & Weekly Cause Lists | `CC0-1.0` | `true` | Copyright Act 1957 s. 52(1)(q)(iv) official court cause list schedules |
| `lecnet_citations` | LeCNet Indian Supreme Court Citation Graph (Zenodo) | `CC-BY-4.0` | `true` | Open academic citation graph benchmark (Harde et al., ACL JUST-NLP) |
| `india_public_courts` | India Public Courts Directory (HuggingFace) | `CC-BY-4.0` | `true` | Open Indian court complex directory metadata (`therajasekhar/india-public-courts`) |
| `opennyai_legal_nlp` | OpenNyAI Legal NER, Rhetorical Roles & Judgements NLP Datasets | `MIT` | `true` | OpenNyAI MIT/Apache-2.0 legal NLP datasets |
| `overthelex_decisions` | OverTheLex Indian Court Decisions (CC-BY-4.0 Compilation) | `CC-BY-4.0` | `true` | CC-BY-4.0 Indian court decisions compilation (`overthelex/indian-court-decisions`) |

---

## 4. Zero CAPTCHA Bypass & DPDP Act 2023 Exclusions

- **Zero CAPTCHA / Anti-Bot Bypass:** Nyaya **never** solves, automates, or bypasses CAPTCHAs, proof-of-work gates, or anti-bot protections. Portals that require CAPTCHA challenges for bulk/live queries (such as live eCourts district portals or CAPTCHA-walled tribunal portals without verified open mirrors) are marked `directory_only_upstream_captcha` in `courts_directory.yaml` and are not scraped. Live docket lookups require user-configured BYO endpoints or official public APIs.
- **DPDP Act 2023 & Statutory Privacy Exclusions:**
  - In alignment with the **Digital Personal Data Protection Act, 2023 (DPDP Act 2023)**, sensitive personal inference columns in `ddl_81m` (`predicted_religion`, `predicted_caste`, `judge_predicted_religion`, `judge_predicted_caste`, `defendant_religion`, `petitioner_religion`) are **permanently dropped at ingest time**.
  - Raw police FIR PDFs are **never** bulk-scraped or mirrored: `nyaya://directories/fir-portals` (`mcp/nyaya/ingest/data/fir_portals_directory.yaml`) provides a directory of official CCTNS citizen portals for all 36 Indian States/UTs per *Youth Bar Association of India v. Union of India*, (2016) 9 SCC 473, while `get_judgment` surfaces only court-cited `fir_references` metadata extracted from judicial orders.
  - Statutory non-publication and victim-identity protections are enforced via `check_publication_ban()` (`mcp/nyaya/sanitize.py`) and `nyaya-ingest verify-gate`, blocking sealed-cover, *in-camera*, and identity-protected orders under **IPC s. 228A / BNS s. 72**, **POCSO Act ss. 23 & 33(7)**, **Juvenile Justice Act s. 74**, and **HIV/AIDS Act s. 34**.
  - Commercial law-reporter headnotes and proprietary editorial digests (`SCC Online`, `Manupatra`, `AIR Headnote`) are excluded per *Eastern Book Company v. D.B. Modak*, (2008) 1 SCC 1.
