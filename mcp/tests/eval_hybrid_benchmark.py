"""30-Query Indian Legal Concept Relevance Benchmark (Zero/Low Keyword Overlap).

Compares 384-dim quantized ONNX models via ``fastembed`` against the pure-Python
``HashedNgramEmbeddingProvider`` baseline on Recall@3, MRR@10, and warm p50 query latency:
- ``BAAI/bge-small-en-v1.5`` (384-dim quantized ONNX, 0.067 GB, MIT)
- ``intfloat/multilingual-e5-small`` (384-dim ONNX via custom registration, MIT)
- ``HashedNgramEmbeddingProvider`` (256-dim pure-Python n-gram + synonym baseline)

Also documents why 384-dim quantized ONNX wins over ``law-ai/InLegalBERT`` (768-dim
PyTorch-only weights without an upstream ONNX export; requires torch+transformers
runtime and 2x LanceDB vector footprint vs ~215 MB float16 for ~280k rows).

Runnable standalone::

    cd mcp
    uv run python tests/eval_hybrid_benchmark.py
"""

from __future__ import annotations

import math
import statistics
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_MCP_ROOT = Path(__file__).resolve().parent.parent
if str(_MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(_MCP_ROOT))

from nyaya.retrieval.hybrid import HashedNgramEmbeddingProvider, cosine_similarity  # noqa: E402

# 36-document Indian legal corpus (judgments + statutory provisions) phrased using
# formal judicial/statutory terminology rather than colloquial query terms, so
# purely lexical matching struggles on concept-only queries.
BENCHMARK_DOCS: tuple[dict[str, str], ...] = (
    {
        "doc_id": "sc:2018:common-cause",
        "title": "Common Cause (A Regd. Society) v. Union of India (2018 INSC 215)",
        "text": (
            "Five-Judge Constitution Bench held that Article 21 encompasses autonomy over medical "
            "refusal and withdrawal of artificial life-sustaining intervention for terminally ill "
            "patients or individuals in a persistent vegetative state, recognizing Advance Medical "
            "Directives executed by competent adults."
        ),
    },
    {
        "doc_id": "sc:2020:sushila-aggarwal",
        "title": "Sushila Aggarwal v. State (NCT of Delhi) (2020 INSC 106)",
        "text": (
            "Constitution Bench ruled under Section 438 CrPC that pre-arrest liberty orders "
            "should not ordinarily expire upon filing of the police report or framing of charges "
            "and continue through completion of criminal proceedings unless special facts demand."
        ),
    },
    {
        "doc_id": "sc:2017:puttaswamy",
        "title": "Justice K.S. Puttaswamy (Retd.) v. Union of India (2017 INSC 801)",
        "text": (
            "Nine-Judge Bench affirmed informational self-determination and bodily autonomy as "
            "intrinsic to Article 21; State collection of fingerprints and iris scans under "
            "statutory identity programmes must pass legality, legitimate aim, and least-intrusive balance."
        ),
    },
    {
        "doc_id": "sc:2023:in-re-interplay",
        "title": "In Re: Interplay Between Arbitration Agreements and Stamp Act (2023 INSC 1066)",
        "text": (
            "Seven-Judge Bench clarified that non-payment of fiscal revenue duty renders an "
            "instrument inadmissible in evidence under Section 35 until impounded and cured, "
            "without making the separable arbitral clause void ab initio under Contract law."
        ),
    },
    {
        "doc_id": "sc:1983:mithu",
        "title": "Mithu v. State of Punjab (1983 INSC 34)",
        "text": (
            "Section 303 IPC prescribing automatic capital sentence without judicial sentencing "
            "discretion for homicide committed by a person already serving imprisonment for life "
            "was invalidated as arbitrary and oppressive under Articles 14 and 21."
        ),
    },
    {
        "doc_id": "sc:1973:kesavananda",
        "title": "Kesavananda Bharati v. State of Kerala (1973 INSC 91)",
        "text": (
            "Thirteen-Judge Bench held that Parliament's constituent power under Article 368 "
            "does not empower alteration or destruction of the core identity, federalism, secularism, "
            "and judicial review pillars of the constitutional framework."
        ),
    },
    {
        "doc_id": "sc:2015:shreya-singhal",
        "title": "Shreya Singhal v. Union of India (2015 INSC 257)",
        "text": (
            "Struck down Section 66A IT Act criminalizing offensive online messages for vagueness "
            "and chilling effect on democratic expression; intermediaries need only remove content "
            "upon actual knowledge via court order or government direction."
        ),
    },
    {
        "doc_id": "sc:2014:arnesh-kumar",
        "title": "Arnesh Kumar v. State of Bihar (2014 INSC 463)",
        "text": (
            "Mandated police compliance with Section 41A notice of appearance and written reasons "
            "before taking custody in offences carrying up to seven years imprisonment, curbing "
            "mechanical detention in matrimonial cruelty complaints."
        ),
    },
    {
        "doc_id": "sc:2020:arjun-khotkar",
        "title": "Arjun Panditrao Khotkar v. Kailash Kushanrao Gorantyal (2020 INSC 453)",
        "text": (
            "Section 65B(4) certification is a mandatory precondition for admitting secondary "
            "digital printouts or recordings unless the original hardware device itself is produced "
            "before the trial court."
        ),
    },
    {
        "doc_id": "sc:2019:swiss-ribbons",
        "title": "Swiss Ribbons Pvt. Ltd. v. Union of India (2019 INSC 95)",
        "text": (
            "Upheld corporate insolvency resolution legislation distinguishing financial lenders "
            "from trade suppliers, validating promoter disqualification under Section 29A and "
            "moratorium aimed at rescuing distressed enterprises."
        ),
    },
    {
        "doc_id": "sc:2018:navtej-johar",
        "title": "Navtej Singh Johar v. Union of India (2018 INSC 790)",
        "text": (
            "Read down Section 377 IPC so consensual private sexual intimacy between adults "
            "is protected from criminal prosecution under constitutional guarantees of equality, "
            "dignity, and sexual orientation autonomy."
        ),
    },
    {
        "doc_id": "sc:2018:joseph-shine",
        "title": "Joseph Shine v. Union of India (2018 INSC 898)",
        "text": (
            "Invalidated the penal offence of adultery treating a married woman as the chattel "
            "of her husband, holding gender-discriminatory criminalization of consensual extra-marital "
            "relations unconstitutional."
        ),
    },
    {
        "doc_id": "sc:1978:maneka-gandhi",
        "title": "Maneka Gandhi v. Union of India (1978 INSC 16)",
        "text": (
            "Impounding a citizen's passport without hearing violates natural justice; Article 21 "
            "requires substantive and procedural fairness interconnecting Articles 14, 19, and 21."
        ),
    },
    {
        "doc_id": "sc:1997:vishaka",
        "title": "Vishaka v. State of Rajasthan (1997 INSC 665)",
        "text": (
            "Framed binding workplace guidelines requiring employers to constitute internal "
            "complaints committees to prevent unwelcome sexual advances and hostile working "
            "environments pending parliamentary legislation."
        ),
    },
    {
        "doc_id": "sc:1994:bommai",
        "title": "S.R. Bommai v. Union of India (1994 INSC 121)",
        "text": (
            "Presidential proclamation dismissing an elected State government under Article 356 "
            "is subject to judicial review; legislative majority must be tested on the floor of "
            "the House rather than subjective gubernatorial opinion."
        ),
    },
    {
        "doc_id": "sc:1997:dk-basu",
        "title": "D.K. Basu v. State of West Bengal (1996 INSC 1528)",
        "text": (
            "Laid down mandatory arrest memo, relative intimation, medical examination, and "
            "legal counsel safeguards against custodial torture and illegal police lock-up detention."
        ),
    },
    {
        "doc_id": "sc:2014:lalita-kumari",
        "title": "Lalita Kumari v. Govt. of Uttar Pradesh (2013 INSC 751)",
        "text": (
            "Registration of a First Information Report under Section 154 CrPC is mandatory "
            "whenever information discloses commission of a cognizable offence without conducting "
            "a preliminary inquiry except in narrow categories."
        ),
    },
    {
        "doc_id": "sc:2011:arnab-bail",
        "title": "Sanjay Chandra v. Central Bureau of Investigation (2011 INSC 829)",
        "text": (
            "Pre-trial incarceration should not serve as anticipatory punishment; bail is the rule "
            "and jail an exception once investigation is complete and tampering risk is absent."
        ),
    },
    {
        "doc_id": "sc:2014:nalsa",
        "title": "NALSA v. Union of India (2014 INSC 275)",
        "text": (
            "Affirmed self-identified third gender status and equal protection for transgender "
            "citizens, directing reservation and welfare recognition under Articles 14, 15, 19, and 21."
        ),
    },
    {
        "doc_id": "sc:2017:shayara-bano",
        "title": "Shayara Bano v. Union of India (2017 INSC 785)",
        "text": (
            "Declared instantaneous irrevocable triple talaq manifestly arbitrary and void, "
            "holding that unilateral instantaneous dissolution of Muslim marriage lacks legal sanctity."
        ),
    },
    {
        "doc_id": "sc:1996:vellore-citizens",
        "title": "Vellore Citizens Welfare Forum v. Union of India (1996 INSC 1020)",
        "text": (
            "Adopted sustainable development, precautionary principle, and polluter pays doctrine "
            "requiring tanneries discharging toxic effluents into agricultural water to compensate "
            "affected villagers and remediate ecological damage."
        ),
    },
    {
        "doc_id": "sc:1985:shah-bano",
        "title": "Mohd. Ahmed Khan v. Shah Bano Begum (1985 INSC 97)",
        "text": (
            "Upheld a divorced indigent wife's statutory claim for monthly spousal support under "
            "Section 125 CrPC regardless of personal law iddat restrictions."
        ),
    },
    {
        "doc_id": "constitution:art:21a",
        "title": "Constitution of India - Article 21A",
        "text": (
            "The State shall provide free and compulsory schooling to all children between the "
            "ages of six and fourteen years in such manner as Parliament may by law determine."
        ),
    },
    {
        "doc_id": "constitution:art:32",
        "title": "Constitution of India - Article 32",
        "text": (
            "Direct constitutional remedy empowering citizens to petition the Supreme Court for "
            "enforcement of Part III fundamental rights via habeas corpus, mandamus, prohibition, "
            "quo warranto, and certiorari writs."
        ),
    },
    {
        "doc_id": "cpc:o7-r11",
        "title": "CPC Order VII Rule 11 - Rejection of Plaint",
        "text": (
            "Civil courts must dismiss a suit at the threshold where pleadings fail to disclose "
            "a triable cause of action, relief is undervalued, or the claim is barred by limitation."
        ),
    },
    {
        "doc_id": "cpc:o39-r1",
        "title": "CPC Order XXXIX Rule 1 - Temporary Injunction",
        "text": (
            "Interim preservation orders restraining alienation, dispossession, or waste of suit "
            "property pending trial upon showing prima facie case, balance of convenience, and irreparable harm."
        ),
    },
    {
        "doc_id": "niact:138",
        "title": "Negotiable Instruments Act, 1881 - Section 138",
        "text": (
            "Criminal liability for returning an unpaid bank instrument due to insufficient account "
            "funds or exceeding arrangement after statutory demand notice to the drawer fails within fifteen days."
        ),
    },
    {
        "doc_id": "bns:103",
        "title": "Bharatiya Nyaya Sanhita, 2023 - Section 103 (Punishment for murder)",
        "text": (
            "Whoever intentionally causes death commits culpable homicide amounting to murder, "
            "punishable with death or imprisonment for life and fine, replacing Section 302 IPC."
        ),
    },
    {
        "doc_id": "bns:318",
        "title": "Bharatiya Nyaya Sanhita, 2023 - Section 318 (Cheating)",
        "text": (
            "Dishonestly inducing another person by deception to deliver property or consent to "
            "retention of valuable security, replacing Section 420 IPC."
        ),
    },
    {
        "doc_id": "bnss:528",
        "title": "Bharatiya Nagarik Suraksha Sanhita, 2023 - Section 528 (Inherent powers)",
        "text": (
            "Preserves High Court plenary jurisdiction to quash frivolous criminal FIRs or "
            "proceedings to prevent abuse of court process and secure ends of justice, replacing Section 482 CrPC."
        ),
    },
    {
        "doc_id": "cpa:2019:deficiency",
        "title": "Consumer Protection Act, 2019 - Unfair Trade & Housing Delay",
        "text": (
            "Homebuyers aggrieved by prolonged builder delay in handing over residential flats "
            "may seek refund with interest and compensation before consumer dispute commissions."
        ),
    },
    {
        "doc_id": "itact:1961:148",
        "title": "Income-tax Act, 1961 - Section 148 (Reopening Assessment)",
        "text": (
            "Revenue officer must issue statutory notice and follow Section 148A inquiry before "
            "recomputing escaped taxable income from prior assessment years."
        ),
    },
    {
        "doc_id": "bns:80",
        "title": "Bharatiya Nyaya Sanhita, 2023 - Section 80 (Dowry death)",
        "text": (
            "Unnatural death of a woman within seven years of marriage preceded by cruelty or "
            "harassment for unlawful property demands raises statutory presumption of culpability."
        ),
    },
    {
        "doc_id": "bsa:63",
        "title": "Bharatiya Sakshya Adhiniyam, 2023 - Section 63 (Electronic records)",
        "text": (
            "Governs admissibility of computer output, server logs, and digital communications "
            "accompanied by a statutory hash-verified certificate."
        ),
    },
    {
        "doc_id": "contract:73",
        "title": "Indian Contract Act, 1872 - Section 73 (Damages for breach)",
        "text": (
            "Compensation for pecuniary loss naturally arising in the usual course of things from "
            "non-performance of contractual obligations, excluding remote or indirect losses."
        ),
    },
    {
        "doc_id": "sebi:insider",
        "title": "SEBI (Prohibition of Insider Trading) Regulations, 2015",
        "text": (
            "Prohibits corporate insiders from dealing in listed securities while possessing "
            "unpublished price-sensitive information and mandates trading window closures."
        ),
    },
)

# 30 concept-only Indian legal queries deliberately phrased WITHOUT exact keyword overlap
# (no case names, no section numbers, minimal lexical overlap with target BENCHMARK_DOCS).
BENCHMARK_QUERIES: tuple[tuple[str, str], ...] = (
    ("right to die with dignity passive euthanasia", "sc:2018:common-cause"),
    ("anticipatory bail protection till end of trial", "sc:2020:sushila-aggarwal"),
    ("privacy biometric proportionality", "sc:2017:puttaswamy"),
    ("unstamped arbitration agreement validity", "sc:2023:in-re-interplay"),
    ("mandatory death penalty life convict", "sc:1983:mithu"),
    ("parliament power to alter constitutional fundamentals", "sc:1973:kesavananda"),
    ("online speech vagueness intermediary takedown", "sc:2015:shreya-singhal"),
    ("police arrest notice safeguards seven year offences", "sc:2014:arnesh-kumar"),
    ("certificate requirement for digital printout evidence", "sc:2020:arjun-khotkar"),
    ("bankruptcy creditor equality promoter bar", "sc:2019:swiss-ribbons"),
    ("decriminalization same sex adult intimacy", "sc:2018:navtej-johar"),
    ("criminalization of extra marital affair struck down", "sc:2018:joseph-shine"),
    ("travel document seizure due process hearing", "sc:1978:maneka-gandhi"),
    ("sexual harassment prevention committee at office", "sc:1997:vishaka"),
    ("governor dismissal of state cabinet floor test", "sc:1994:bommai"),
    ("custodial interrogation torture arrest guidelines", "sc:1997:dk-basu"),
    ("compulsory registration of police complaint cognizable crime", "sc:2014:lalita-kumari"),
    ("presumption of innocence pretrial detention rule", "sc:2011:arnab-bail"),
    ("third gender identity welfare recognition", "sc:2014:nalsa"),
    ("instantaneous unilateral divorce invalidation", "sc:2017:shayara-bano"),
    ("industrial water pollution compensation ecological harm", "sc:1996:vellore-citizens"),
    ("spousal financial support after divorce", "sc:1985:shah-bano"),
    ("compulsory elementary education children right", "constitution:art:21a"),
    ("direct supreme court writ petition fundamental rights", "constitution:art:32"),
    ("dismissal of civil suit at threshold lacking cause", "cpc:o7-r11"),
    ("interim stay order preventing property sale pending suit", "cpc:o39-r1"),
    ("bounced bank cheque criminal prosecution", "niact:138"),
    ("builder flat possession delay compensation refund", "cpa:2019:deficiency"),
    ("quashing false criminal case high court inherent power", "bnss:528"),
    ("trading stocks using confidential corporate news", "sebi:insider"),
)


@dataclass(frozen=True)
class BenchmarkResult:
    model_name: str
    dim: int
    recall_at_3: float
    mrr_at_10: float
    warm_p50_ms: float
    warm_p95_ms: float
    cold_load_ms: float
    notes: str = ""


class _FastEmbedBenchmarkAdapter:
    """Thin benchmark wrapper supporting both native and custom-registered fastembed models."""

    def __init__(self, model_name: str, *, query_prefix: str = "", doc_prefix: str = "") -> None:
        from fastembed import TextEmbedding

        self.model_name = model_name
        self.query_prefix = query_prefix
        self.doc_prefix = doc_prefix

        if model_name == "intfloat/multilingual-e5-small":
            supported = {m["model"] for m in TextEmbedding.list_supported_models()}
            if model_name not in supported:
                from fastembed.common.model_description import ModelSource, PoolingType

                TextEmbedding.add_custom_model(
                    model=model_name,
                    pooling=PoolingType.MEAN,
                    normalization=True,
                    sources=ModelSource(hf="intfloat/multilingual-e5-small"),
                    dim=384,
                    model_file="onnx/model.onnx",
                    description="Multilingual E5 small (384-dim ONNX)",
                    license="mit",
                    size_in_gb=0.47,
                    additional_files=["onnx/sentencepiece.bpe.model"],
                )

        t0 = time.perf_counter()
        self._model = TextEmbedding(model_name=model_name)
        self.cold_load_ms = (time.perf_counter() - t0) * 1000.0
        probe = list(self._model.embed(["probe"]))[0]
        self.dim = len(probe)

    def embed_docs(self, texts: Sequence[str]) -> list[list[float]]:
        prefixed = [f"{self.doc_prefix}{t}" for t in texts]
        return [[float(x) for x in v] for v in self._model.embed(prefixed)]

    def embed_query(self, text: str) -> list[float]:
        q = f"{self.query_prefix}{text}"
        vec = list(self._model.embed([q]))[0]
        return [float(x) for x in vec]


def _evaluate_provider(
    name: str,
    embed_docs_fn: Any,
    embed_query_fn: Any,
    *,
    dim: int,
    cold_load_ms: float,
    notes: str = "",
) -> BenchmarkResult:
    doc_ids = [d["doc_id"] for d in BENCHMARK_DOCS]
    doc_texts = [f"{d['title']}\n{d['text']}" for d in BENCHMARK_DOCS]
    doc_vecs = embed_docs_fn(doc_texts)

    # Warmup query embedding
    _ = embed_query_fn(BENCHMARK_QUERIES[0][0])

    recalls_3: list[float] = []
    mrrs_10: list[float] = []
    latencies_ms: list[float] = []

    for query, expected_id in BENCHMARK_QUERIES:
        t0 = time.perf_counter()
        q_vec = embed_query_fn(query)
        scored = sorted(
            (
                (cosine_similarity(q_vec, d_vec), did)
                for did, d_vec in zip(doc_ids, doc_vecs, strict=True)
            ),
            key=lambda pair: pair[0],
            reverse=True,
        )
        dt_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(dt_ms)

        top_ids = [did for _, did in scored[:10]]
        recalls_3.append(1.0 if expected_id in top_ids[:3] else 0.0)
        mrr = 0.0
        for rank, did in enumerate(top_ids, start=1):
            if did == expected_id:
                mrr = 1.0 / rank
                break
        mrrs_10.append(mrr)

    sorted_lat = sorted(latencies_ms)
    p95_idx = min(len(sorted_lat) - 1, math.ceil(0.95 * len(sorted_lat)) - 1)
    return BenchmarkResult(
        model_name=name,
        dim=dim,
        recall_at_3=sum(recalls_3) / len(recalls_3),
        mrr_at_10=sum(mrrs_10) / len(mrrs_10),
        warm_p50_ms=statistics.median(sorted_lat),
        warm_p95_ms=sorted_lat[p95_idx],
        cold_load_ms=cold_load_ms,
        notes=notes,
    )


def run_benchmark() -> list[BenchmarkResult]:
    results: list[BenchmarkResult] = []

    t0 = time.perf_counter()
    hashed = HashedNgramEmbeddingProvider(dim=256)
    hashed_cold = (time.perf_counter() - t0) * 1000.0
    results.append(
        _evaluate_provider(
            "HashedNgramEmbeddingProvider",
            hashed.embed,
            hashed.embed_query,
            dim=256,
            cold_load_ms=hashed_cold,
            notes="Pure-Python n-gram + synonym baseline (0 MB model)",
        )
    )

    candidates = [
        ("BAAI/bge-small-en-v1.5", "", "", "Quantized ONNX (0.067 GB, MIT)"),
        ("intfloat/multilingual-e5-small", "query: ", "passage: ", "384-dim ONNX (0.47 GB, MIT)"),
    ]
    for model_name, q_pfx, d_pfx, note in candidates:
        try:
            adapter = _FastEmbedBenchmarkAdapter(
                model_name,
                query_prefix=q_pfx,
                doc_prefix=d_pfx,
            )
            results.append(
                _evaluate_provider(
                    model_name,
                    adapter.embed_docs,
                    adapter.embed_query,
                    dim=adapter.dim,
                    cold_load_ms=adapter.cold_load_ms,
                    notes=note,
                )
            )
        except Exception as exc:
            results.append(
                BenchmarkResult(
                    model_name=model_name,
                    dim=384,
                    recall_at_3=0.0,
                    mrr_at_10=0.0,
                    warm_p50_ms=0.0,
                    warm_p95_ms=0.0,
                    cold_load_ms=0.0,
                    notes=f"Skipped/unavailable: {exc}",
                )
            )

    return results


def main() -> int:
    results = run_benchmark()
    print("| Model | Dim | Recall@3 | MRR@10 | Warm p50 (ms) | Warm p95 (ms) | Notes |")
    print("|---|---:|---:|---:|---:|---:|---|")
    for r in results:
        print(
            f"| `{r.model_name}` | {r.dim} | {r.recall_at_3:.3f} | {r.mrr_at_10:.3f} "
            f"| {r.warm_p50_ms:.2f} | {r.warm_p95_ms:.2f} | {r.notes} |"
        )
    print(
        "\nNote on law-ai/InLegalBERT: upstream HuggingFace repo ships PyTorch-only weights "
        "(pytorch_model.bin, 768-dim, no ONNX export), requiring ~1+ GB torch+transformers "
        "runtime and 2x float16 vector storage (~430 MB vs ~215 MB for 280k rows at 384-dim)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
