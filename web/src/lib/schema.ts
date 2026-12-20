// Page-specific JSON-LD schemas. Pure data (no React imports) so tests can
// import and structurally validate them (see tests/structured-data.test.ts).
//
// Every site-absolute URL is built from SITE (src/lib/site.ts) so identity
// stays single-sourced. URL fragments are only used when a matching DOM id
// exists on the target route: the test asserts this.

import { CORPUS_BASELINE } from "./legal-facts";
import { API_VERSION, OG_IMAGE, SITE } from "./site";

const ORG_ID = `${SITE}/#organization`;

export const siteSchema = {
  "@context": "https://schema.org",
  "@graph": [
    {
      "@type": "Organization",
      "@id": ORG_ID,
      name: "Nyaya",
      url: SITE,
      logo: `${SITE}/logo.svg`,
      sameAs: ["https://github.com/paragmraw/nyaya"],
      description:
        "Database-free Indian legal MCP server and research assistant covering statutes, regulators, tribunals, Supreme Court, High Courts, and District metadata.",
    },
    {
      "@type": "WebSite",
      "@id": `${SITE}/#website`,
      url: SITE,
      name: "Nyaya",
      description:
        "Hybrid semantic + lexical (BAAI/bge-small-en-v1.5 ONNX + BM25 RRF) and citation-graph legal research MCP server and assistant for Indian law.",
      publisher: { "@id": ORG_ID },
    },
  ],
};

// Page-specific schemas
export const homeSchema = {
  "@context": "https://schema.org",
  "@type": ["SoftwareApplication", "WebApplication"],
  name: "Nyaya",
  description:
    "Hybrid BM25 + ONNX RRF Indian legal MCP server and assistant covering 37 legislatures, 12 regulators, 24 tribunals and Consumer Commissions, 48k+ SC judgments, 20.91M+ High Court records, and 80.9M+ DDL District records.",
  url: `${SITE}/`,
  applicationCategory: "LegalApplication",
  operatingSystem: "Linux, macOS, Windows, Web",
  softwareVersion: API_VERSION,
  license: "https://www.apache.org/licenses/LICENSE-2.0",
  offers: {
    "@type": "Offer",
    price: "0",
    priceCurrency: "INR",
    availability: "https://schema.org/InStock",
  },
  publisher: {
    "@id": ORG_ID,
  },
  featureList: [
    "Constitution of India (articles, 12 schedules, 45,022 CAD debate chunks, Amendments 1–106)",
    "148 criminal (IPC/CrPC/IEA ↔ BNS/BNSS/BSA) & 33 Income-tax 1961↔2025 concordances",
    "37 Central & State/UT Legislation jurisdictions (58 CPC Orders) + 12 Regulators",
    "Judiciary & Tribunals (48k+ SC, 20.91M+ HC, 80.9M+ DDL District, 24 Tribunals & Consumer Commissions)",
    "Deterministic citation parsing & verification across 25 High Court neutral citations",
    "15 MCP tools, 9 nyaya:// resources (incl. fir-portals), and 4 practitioner prompts via local stdio or HTTP",
  ],
  screenshot: `${SITE}${OG_IMAGE}`,
};

export const corpusSchema = {
  "@context": "https://schema.org",
  "@type": "DataCatalog",
  name: "Nyaya Legal Corpus",
  description:
    "Open-India-Law Pack across 23 sources in sources.lock.yaml, indexed with SQLite FTS5, 6 LanceDB tables (2.27M+ chunks; 5 with float16 ONNX + BM25, state_acts_regulators BM25 FTS), DuckDB ZSTD Parquet (102.72M+ rows), and on-demand S3/NCLAT PDFs.",
  url: `${SITE}/corpus/`,
  publisher: { "@id": ORG_ID },
  dataset: [
    {
      "@type": "Dataset",
      name: "Constitution of India, CAD Debates & Amendments 1–106",
      description: "Constitutional provisions, 12 schedules, Constituent Assembly Debates (cad_debates), and verified Amendments 1–106",
      url: `${SITE}/corpus/`,
      keywords: ["Constitution", "Fundamental Rights", "Amendments 1-106", "CAD Debates"],
      license: "IN-S52-1-q",
      creator: { "@id": ORG_ID },
    },
    {
      "@type": "Dataset",
      name: "Central & State/UT Legislation (37 Jurisdictions)",
      description: "1,571 Central Acts, 58 CPC Orders, BNS/BNSS/BSA 2023, 148 criminal & 33 Income-tax 1961↔2025 concordances, and 8,544 State/UT Acts",
      url: `${SITE}/corpus/`,
      keywords: ["BNS", "BNSS", "BSA", "IPC", "CrPC", "ITAct2025", "CPC", "Central Acts", "State Acts"],
      license: "CC-BY-4.0",
      creator: { "@id": ORG_ID },
    },
    {
      "@type": "Dataset",
      name: "12 Financial & Sectoral Regulators",
      description: "12,152 regulatory instruments across SEBI, RBI, MCA, CBIC, TRAI, IRDAI, and more",
      url: `${SITE}/corpus/`,
      keywords: ["SEBI", "RBI", "CBIC", "Regulators", "Circulars"],
      license: "CC-BY-4.0",
      creator: { "@id": ORG_ID },
    },
    {
      "@type": "Dataset",
      name: "Supreme Court of India Judgments & Cause Lists",
      description: "48,147 Supreme Court judgments, 363,448 citation graph edges, daily cause lists, and AWS Open Data PDFs",
      url: `${SITE}/corpus/`,
      keywords: ["Supreme Court", "INSC", "AIR", "SCC", "Cause Lists", "Case Law"],
      license: "CC-BY-4.0",
      creator: { "@id": ORG_ID },
    },
    {
      "@type": "Dataset",
      name: "25 High Courts Judgments & Orders",
      description: "20.91M+ High Court orders/metadata in DuckDB ZSTD Parquet plus hot_hc_limit=200,000 reportable full-text chunks, 25 HC neutral citations, and on-demand PDFs",
      url: `${SITE}/corpus/`,
      keywords: ["High Court", "Neutral Citation", "CNR", "eCourts"],
      license: "CC-BY-4.0",
      creator: { "@id": ORG_ID },
    },
    {
      "@type": "Dataset",
      name: "24 Indian Tribunals & Consumer Commissions",
      description: "813,215 Parquet / 813,250 LanceDB matters across 15 populated forums (NCLAT, NCLT, ITAT, NGT, SAT, CAT, CESTAT, DRT, CCI, IBBI…) plus 9 CAPTCHA-walled directories",
      url: `${SITE}/corpus/`,
      keywords: ["Tribunals", "NCDRC", "NCLT", "ITAT", "NGT", "SAT", "GSTAT"],
      license: "CC-BY-4.0",
      creator: { "@id": ORG_ID },
    },
    {
      "@type": "Dataset",
      name: "DDL Indian Judicial District Court Dataset (2010–2018)",
      description: "District Court metadata schema (Non-Commercial; defined in sources.lock.yaml and excluded under NYAYA_COMMERCIAL_SAFE_ONLY)",
      url: `${SITE}/corpus/`,
      keywords: ["District Courts", "DDL", "eCourts", "Non-Commercial"],
      license: "CC-BY-NC-SA-4.0",
      creator: { "@id": ORG_ID },
    },
    {
      "@type": "Dataset",
      name: "ILDC Supreme Court Research Annotations",
      description: "SC outcome and explanation research annotations (Non-Commercial; defined in sources.lock.yaml and excluded under NYAYA_COMMERCIAL_SAFE_ONLY)",
      url: `${SITE}/corpus/`,
      keywords: ["ILDC", "Supreme Court", "Non-Commercial"],
      license: "CC-BY-NC-4.0",
      creator: { "@id": ORG_ID },
    },
  ],
};

export const citationsSchema = {
  "@context": "https://schema.org",
  "@type": ["TechArticle", "HowTo"],
  name: "Nyaya Citation System",
  description:
    "How Nyaya parses, resolves, audits statutory validity, and verifies CNR, INSC, HC Neutral, AIR, SCC, and statutory citations",
  url: `${SITE}/citations/`,
  publisher: { "@id": ORG_ID },
  about: {
    "@type": "Thing",
    name: "Indian Legal Citation Format",
    description: "Standardized citation formats for Indian statutes, regulations, and courts",
  },
  step: [
    {
      "@type": "HowToStep",
      position: 1,
      name: "Parse",
      text: "Priority-ordered parser extracts CNR, INSC, HC Neutral, AIR, SCC, SCR, CPC Orders/Rules, and statutory sub-sections.",
      itemListElement: {
        "@type": "HowToDirection",
        text: "Parse \"2024:DHC:1234\" → judgment::HC_NEUTRAL::2024:DHC:1234",
      },
    },
    {
      "@type": "HowToStep",
      position: 2,
      name: "Resolve",
      text: "Exact canonical tuple lookup across SQLite and Bucket indices without bare first-number guessing.",
      itemListElement: {
        "@type": "HowToDirection",
        text: "resolve(\"IEA s.65B(4)\") → EvidenceAct 65B (repealed → BSA 63)",
      },
    },
    {
      "@type": "HowToStep",
      position: 3,
      name: "Audit & Frame",
      text: "Attaches StatutoryValidity status, raw citation-graph counts (unverified_automated), and OWASP <corpus_text> tags.",
      itemListElement: {
        "@type": "HowToDirection",
        text: "status=\"VERIFIED_STRUCK_DOWN_OR_READ_DOWN\" (IT Act s.66A)",
      },
    },
    {
      "@type": "HowToStep",
      position: 4,
      name: "Verify & Link",
      text: "Optional verbatim quote check against AWS S3 PDFs via pypdfium2 and provenance badge rendering.",
      itemListElement: {
        "@type": "HowToDirection",
        text: "→ Source card: 2017 INSC 801 · CC-BY-4.0",
      },
    },
  ],
};

export const architectureSchema = {
  "@context": "https://schema.org",
  "@type": ["SoftwareApplication", "APIReference"],
  name: "Nyaya Architecture",
  description:
    "Database-free legal MCP pipeline: SQLite FTS5, 6 LanceDB float16 BAAI/bge-small-en-v1.5 ONNX + BM25 RRF tables, DuckDB ZSTD Parquet, direct S3/NCLAT pypdfium2 (with 15-page bounded OCR), 15 MCP tools, 9 resources, 4 prompts, and the 3-tab MCP preview studio (/preview/turn, Direct MCP Runner, Brief Citation Auditor).",
  url: `${SITE}/architecture/`,
  publisher: { "@id": ORG_ID },
  applicationCategory: "DeveloperApplication",
  operatingSystem: "Linux, macOS, Windows",
  featureList: [
    "QueryAnalyzer with Indian statute aliases, 148 criminal & 33 Income-tax 1961↔2025 concordances",
    "Baked read-only SQLite FTS5 + Citation Graph + 58 CPC Orders + point-in-time as_of + CauseListStore",
    "6 LanceDB tables (2.27M+ chunks: core_provisions, sc_chunks, hc_hot_chunks [hot_hc_limit=200,000], tribunal_chunks, cad_debates with float16 ONNX + BM25; state_acts_regulators BM25 FTS) and DuckDB ZSTD Parquet (102.72M+ rows)",
    "Direct AWS Open Data S3 & NCLAT PDF extraction via Apache-2.0 pypdfium2 + 256 MB disk zstd LRU cache + 15-page bounded OCR",
    "OWASP LLM01 <corpus_text> framing, s. 228A / BNS s. 72 exclusions, DPDP Act 2023 drops, and BYO live-docket adapter",
    "15 read-only MCP tools, 9 nyaya:// resources (incl. fir-portals), and 4 prompts over local stdio or HTTP /mcp",
  ],
  provider: { "@id": ORG_ID },
  softwareVersion: API_VERSION,
  releaseNotes: "https://github.com/paragmraw/nyaya/releases",
};

export const faqSchema = {
  "@context": "https://schema.org",
  "@type": "FAQPage",
  mainEntity: [
    {
      "@type": "Question",
      name: "Does Nyaya automatically determine whether a judgment is overruled or good law?",
      acceptedAnswer: {
        "@type": "Answer",
        text: "No. trace_precedent and verify_citations return raw citation-graph edges, coram bench-strength comparisons, and quoting excerpts with precedent_status=\"unverified_automated\". Nyaya does not perform automated NLP Shepardizing; always verify currency before filing.",
      },
    },
    {
      "@type": "Question",
      name: "How does Nyaya handle scanned or image-only court PDFs?",
      acceptedAnswer: {
        "@type": "Answer",
        text: "Direct AWS Open Data and NCLAT PDFs are extracted on demand with Apache-2.0 pypdfium2. Documents yielding fewer than 50 characters per page (common in pre-2010 scanned High Court orders) are automatically transcribed via Apache-2.0 OCR (NYAYA_ENABLE_OCR=true default, bounded to 15 pages per request). Scanned PDFs exceeding the 15-page OCR bound fail closed to metadata-only because full-document publication-ban verification cannot complete beyond 15 pages. Set NYAYA_ENABLE_OCR=false to return scanned_image_only without OCR.",
      },
    },
    {
      "@type": "Question",
      name: "Can commercial law firms use Nyaya without non-commercial dataset contamination?",
      acceptedAnswer: {
        "@type": "Answer",
        text: "Yes. Nyaya code is Apache-2.0 and its legislation, regulator, tribunal, SC, and HC packs are CC-BY-4.0 / CC0-1.0 / Apache-2.0 / s.52(1)(q). Bundled DDL 81M District metadata (CC-BY-NC-SA-4.0) and ILDC (CC-BY-NC-4.0) are strictly tagged commercial_safe=false and excluded whenever NYAYA_COMMERCIAL_SAFE_ONLY=1 or commercial_safe_only=true is set.",
      },
    },
    {
      "@type": "Question",
      name: "Are sealed orders, s. 228A victim details, or commercial headnotes included?",
      acceptedAnswer: {
        "@type": "Answer",
        text: "No. In compliance with EBC v. D.B. Modak and Indian Copyright Act s. 52(1)(q), proprietary reporter headnotes are excluded, and sealed, in-camera, or s. 228A / BNS s. 72 / POCSO protected orders are blocked at ingestion.",
      },
    },
    {
      "@type": "Question",
      name: "Is my conversation stored anywhere?",
      acceptedAnswer: {
        "@type": "Answer",
        text: "Only in your browser tab. The Ask transcript lives in sessionStorage under nyaya.chat.v1 (and the composer draft under nyaya.chat.draft) and is cleared when the tab closes or via the New chat button. The server holds no conversation database; preview application logs emit warnings and errors only (such as request or call IDs on failures, tool names, and retry diagnostics) rather than routine message text. When using the hosted AI Ask tab, your message is sent to the configured model provider (such as NVIDIA's hosted model API); retention there is governed by that provider's terms. Direct MCP Runner and Brief Citation Auditor never send your brief to any LLM. See the Privacy page for details.",
      },
    },
    {
      "@type": "Question",
      name: "How often is the corpus updated?",
      acceptedAnswer: {
        "@type": "Answer",
        text: `The Supreme Court, High Court, NCDRC/NCLAT tribunal, e-Gazette, daily cause-list (Mon–Sat 06:00 IST via cause-list-refresh.yml), and central legislation delta feeds among the 23 sources in sources.lock.yaml follow a daily scheduled ingest; other packs refresh with their upstream releases. Updates ship as versioned corpus releases after an 8-suite verification gate. The current published baseline is ${CORPUS_BASELINE}. Coverage is a release snapshot, not a real-time feed (unless a user configures a BYO live docket endpoint).`,
      },
    },
    {
      "@type": "Question",
      name: "Do I need an account or an API key to use Nyaya?",
      acceptedAnswer: {
        "@type": "Answer",
        text: "No. There are no accounts or sign-in anywhere in the product, and local MCP use, Direct MCP Runner, and Brief Citation Auditor need no LLM or embedding API keys; default retrieval runs hybrid BM25 + local 384-dim quantized ONNX embeddings (BAAI/bge-small-en-v1.5) completely locally (with NYAYA_HYBRID_SEARCH=false to opt out to pure lexical). When AI Ask preview is enabled, it uses the server's own model key; you never share credentials with the service.",
      },
    },
    {
      "@type": "Question",
      name: "What are the usage limits?",
      acceptedAnswer: {
        "@type": "Answer",
        text: "Per client IP, per minute: 15 preview turns, 120 REST requests, 30 MCP calls (including Direct MCP Runner and Brief Citation Auditor), 20 analytics requests, 20 heavy cold-tier judgment requests, and 120 health requests, with a 1 MB request-body cap, 64 global in-flight requests (8 general, 4 MCP, and 1 chat per IP), a 45-second deadline on non-streaming HTTP requests, a 16,000-character limit per Ask preview message, and a 50,000-character limit per Brief Citation Auditor submission. Exceeding a rate or concurrency limit returns HTTP 429. Retry after waiting.",
      },
    },
  ],
};
