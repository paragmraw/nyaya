"use client";

import StatCard from "./StatCard";
import { useCorpusStatus } from "@/lib";
import { formatCompactCount, formatNumber } from "@/lib/api";
import { CORPUS_BASELINE } from "@/lib/legal-facts";

export default function CorpusStatsGrid() {
  const { data } = useCorpusStatus();
  const counts = data?.counts;
  const regCount = counts?.regulators;
  const regIsInstruments = typeof regCount === "number" && regCount > 100;
  const jurCount = counts?.legislation_jurisdictions;
  const jurIncludesRegulators = typeof jurCount === "number" && jurCount > 37;
  const populatedTrib = counts?.populated_tribunals ?? 15;

  return (
    <>
      <div className="stat-grid">
        <StatCard
          num={counts?.sc_judgments}
          label="Supreme Court Judgments"
          source="Dattam Labs AWS Open Data + OverTheLex (CC-BY-4.0)"
        />
        <StatCard
          num={counts?.hc_judgments}
          label={`High Court Orders (${formatCompactCount(counts?.hc_judgments)})`}
          source="25 High Courts / 41 named benches · DuckDB ZSTD Parquet (CC-BY-4.0)"
        />
        <StatCard
          num={counts?.tribunal_orders}
          label={`Tribunal Matters (${counts?.tribunals ?? 24} Forums)`}
          source={`${populatedTrib} populated: NCDRC/SCDRC/DCDRC, ITAT, NCLT, NGT, SAT… (CC-BY-4.0 / s.52(1)(q))`}
        />
        {counts?.district_court_records && counts.district_court_records > 0 ? (
          <StatCard
            num={counts.district_court_records}
            label={`District Court Metadata (${formatCompactCount(counts.district_court_records)})`}
            source="DDL 2010–2018 · Non-Commercial (CC-BY-NC-SA-4.0)"
          />
        ) : (
          <StatCard
            num={counts?.provisions}
            label="Indexed Statutory Provisions"
            source="Central Acts, Constitution & curated bare acts (CC-BY-4.0)"
          />
        )}
        <StatCard
          num={jurCount}
          label={jurIncludesRegulators ? "Legislation & Regulator Jurisdictions" : "Legislation Jurisdictions"}
          source={`${formatNumber(counts?.central_acts)} Central + ${formatNumber(counts?.state_acts)} State/UT Acts (CC-BY-4.0)`}
        />
        <StatCard
          num={regCount}
          label={regIsInstruments ? "Regulatory Instruments" : "Financial & Sectoral Regulators"}
          source={
            regIsInstruments
              ? "12 bodies: SEBI, RBI, CBIC, MCA, TRAI, IRDAI… (CC-BY-4.0)"
              : "12,152 instruments: SEBI, RBI, CBIC, MCA, TRAI, IRDAI…"
          }
        />
        {counts?.articles && counts.articles > 0 ? (
          <StatCard
            num={counts.articles}
            label="Constitution Articles"
            source={`${formatNumber(counts?.schedules)} Schedules · ${formatNumber(counts?.provisions)} provisions · Amendments 1–${counts?.amendments ?? 106}`}
          />
        ) : (
          <StatCard
            num={counts?.amendments ?? 106}
            label="Constitutional Amendments"
            source={`${formatNumber(counts?.schedules)} Schedules · Verified Amendments 1–${counts?.amendments ?? 106}`}
          />
        )}
        <StatCard
          num={counts?.citation_edges}
          label="Citation Graph Edges"
          source={`${formatNumber(counts?.concordance_mappings)} Criminal & Tax maps · ${formatNumber(counts?.judicial_invalidations)} invalidations`}
        />
      </div>
      <p className="sec-desc" style={{ marginTop: "var(--gap-sm)" }}>
        Live corpus status from <code>/api/corpus-status</code> (as of{" "}
        <strong>{data?.as_of ?? "N/A"}</strong> · release <code>{CORPUS_BASELINE}</code>).
      </p>
    </>
  );
}

export function LiveCorpusSummary({ variant }: { variant: "architecture" | "faq" }) {
  const { data } = useCorpusStatus();
  const c = data?.counts;
  const asOf = data?.as_of ?? "N/A";
  const regIsInstruments = typeof c?.regulators === "number" && c.regulators > 100;

  if (variant === "faq") {
    return (
      <p className="sec-desc" role="status" aria-live="polite" style={{ marginTop: "var(--gap-sm)" }}>
        Live snapshot (<code>/api/corpus-status</code>, as of <strong>{asOf}</strong>, release{" "}
        <code>{CORPUS_BASELINE}</code>): {formatNumber(c?.provisions)} provisions +{" "}
        {formatNumber(c?.articles)} Constitution articles, {formatNumber(c?.sc_judgments)} SC
        judgments, {formatNumber(c?.hc_judgments)} HC orders, {formatNumber(c?.tribunal_orders)}{" "}
        tribunal orders, and {formatNumber(c?.district_court_records)} DDL District records.
      </p>
    );
  }

  return (
    <div className="nc-notice" role="region" aria-label="Live corpus snapshot counts" style={{ marginTop: "var(--gap-md)" }}>
      <div className="nc-head">
        <span className="pill">Live Snapshot</span>
        <h3>Current indexed totals (as of {asOf})</h3>
      </div>
      <p className="nc-body">
        Hydrated live from <code>/api/corpus-status</code> (release{" "}
        <code>{CORPUS_BASELINE}</code>):{" "}
        <strong>{formatNumber(c?.provisions)}</strong> statutory provisions +{" "}
        <strong>{formatNumber(c?.articles)}</strong> Constitution articles (
        {formatNumber(c?.schedules)} schedules, Amendments 1–{c?.amendments ?? 106}),{" "}
        <strong>{formatNumber(c?.central_acts)}</strong> Central Acts,{" "}
        <strong>{formatNumber(c?.state_acts)}</strong> State/UT Acts,{" "}
        <strong>{formatNumber(c?.regulators)}</strong>{" "}
        {regIsInstruments ? "regulatory instruments" : "regulators"},{" "}
        <strong>{formatNumber(c?.sc_judgments)}</strong> SC judgments (
        {formatNumber(c?.citation_edges)} citation edges),{" "}
        <strong>{formatNumber(c?.hc_judgments)}</strong> HC orders,{" "}
        <strong>{formatNumber(c?.tribunal_orders)}</strong> tribunal orders (
        {c?.populated_tribunals ?? 15}/{c?.tribunals ?? 24} forums populated), and{" "}
        <strong>{formatNumber(c?.district_court_records)}</strong> DDL District records.
      </p>
    </div>
  );
}
