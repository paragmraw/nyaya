import type { Metadata } from "next";
import Breadcrumb from "@/components/Breadcrumb";
import CorpusDeepLink from "@/components/CorpusDeepLink";
import CorpusStatsGrid from "@/components/CorpusStatsGrid";
import StructuredData, { corpusSchema } from "@/components/StructuredData";
import corpusStats from "@/data/corpus-stats.json";
import { API_VERSION, pageOpenGraph } from "@/lib/site";

export const metadata: Metadata = {
  title: "Corpus",
  description:
    "Explore Nyaya's v2.2 Open-India-Law corpus: Constitution & Amendments 1–106, 12-vol CAD debates (45,022 chunks), 37 Central & State/UT legislatures, 58 CPC Orders, 12 regulators, 24 tribunals & Consumer Commissions, 48k+ SC judgments, 20.85M+ HC orders, and 80.9M+ DDL District records.",
  openGraph: pageOpenGraph({
    title: "Nyaya Corpus - Open-India-Law Pack & Licensing",
    description:
      "23 trusted sources across 37 legislatures, 12 regulators, 24 tribunals & Consumer Commissions, 48k+ SC, 20.85M+ HC, and 80.9M+ DDL District records with explicit SPDX provenance.",
  }),
};

export default function CorpusPage() {
  const snapshot = corpusStats as {
    acts: { short_name: string }[];
  };
  const acts = snapshot.acts ?? [];

  return (
    <>
      <StructuredData data={corpusSchema} />
      <main id="content" className="page">
        <div className="container">
          <Breadcrumb />
          {/* hero */}
          <section>
            <p className="eyebrow">Corpus · v{API_VERSION}</p>
            <h1>Open-India-Law Pack</h1>
            <p className="lead lead-wide">
              Four judicial tiers (SC, 25 High Courts, 24 Tribunals, and 80.9M+ DDL District Courts), 37 legislative jurisdictions, 58 CPC Orders, and 12 financial/sectoral regulators across 23 sources in <code>sources.lock.yaml</code>; stored in baked SQLite FTS5, 6 LanceDB tables (2.27M+ chunks across <code>core_provisions</code>, <code>sc_chunks</code>, <code>hc_hot_chunks</code> [<code>hot_hc_limit=200,000</code>], <code>tribunal_chunks</code>, <code>cad_debates</code> with float16 ONNX + BM25, plus <code>state_acts_regulators</code> BM25 FTS), DuckDB ZSTD Parquet (102.66M+ rows), and on-demand AWS Open Data &amp; NCLAT PDFs.
            </p>
          </section>

          {/* coverage stats (live-hydrated from /api/corpus-status with JSON fallback) */}
          <section className="section">
            <CorpusStatsGrid />
          </section>

          {/* academic / non-commercial attribution & license posture */}
          <section className="section">
            <div className="nc-notice" role="region" aria-label="Academic and Non-Commercial Attribution Notice">
              <div className="nc-head">
                <span className="pill">Licensing &amp; Attribution</span>
                <h2>Academic / Non-Commercial Attribution Notice</h2>
              </div>
              <p className="nc-body">
                Nyaya&apos;s server code (<code>nyaya-mcp</code>) is licensed under <strong>Apache-2.0</strong> (using Apache-2.0 <code>pypdfium2</code>; zero GPL/AGPL dependencies). Core statutory, regulatory, tribunal, Supreme Court, and High Court packs are cleared under <strong>CC-BY-4.0</strong>, <strong>Apache-2.0</strong>, and <strong>Indian Copyright Act 1957 s. 52(1)(q)</strong>.
              </p>
              <p className="nc-body">
                Optional academic research packs (declared in <code>sources.lock.yaml</code>) carry <code>commercial_safe=false</code>:{" "}
                <strong>Development Data Lab (DDL) District Court Metadata (2010–2018)</strong> (Ash, Asher, Bhowmick, Chen, Novosad, Tan · <strong><code>CC-BY-NC-SA-4.0</code></strong>, ML religion/caste prediction columns dropped) and{" "}
                <strong>ILDC Supreme Court Research Annotations</strong> (<strong><code>CC-BY-NC-4.0</code></strong>). For commercial deployments, set <code>NYAYA_COMMERCIAL_SAFE_ONLY=1</code> or pass <code>commercial_safe_only=true</code> to exclude all non-commercial sources.
              </p>
            </div>
          </section>

          {/* corpus table */}
          <section className="section">
            <div className="section-head">
              <h2>Indexed sources</h2>
              <p className="sec-desc">
                Filter by category or commercial-safe license. Click any column header to sort; live updates hydrate from <code>/api/corpus-status</code> and <code>/api/acts</code>.
              </p>
            </div>
            <CorpusDeepLink acts={acts} />
          </section>

          {/* refresh cadence */}
          <section className="section">
            <div className="section-head">
              <h2>Ingestion &amp; refresh cadence</h2>
              <p className="sec-desc">
                Reproducible via the <code>nyaya-ingest</code> CLI and gated by 8 automated legal integrity checks before atomic blue/green publishing.
              </p>
            </div>
            <div className="cadence">
              <div className="cadence-row">
                <span className="cad-when">Daily (--tier daily)</span>
                <span className="cad-what">
                  Scheduled GitHub Actions workflows poll AWS Open Data SC &amp; HC S3 ETags (<code>s3://indian-supreme-court-judgments</code>, <code>s3://indian-high-court-judgments</code>), inspect <code>data.index.json</code> <code>superseded_files</code>, pull PRS CC-BY-4.0 statutory deltas, NCDRC/NCLAT orders, e-Gazette rules, and daily CAPTCHA-free cause lists (<code>cause-list-refresh.yml</code> at 06:00 IST Mon–Sat), run <code>nyaya-ingest verify-gate</code>, and atomically swap <code>current/manifest.json</code> and <code>current/cause_lists.jsonl</code> on the Railway Storage Bucket and GitHub Releases.
                </span>
              </div>
              <div className="cadence-row">
                <span className="cad-when">Static (--tier static)</span>
                <span className="cad-what">
                  23 sources in <code>sources.lock.yaml</code>: Vaquill Open India Law <code>v2026.08.1</code> (Central, 36 States/UTs, 12 Regulators, 15 populated appellate tribunals) plus 9 CAPTCHA-walled tribunal directories (<code>directory_only_upstream_captcha</code>), 58 CPC Orders, 148 criminal &amp; 33 Income-tax 1961↔2025 concordances, Constitution + Amendments 1–106, 12-volume Constituent Assembly Debates (<code>cad_debates</code>, 45,022 chunks), LeCNet &amp; S3 citation graph (363,448 edges), DDL 81M (80,935,944 rows, 2010–2018), OpenNyAI, OverTheLex, and IL-TUR/ILDC verified against pinned SHA-256 manifests.
                </span>
              </div>
              <div className="cadence-row">
                <span className="cad-when">On-demand PDFs</span>
                <span className="cad-what">
                  Full judgment text for uncached SC/HC &amp; NCLAT decisions streams directly over anonymous HTTPS via <code>pypdfium2</code> with <code>%PDF-</code> validation, 50 MiB / 1,200-page caps, a slice/OCR-aware 256 MB disk zstd LRU cache, and 15-page bounded Apache-2.0 OCR enabled by default (<code>NYAYA_ENABLE_OCR=true</code>).
                </span>
              </div>
            </div>
          </section>

          {/* roadmap */}
          <section className="section">
            <div className="section-head">
              <h2>Capabilities &amp; Roadmap</h2>
              <p className="sec-desc">Default retrieval capabilities live in v2.2 alongside planned historical additions.</p>
            </div>
            <div className="roadmap">
              <div className="roadmap-item">
                <div className="ri-name">Default hybrid BM25 + float16 ONNX RRF</div>
                <div className="ri-desc">Local 384-dim quantized <code>BAAI/bge-small-en-v1.5</code> ONNX embeddings via <code>fastembed</code> fused with native BM25 RRF across 6 LanceDB tables (<code>NYAYA_HYBRID_SEARCH=true</code> default; set <code>false</code> for pure lexical).</div>
                <div className="ri-eta">Default (v2.2)</div>
              </div>
              <div className="roadmap-item">
                <div className="ri-name">15-page bounded Apache-2.0 PDF OCR</div>
                <div className="ri-desc">Tesseract &amp; RapidOCR adapters enabled by default (<code>NYAYA_ENABLE_OCR=true</code>) for legacy image-only PDFs, bounded to 15 pages per request (first 10 + last 5) with <code>page_start</code>/<code>page_end</code> slicing.</div>
                <div className="ri-eta">Default (v2.2)</div>
              </div>
              <div className="roadmap-item">
                <div className="ri-name">Pre-1950 Privy Council &amp; Federal Court</div>
                <div className="ri-desc">Historical apex judgments predating 1950 under Indian Copyright Act s. 52(1)(q) provenance.</div>
                <div className="ri-eta">Planned</div>
              </div>
            </div>
          </section>
        </div>
      </main>
    </>
  );
}
