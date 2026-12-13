# Nyaya MCP — Non-Commercial Coverage Gap Closure Plan

> **Date:** 2026-11-28 IST  
> **Baseline:** `nyaya` `v2.1.0` (`https://nyaya.parag.tech`, `corpus-v2026.11.27-v21`)  
> **Product Posture:** Non-commercial project (`$0` data licensing target; permissive + non-commercial academic datasets unlocked, strict zero-CAPTCHA-bypass and DPDP/PII safety maintained)

---

## 1. Context & Baseline (As of 2026-11-28)

Live verification on **2026-11-28** against `https://nyaya.parag.tech` (`v2.1.0` / `corpus-v2026.11.27-v21`) and all four competing Indian legal MCP servers established the following 16-dimension live scorecard:

| Server | Version (Checked 2026-11-28) | Pricing / Access | Live Score (`/16`) | Coverage `%` |
|---|---|---|---:|---:|
| **`mcp.ecourtsindia.com`** | `v4.55` | Closed SaaS, OAuth / Paid Wallet (`₹0.05`–`₹99`) | **11.5 / 16** | **71.9%** |
| **`nyaya` MCP (`v2.1.0` Live)** | `v2.1.0` (`corpus-v2026.11.27-v21`) | Open-source code (Apache-2.0), Free, Keyless | **11.0 / 16** | **68.8%** |
| `Vaquill MCP (India)` | `v0.7.1` (`in-mcp.vaquill.ai`) | MIT wrapper + Proprietary Paid API + OAuth 2.1 | `8.5 / 16` | `53.1%` |
| `pipeworx-io/india-law` | `v0.1.0` (`gateway.pipeworx.io`) | Keyless `50`/day; Closed CF Gateway | `5.5 / 16` | `34.4%` |
| `webxlr8/indiankanoon-mcp` | `v1.2.0` (`fbebb59`) | OSS wrapper + Paid BYO IK Token | `5.0 / 16` | `31.3%` |

*(With opt-in/BYO modules enabled — `live_docket`, `hybrid.py`, `ocr.py` — `nyaya` `v2.1.0` reaches `12.5 / 16`, but those remain disabled or `0`-row in default production.)*

### Remaining Live Production Gaps (`5.0` Points of Headroom)

1. **Gap 1 — District Courts & Police FIRs (`0` live rows):** Upstream `ddl_81m` is unpopulated due to URL/checksum failure; `district_court_records = 0`; no police FIR lookup/index (`ecourtsindia` claims `35 Cr+` District/Taluka + HC cases and `60L+` FIRs across 25 States/UTs).
2. **Gap 2 — Live Cause Lists & CNR Refresh (`0` local rows):** `get_cause_list` has `0` ingested local rows (`sci_cause_lists = 0`) and `live=True` requires configuring BYO `NYAYA_LIVE_DOCKET_URL` / `NYAYA_LIVE_DOCKET_API_KEY` (`ecourtsindia` serves `8,000+` daily cause lists / `12M+` entries).
3. **Gap 3 — Hybrid Semantic Search Disabled by Default:** Production runs `retrieval_mode="lexical_metadata_graph"` with `NYAYA_HYBRID_SEARCH=false` and `0` dense vectors pre-indexed in the hosted bucket (`Vaquill` runs hybrid semantic + keyword by default).
4. **Gap 4 — Scanned Pre-2010 PDF OCR Disabled by Default:** `NYAYA_ENABLE_OCR=false`, so scanned pre-2010 PDFs return `scanned_image_only` out-of-the-box (`ecourtsindia` ships OCR Markdown + 4-block AI summaries).
5. **Gap 5 — Partial Tribunals, Small Precedent Graph, Missing CAD & Unlisted Distribution:**
   - **5a. Tribunals:** Only `14` of `24` directory forums are populated (`813,168` orders); `NCDRC = 0`, `NCLAT = 0`, `AFT`, `DRAT`, etc. missing.
   - **5b. Precedent Graph:** Only `644` `citation_edges` populated (vs. Indian Kanoon's full `cites`/`citedby` graph).
   - **5c. Constituent Assembly Debates (`CAD`):** `cad_debates = 0` live.
   - **5d. Distribution:** `nyaya-mcp` returns `404` on PyPI and `0` matches on the Official MCP Registry despite `.github/workflows/release-pypi.yml` and `server.json` existing in-repo.

---

## 2. Where `mcp.ecourtsindia.com` (`v4.55`) Sources Its Data

`ecourtsindia.com` is an **independent commercial aggregator** (not affiliated with NIC or `ecourts.gov.in`). It runs continuous scrapers, Apache Solr indexing, and OCR/AI pipelines funded by metered API credits (`₹0.05`–`₹99`/call; `~₹1`–`₹5` per FIR PDF):

| Capability in `ecourtsindia` | Underlying Government Source | Public Bulk API? | Why `ecourtsindia` Charges |
|---|---|---|---|
| **35 Cr+ District/Taluka & 25 HC Cases** | NIC eCourts (`services.ecourts.gov.in`, `hcservices.ecourts.gov.in`, `njdg.ecourts.gov.in`) | **No** (CAPTCHA + session-gated) | Crawler/proxy fleet + Solr index + live portal refresh |
| **8,000+ Daily Cause Lists (`12M+` entries)** | eCourts Cause List modules + individual HC/SC portals | **No** (eCourts HC/District modules are CAPTCHA-gated; SCI & select HCs publish direct PDFs) | Daily multi-court scraping & PDF parsing |
| **60L+ Police FIRs (25 States/UTs)** | State Police **CCTNS Citizen Portals** (`digitalpolicecitizenservices.gov.in`, `citizen.mahapolice.gov.in`, `uppolice.gov.in`, `delhipolice.gov.in`, etc.), uploaded within 24h under *Youth Bar Association of India v. Union of India* (2016) 9 SCC 473 | **No** (ICJS APIs are law-enforcement only; state citizen portals vary with CAPTCHAs/rate limits) | 25 state-specific scrapers + PDF archival + PII/compliance handling |
| **18 Tribunals (incl. `NCLAT`, `JAGRITI` Consumer)** | Individual NIC/Ministry portals (`e-jagriti.gov.in` replacing `confonet.nic.in`, `nclat.nic.in` / `efiling.nclat.gov.in`, `nclt.gov.in`, `itat.gov.in`, `greentribunal.gov.in`, etc.) | **No** (`e-jagriti` and `efiling.nclat` search forms are WAF/CAPTCHA-gated) | Per-tribunal crawlers + OCR + AI order summaries |

---

## 3. Free & Non-Commercial Sourcing Analysis (Gaps 1, 2, and 5)

Because `nyaya` is a **non-commercial product**, academic and non-commercial research datasets (`CC BY-NC-SA 4.0`, `CC BY-NC 4.0`, institutional benchmarks) are eligible alongside public-domain government sources and `CC BY 4.0` / `Apache-2.0` / `MIT` corpora.

### A. Unlocked Free Sources (Non-Commercial + Permissive)

| Gap | Free Source | License / Terms | Coverage & Role |
|---|---|---|---|
| **Gap 1: District Courts (`81M` records)** | **Development Data Lab (DDL) Judicial Data** (`devdatalab.org/judicial-data`, `devdatalab/paper-justice`) + **Harvard Dataverse** lower-judiciary replication packages | `CC BY-NC-SA 4.0` | **81,000,000** District/Lower Court case metadata records (2010–2018): filing/registration/hearing/decision dates, acts/sections, judge matching, dispositions. |
| **Gap 1: District Directory & Case Mappings** | HuggingFace **`therajasekhar/india-public-courts`** (Parquet), **DAKSH** (`dakshindia.org` civil/criminal case-type & stage CSVs), **CivicDataLab / Justice Hub** (`civicdatalab.in`) | Open / Attribution | Comprehensive District Court complex codes, case-type/stage normalization, and CNR (`services.ecourts.gov.in`) deep-linking. |
| **Gap 1: FIR Linkage & Portal Routing** | Existing **`20.7M` HC + `38.3k` SC** judgment corpus + static 36-State/UT **CCTNS FIR Citizen Portal Directory** | Public legal text (`s. 52(1)(q)`) | Extracts court-cited `fir_number` + `police_station` + `year` from bail/quashing (`482 CrPC` / `528 BNSS`) orders + routes direct state FIR lookups without scraping raw citizen FIR PDFs. |
| **Gap 2: Daily Cause Lists (CAPTCHA-Free)** | - **Supreme Court of India:** `www.sci.gov.in/cause-list/` (Daily, Supplementary, Weekly, Chamber, Registrar PDFs)<br>- **Delhi HC:** `delhihighcourt.nic.in/web/pdf-cause-list`<br>- **Bombay HC (5 benches):** `bombayhighcourt.gov.in/causelist.php` (Bombay, Nagpur, Aurangabad, Goa, Kolhapur)<br>- **Karnataka HC (3 benches):** `judiciary.karnataka.gov.in`<br>- **Tribunals:** `nclat.nic.in`, `nclt.gov.in`, `greentribunal.gov.in`, `itat.gov.in` | Public Government Records (CAPTCHA-free official portals) | Daily automated PDF fetch + parse via `pypdfium2` into local/bucket `cause_lists` (`source="local"`). Keeps `NYAYA_LIVE_DOCKET_URL` as optional BYO connector for CAPTCHA-walled courts. |
| **Gap 5a: Missing Tribunals & Academic Enrichment** | - **`overthelex/indian-court-decisions`** (HuggingFace)<br>- **`vaquill/open-india-law`** (HuggingFace)<br>- **`NyayaAnumana`** (`L-NLProc` / `ShubhamKumarNigam/NyayaAnumana-and-INLegalLlama`)<br>- **`ILDC`** (`Exploration-Lab/IL-TUR`, `Exploration-Lab/CJPE`)<br>- **`OpenNyAI`** (`opennyaiorg`: `InLegalNER`, `InJudgements`)<br>- Static order PDFs harvested from CAPTCHA-free daily listings (`efiling.nclat.gov.in/upload/...`) | `CC BY 4.0` / `Apache-2.0` / `MIT` / **`CC BY-NC 4.0`** (`ILDC`) | Backfills `NCLAT`, `AFT`, `DRAT`, and any cleanly mirrored Consumer/`NCDRC` splits; replaces broken `ildc` (`401`) feed and adds NER/judgment enrichment. |
| **Gap 5b: Precedent Citation Graph (`150k–300k+` edges)** | - **Zenodo `LeCNet`** (`26,308` SC nodes / `67,108` citation edges)<br>- Offline batch extraction over **`s3://indian-supreme-court-judgments`** (`38,292` PDFs) & **`s3://indian-high-court-judgments`** (`200k` hot subset) using `--no-sign-request` | Open Academic Benchmark / Derived factual citation metadata | Instant bootstrap from `644` → `67k+` edges (`LeCNet`), scaled to **`150k–300k+`** SC→SC and SC→Statute edges via `citations.py` + `pypdfium2` offline extraction. |
| **Gap 5c: Constituent Assembly Debates (`CAD`)** | Official 12-volume **Lok Sabha Secretariat / Parliament Digital Library** (`sansad.in` / `eparlib.nic.in`) & **Archive.org** official transcripts (167 sittings, Dec 1946 – Jan 1950); optional non-commercial cross-check against CLPR article taxonomy (`constitutionofindia.net`, respecting `robots.txt` & attribution) | Public Domain Government Proceedings (`s. 17(d)` & `s. 52(1)(q)`) | Populates `cad_debates` in LanceDB (`0` → full 12 volumes, speaker- & article-indexed). |
| **Gap 5d: Package & Registry Distribution** | Existing `.github/workflows/release-pypi.yml` & `server.json` | `$0` (PyPI OIDC + `registry.modelcontextprotocol.io`) | Closes PyPI (`404`) and Official MCP Registry (`0` matches). |

### B. Explicit Exclusions (Even as a Non-Commercial Project)

1. **No CAPTCHA Bypassing:** Do **not** automate solving or bypassing CAPTCHAs/WAFs on NIC `services.ecourts.gov.in`, `hcservices.ecourts.gov.in`, `e-jagriti.gov.in`, or state police CCTNS portals.
2. **No Bulk Police FIR PDF Scraping:** Raw FIR PDFs contain complainant/accused personal data subject to **DPDP Act 2023** obligations and *Youth Bar Association* sensitive-offence exclusions (POCSO, sexual offences, insurgency). Provide court-linked FIR extraction from judicial orders + state CCTNS portal directory + BYO docket connector instead.
3. **Exclude Commercial/Proprietary Enrichment Datasets:** Do **not** ingest `LH2-data-labs/indian-legal-records` (verified commercial/proprietary AI enrichment licensing, not free open/NC data).

---

## 4. Prerequisite — Separate Code License vs. Non-Commercial Corpus License

Before enabling `CC BY-NC-SA 4.0` (`ddl_81m`) and `CC BY-NC 4.0` (`ILDC`, `OpenNyAI` NC subsets) in the production corpus:

1. **Keep Code Apache-2.0:** Retain Apache-2.0 for all `nyaya` source code (`mcp/`, `web/`, `chat/`).
2. **Add `DATA_LICENSE.md`:** Document source-by-source licenses and mark the hosted `nyaya-corpus` bundle as **Non-Commercial / Attribution-ShareAlike (`CC BY-NC-SA 4.0`)** due to inclusion of `ddl_81m` and `ILDC`.
3. **Update `corpus_status` & CI Hygiene:** Surface per-dataset license strings cleanly in `/api/corpus-status` and `corpus_status`, and update `.github/workflows` `license-hygiene` to allow declared NC datasets while keeping a `--commercial-safe-only` ingest CLI flag for commercial self-hosters.

---

## 5. Phased Implementation Plan (All 5 Gaps)

### Phase 1 — Core Coverage Surge (`11.0 → 13.0 / 16` | `81.3%`)

*Goal: Overtake closed-source `mcp.ecourtsindia.com` (`11.5 / 16`) using zero-cost licensing and public/NC datasets.*

1. **Step 1.1 — License Hygiene, PyPI Release & Official MCP Registry (`~1 hour`, Gap 5d)**
   - Add `DATA_LICENSE.md`, update `license-hygiene` CI rules for non-commercial corpus splits, and preserve `--commercial-safe-only`.
   - Configure PyPI Trusted Publishing (OIDC) for `nyaya-mcp`, run `.github/workflows/release-pypi.yml` for `v2.1.0` (or `v2.2.0`), and submit `server.json` via `mcp-publisher` to `registry.modelcontextprotocol.io`.
   - **Verify:** `pip index versions nyaya-mcp` resolves; Official MCP Registry search returns `nyaya`.

2. **Step 1.2 — Ingest DDL `81M` District Courts & Court-Linked FIR Metadata (Gap 1, `1–2 days`)**
   - Fix `ddl_81m` fetcher URL/checksum against `devdatalab.org/judicial-data` (and pull `therajasekhar/india-public-courts` + DAKSH case-type/stage mappings for district court metadata).
   - Compact `ddl_81m` into partition-pruned `district_court/*.parquet` (`year=2010..2018`, `state_code`) uploaded to Railway Bucket `nyaya-corpus` and queried via DuckDB.
   - Add 16-char CNR parser + `services.ecourts.gov.in` deep-link helper, extract `fir_number` + `police_station` + `year` from existing HC/SC orders where cited, and expose a static 36-State/UT CCTNS portal directory resource (`nyaya://directories/fir-portals`).
   - **Verify:** `corpus_status` reports `district_court_records > 80,000,000` (with `2010–2018` provenance); `judgment_analytics(dataset="district_court", group_by="year")` and `search_judgments(court_tier="district")` return live results; `nyaya://directories/fir-portals` lists all 36 States/UTs.

3. **Step 1.3 — Build `150k–300k+`-Edge Precedent Citation Graph (Gap 5b, `1–2 days`)**
   - Ingest Zenodo **`LeCNet`** (`26,308` SC nodes / `67,108` edges) as the curated SC baseline.
   - Add an offline CLI stage (`nyaya-ingest build-citations`) iterating over all `38,292` SC PDFs in `s3://indian-supreme-court-judgments` (`pypdfium2` + `citations.py` resolving `INSC`, `AIR`, `SCC`, `SCR`, and case-name/year pairs against `judgments_meta`) to extract SC→SC and SC→Statute edges with treatment heuristics (`referred`, `relied_on`, `distinguished`, `overruled`), preserving `precedent_status="unverified_automated"`.
   - **Verify:** `citation_edges` grows from `644` to `>100,000`; `trace_precedent` returns dense multi-hop citation graphs on landmark cases (`Kesavananda Bharati`, `Puttaswamy`, `Maneka Gandhi`).

4. **Step 1.4 — Automated Daily CAPTCHA-Free Cause Lists (Gap 2, `1–2 days`)**
   - Implement scheduled GitHub Actions workflow (`cause-list-refresh.yml`, running Mon–Sat at `06:00 IST`) that fetches and parses CAPTCHA-free official PDFs from:
     - Supreme Court of India (`www.sci.gov.in/cause-list/`)
     - Tier-1 CAPTCHA-free High Courts (Delhi HC `delhihighcourt.nic.in/web/pdf-cause-list`, Bombay HC `bombayhighcourt.gov.in/causelist.php`, Karnataka HC `judiciary.karnataka.gov.in`, after `robots.txt` audit)
     - Tribunals (`nclat.nic.in`, `nclt.gov.in`, `greentribunal.gov.in`, `itat.gov.in`)
   - Publish daily normalized records into `cause_lists` Parquet/SQLite in `nyaya-corpus`; retain `NYAYA_LIVE_DOCKET_URL` BYO fallback for CAPTCHA-gated courts and expose exact covered forums in `get_cause_list` metadata.
   - **Verify:** `get_cause_list(court="Supreme Court")` returns live daily items (`total > 0`, `source="local"`).

5. **Step 1.5 — Ingest Full 12-Volume Constituent Assembly Debates (Gap 5c, `1 day`)**
   - Add `cad_official` fetcher downloading public-domain 12-volume Archive.org / Parliament Digital Library CAD texts (167 sittings, 1946–1950), chunked by `(volume, date, sitting, speaker, articles_discussed)` into LanceDB `cad_debates`.
   - **Verify:** `cad_debates > 0` in `corpus_status`, and `search_statutes` / CAD queries for `Article 21` and `Article 370` return verbatim speaker-attributed debate chunks.

---

### Phase 2 — Default Hybrid Semantic Search & Bounded OCR (`13.0 → 14.0 / 16` | `87.5%`)

*Goal: Activate already-built semantic retrieval and pre-2010 scanned PDF OCR out-of-the-box within Railway memory/CPU bounds.*

6. **Step 2.1 — Enable Default Hybrid Semantic Search (Gap 3, `2 days`)**
   - Pre-compute `384`-dim float16 embeddings offline (`BAAI/bge-small-en-v1.5` or `intfloat/multilingual-e5-small`; benchmark against `law-ai/InLegalBERT` on a 30-query Indian legal relevance set) across high-value tables: `40,582` statutory provisions + `507` COI articles + `38,292` SC judgments + `200,000` HC hot chunks (`~280k` rows ≈ `~215 MB` in LanceDB).
   - Bundle `fastembed` (`onnxruntime`, CPU-only, low RAM overhead) in the runtime container and flip `NYAYA_HYBRID_SEARCH=true` by default (`retrieval_mode="hybrid_rrf_graph"`).
   - **Verify:** Concept-only legal queries without exact keyword overlap (e.g., `"right to die with dignity passive euthanasia"`) rank the controlling authority (*Common Cause v. Union of India*) top-3 with `<500 ms` warm p50 latency.

7. **Step 2.2 — Enable Bounded Pre-2010 Scanned PDF OCR by Default (Gap 4, `1 day`)**
   - Install `tesseract-ocr` + `tesseract-ocr-eng` (`~30 MB`) in the production Docker image, flip `NYAYA_ENABLE_OCR=true`, and enforce per-request CPU/memory bounds (OCR only the requested page slice, max `15` pages/request, cached to disk/bucket).
   - **Verify:** Older pre-2010 scanned SC PDFs return extracted text with `extraction_method="tesseract_ocr"` instead of failing with `scanned_image_only`.

---

### Phase 3 — Tribunal Backfill & Academic Corpus Enrichment (`14.0 → 14.5 / 16` | `90.6%`)

*Goal: Close the remaining populated-tribunal gaps and add non-commercial academic NLP enrichments cleanly.*

8. **Step 3.1 — Backfill Missing Tribunals & Activate `ILDC` / `OpenNyAI` (Gap 5a, `2 days`)**
   - Inspect and ingest missing tribunal splits (`NCLAT`, Consumer/`NCDRC`, `AFT`, `DRAT`) from **`overthelex/indian-court-decisions`** (`CC BY 4.0`), **`vaquill/open-india-law`** (`CC BY 4.0`), and **`NyayaAnumana`** (`Apache-2.0`).
   - Pair `NCLAT` ingestion with direct PDF URLs harvested from CAPTCHA-free daily order/cause-list listings (`efiling.nclat.gov.in/upload/...`).
   - Re-enable **`ILDC`** (`Exploration-Lab/IL-TUR`, `CC BY-NC 4.0`) and **`OpenNyAI`** (`opennyaiorg`: `InLegalNER` / `InJudgements`) in the non-commercial ingest pipeline for SC/HC rhetorical role, NER, and outcome metadata enrichment.
   - For any tribunal whose official portal remains strictly CAPTCHA-walled and lacks a verified clean open mirror (e.g., `e-jagriti` / `NCDRC` if absent from verified dumps), surface `status="directory_only_upstream_captcha"` in `courts_directory.yaml` and `corpus_status` so directory metadata and counts stay completely transparent.
   - **Verify:** `NCLAT` (and any verified open tribunal splits) return live `search_judgments` and `get_judgment` results; `corpus_status` shows zero silent mismatches between `tribunals` directory entries and populated Parquet tables.

---

## 6. Expected Scorecard Progression

| Milestone | `nyaya` Live Score | Coverage `%` | Standing vs. `ecourtsindia` (`11.5 / 16`) |
|---|---:|---:|---|
| Current `v2.1.0` Live (`2026-11-28`) | `11.0 / 16` | `68.8%` | `#2` (`-0.5` pts) |
| **After Phase 1** (`ddl_81m` + Citations + Cause Lists + CAD + PyPI/Registry) | **`13.0 / 16`** | **`81.3%`** | **`#1` (`+1.5` pts)** |
| **After Phase 2** (Default Hybrid Semantic Search + Bounded OCR) | **`14.0 / 16`** | **`87.5%`** | **`#1` (`+2.5` pts)** |
| **After Phase 3** (Tribunal Backfill + `ILDC` / `OpenNyAI`) | **`14.5 / 16`** | **`90.6%`** | **`#1` (`+3.0` pts)** |

*(The remaining `1.5` points of headroom correspond exclusively to live 2019–2026 District/Taluka docket syncing, CAPTCHA-walled HC/District daily cause lists, and bulk raw 25-state police FIR PDF scraping — kept intentionally opt-in via `NYAYA_LIVE_DOCKET_URL` BYO connectors to respect CAPTCHA boundaries and DPDP Act 2023 / PII protections.)*
