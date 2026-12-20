"""Opt-in hybrid retrieval: zero-dependency legal n-gram embeddings, OpenAI-compatible
HTTP embeddings, and lexical + vector Reciprocal Rank Fusion (RRF).
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx

logger = logging.getLogger(__name__)

DEFAULT_FASTEMBED_MODEL = "BAAI/bge-small-en-v1.5"
DEFAULT_FASTEMBED_DIM = 384

_FASTEMBED_LOCK = threading.Lock()
_FASTEMBED_SINGLETONS: dict[tuple[str, str | None], Any] = {}


class _QueryEmbeddingCache:
    """Thread-safe LRU cache for query embeddings returning shallow copies."""

    def __init__(self, max_size: int = 256) -> None:
        self._max_size = max(1, int(max_size))
        self._cache: OrderedDict[tuple[str, ...], list[float]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple[str, ...]) -> list[float] | None:
        with self._lock:
            vec = self._cache.get(key)
            if vec is None:
                return None
            self._cache.move_to_end(key)
            return list(vec)

    def put(self, key: tuple[str, ...], vec: Sequence[float]) -> None:
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
            self._cache[key] = [float(x) for x in vec]
            while len(self._cache) > self._max_size:
                self._cache.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._cache)


_QUERY_EMBEDDING_CACHE = _QueryEmbeddingCache(max_size=256)

_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Curated Indian legal synonym / concept clusters for zero-dependency offline recall.
_LEGAL_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("anticipatory bail", "pre arrest bail", "pre-arrest bail", "apprehending arrest", "438", "482"),
    ("murder", "culpable homicide", "homicide", "302", "103"),
    ("cheating", "fraud", "dishonestly inducing", "420", "318"),
    ("defamation", "libel", "slander", "499", "356"),
    ("electronic evidence", "digital record", "electronic record", "65b", "63"),
    ("privacy", "personal liberty", "life and liberty", "article 21", "puttaswamy"),
    ("free speech", "freedom of speech", "expression", "article 19", "19(1)(a)"),
    ("basic structure", "constitutional amendment", "article 368", "kesavananda"),
    ("arbitration", "arbitral award", "arbitral tribunal", "arbitration agreement"),
    ("cheque bounce", "cheque dishonour", "dishonour of cheque", "negotiable instruments", "138"),
    ("quashing", "inherent powers", "abuse of process", "528"),
    ("insolvency", "resolution professional", "cirp", "ibc", "nclt", "nclat", "creditors"),
    ("consumer", "deficiency in service", "unfair trade practice", "ncdrc", "scdrc", "dcdrc"),
    ("dowry death", "cruelty", "498a", "304b", "85", "80"),
    ("maintenance", "alimony", "125", "144"),
    ("income tax", "assessment", "reassessment", "escaped assessment", "143", "147", "148", "270", "279", "280"),
    ("environment", "pollution", "forest", "green tribunal", "ngt"),
)

_SYNONYM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (
        f"__legal_concept_{idx}__",
        re.compile(
            "(?:" + "|".join(rf"\b{re.escape(term)}\b" for term in group) + ")",
            re.IGNORECASE,
        ),
    )
    for idx, group in enumerate(_LEGAL_SYNONYM_GROUPS)
)


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Protocol for dense embedding providers used by opt-in hybrid search."""

    dim: int

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute cosine similarity between two equal-length float vectors."""
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class HashedNgramEmbeddingProvider:
    """Pure-Python hashed word/char n-gram + legal-synonym embedding provider (zero external deps)."""

    def __init__(self, dim: int = DEFAULT_FASTEMBED_DIM, *, include_legal_synonyms: bool = True) -> None:
        if dim <= 0:
            raise ValueError(f"Embedding dimension must be positive, got {dim}.")
        self.dim = int(dim)
        self.include_legal_synonyms = include_legal_synonyms

    def _hash_feature(self, vec: list[float], feature: str, weight: float) -> None:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        val = int.from_bytes(digest, "little", signed=False)
        idx = val % self.dim
        sign = 1.0 if ((val >> 63) & 1) == 0 else -1.0
        vec[idx] += sign * weight

    def _embed_one(self, text: str) -> list[float]:
        cleaned = (text or "").strip().lower()
        if not cleaned:
            return [0.0] * self.dim

        vec = [0.0] * self.dim
        tokens = _TOKEN_RE.findall(cleaned)
        for tok in tokens:
            self._hash_feature(vec, f"w:{tok}", 1.5)
            padded = f"<{tok}>"
            for n in (3, 4, 5):
                if len(padded) >= n:
                    for i in range(len(padded) - n + 1):
                        self._hash_feature(vec, f"c{n}:{padded[i : i + n]}", 0.5)

        for i in range(len(tokens) - 1):
            self._hash_feature(vec, f"bg:{tokens[i]}_{tokens[i + 1]}", 1.2)

        if self.include_legal_synonyms:
            for concept_tag, pattern in _SYNONYM_PATTERNS:
                if pattern.search(cleaned):
                    self._hash_feature(vec, concept_tag, 2.5)

        norm = math.sqrt(sum(x * x for x in vec))
        if norm == 0.0:
            return [0.0] * self.dim
        return [x / norm for x in vec]

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed_one(text)


class OpenAICompatibleEmbeddingProvider:
    """OpenAI-compatible ``/embeddings`` HTTP embedding client using ``httpx``."""

    def __init__(
        self,
        endpoint: str,
        model: str,
        api_key: str | None = None,
        *,
        dim: int = 1536,
        timeout: float = 15.0,
        client: httpx.Client | None = None,
    ) -> None:
        clean_ep = endpoint.strip().rstrip("/")
        if not clean_ep:
            raise ValueError("Embedding endpoint URL must be non-empty.")
        self.endpoint = clean_ep if clean_ep.endswith("/embeddings") else f"{clean_ep}/embeddings"
        self.model = model.strip()
        if not self.model:
            raise ValueError("Embedding model name must be non-empty.")
        self._api_key = api_key
        self.dim = int(dim)
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout)

    def __repr__(self) -> str:
        return f"OpenAICompatibleEmbeddingProvider(endpoint={self.endpoint!r}, model={self.model!r})"

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        items = [str(t) for t in texts]
        if not items:
            return []
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        resp = self._client.post(
            self.endpoint,
            headers=headers,
            json={"model": self.model, "input": items},
        )
        resp.raise_for_status()
        payload = resp.json()
        data = sorted(payload.get("data") or [], key=lambda d: int(d.get("index", 0)))
        vectors = [[float(x) for x in entry["embedding"]] for entry in data]
        if vectors and vectors[0]:
            self.dim = len(vectors[0])
        return vectors

    def embed_query(self, text: str) -> list[float]:
        cleaned = (text or "").strip()
        if not cleaned:
            return [0.0] * self.dim
        cache_key = (self.endpoint, self.model, cleaned)
        cached = _QUERY_EMBEDDING_CACHE.get(cache_key)
        if cached is not None:
            if cached:
                self.dim = len(cached)
            return cached
        vecs = self.embed([cleaned])
        if not vecs or not vecs[0]:
            return [0.0] * self.dim
        vec = vecs[0]
        _QUERY_EMBEDDING_CACHE.put(cache_key, vec)
        return list(vec)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


def _normalize_vector(vec: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if norm == 0.0:
        return [0.0] * len(vec)
    return [float(x) / norm for x in vec]


class FastEmbedEmbeddingProvider:
    """Lazy-loading, thread-safe ONNX embedding provider backed by ``fastembed``."""

    def __init__(
        self,
        model_name: str = DEFAULT_FASTEMBED_MODEL,
        cache_dir: Path | str | None = None,
        dim: int = DEFAULT_FASTEMBED_DIM,
        *,
        offline_only: bool = False,
    ) -> None:
        clean_model = (model_name or DEFAULT_FASTEMBED_MODEL).strip()
        if not clean_model:
            raise ValueError("FastEmbed model_name must be non-empty.")
        self.model_name = clean_model
        raw_cache = cache_dir if cache_dir is not None else os.environ.get("FASTEMBED_CACHE_PATH")
        self.cache_dir: Path | None = Path(raw_cache) if raw_cache else None
        self.dim = int(dim)
        self.offline_only = bool(offline_only)

    def _cache_roots(self) -> list[Path]:
        if self.cache_dir is not None:
            return [self.cache_dir]
        env_path = os.environ.get("FASTEMBED_CACHE_PATH")
        if env_path:
            return [Path(env_path)]
        return [Path(tempfile.gettempdir()) / "fastembed_cache"]

    def _has_cached_model(self) -> bool:
        model_leaf = self.model_name.split("/")[-1].lower()
        for root in self._cache_roots():
            if not root.is_dir():
                continue
            for path in root.rglob("*.onnx"):
                if model_leaf in str(path).lower():
                    return True
        return False

    def _get_model(self) -> Any:
        cache_key = (self.model_name, str(self.cache_dir) if self.cache_dir is not None else None)
        with _FASTEMBED_LOCK:
            cached = _FASTEMBED_SINGLETONS.get(cache_key)
            if cached is not None:
                return cached
            try:
                from fastembed import TextEmbedding
            except Exception:
                return None

            if self.offline_only and not self._has_cached_model():
                return None

            kwargs: dict[str, Any] = {"model_name": self.model_name}
            if self.cache_dir is not None:
                kwargs["cache_dir"] = str(self.cache_dir)
            try:
                model = TextEmbedding(**kwargs)
            except Exception:
                logger.warning("Failed to initialize FastEmbed model %s", self.model_name, exc_info=True)
                return None
            _FASTEMBED_SINGLETONS[cache_key] = model
            return model

    def is_available(self) -> bool:
        """Return True if ``fastembed`` is importable and the model can be loaded."""
        return self._get_model() is not None

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        items = [str(t or "") for t in texts]
        if not items:
            return []
        model = self._get_model()
        if model is None:
            raise RuntimeError(f"FastEmbed model {self.model_name!r} is unavailable.")

        non_empty_indices = [idx for idx, item in enumerate(items) if item.strip()]
        out: list[list[float]] = [[0.0] * self.dim for _ in items]
        if not non_empty_indices:
            return out

        non_empty_texts = [items[idx] for idx in non_empty_indices]
        raw_vecs = list(model.embed(non_empty_texts))
        for idx, raw_vec in zip(non_empty_indices, raw_vecs, strict=True):
            normed = _normalize_vector([float(x) for x in raw_vec])
            if normed:
                self.dim = len(normed)
            out[idx] = normed
        if any(len(v) != self.dim for v in out):
            out = [v if len(v) == self.dim else [0.0] * self.dim for v in out]
        return out

    def embed_query(self, text: str) -> list[float]:
        cleaned = (text or "").strip()
        if not cleaned:
            return [0.0] * self.dim
        cache_key = (self.model_name, cleaned)
        cached = _QUERY_EMBEDDING_CACHE.get(cache_key)
        if cached is not None:
            if cached:
                self.dim = len(cached)
            return cached
        model = self._get_model()
        if model is None:
            raise RuntimeError(f"FastEmbed model {self.model_name!r} is unavailable.")
        if hasattr(model, "query_embed"):
            raw_vecs = list(model.query_embed(cleaned))
        else:
            raw_vecs = list(model.embed([cleaned]))
        if not raw_vecs:
            return [0.0] * self.dim
        normed = _normalize_vector([float(x) for x in raw_vecs[0]])
        if not normed:
            return [0.0] * self.dim
        self.dim = len(normed)
        _QUERY_EMBEDDING_CACHE.put(cache_key, normed)
        return list(normed)


def get_default_embedding_provider(settings: Any) -> EmbeddingProvider:
    """Resolve the default embedding provider from runtime settings with clean fallback."""
    endpoint = getattr(settings, "embedding_endpoint", None)
    if endpoint:
        return OpenAICompatibleEmbeddingProvider(
            endpoint=str(endpoint),
            model=str(getattr(settings, "embedding_model", None) or "BAAI/bge-m3"),
        )

    model_name = str(getattr(settings, "embedding_model", None) or DEFAULT_FASTEMBED_MODEL)
    offline_only = bool(getattr(settings, "offline_only", False))
    env_cache = os.environ.get("FASTEMBED_CACHE_PATH")
    provider = FastEmbedEmbeddingProvider(
        model_name=model_name,
        cache_dir=env_cache if env_cache else None,
        offline_only=offline_only,
    )
    if provider.is_available():
        return provider
    return HashedNgramEmbeddingProvider()


def fuse_lexical_and_vector_rrf(
    lexical_hits: Sequence[Mapping[str, Any]],
    vector_hits: Sequence[Mapping[str, Any]],
    *,
    id_key: str = "chunk_id",
    k: int = 60,
    alpha: float = 0.5,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Fuse lexical BM25 hits and dense vector hits using weighted Reciprocal Rank Fusion."""
    alpha_clamped = max(0.0, min(1.0, float(alpha)))
    lex_weight = 1.0 - alpha_clamped
    vec_weight = alpha_clamped
    rrf_k = max(1, int(k))

    scores: dict[str, float] = {}
    records: dict[str, dict[str, Any]] = {}

    def _item_id(row: Mapping[str, Any], fallback_idx: int) -> str:
        raw = row.get(id_key) or row.get("doc_id") or row.get("case_id")
        return str(raw) if raw is not None else f"__row_{fallback_idx}"

    for rank, hit in enumerate(lexical_hits, start=1):
        key = _item_id(hit, rank)
        if key not in records:
            records[key] = dict(hit)
        scores[key] = scores.get(key, 0.0) + (lex_weight / (rrf_k + rank))

    for rank, hit in enumerate(vector_hits, start=1):
        key = _item_id(hit, rank)
        if key not in records:
            records[key] = dict(hit)
        scores[key] = scores.get(key, 0.0) + (vec_weight / (rrf_k + rank))

    ordered = sorted(scores.keys(), key=lambda key: scores[key], reverse=True)
    fused: list[dict[str, Any]] = []
    for key in ordered:
        item = records[key]
        item["_rrf_score"] = round(scores[key], 8)
        fused.append(item)
    if limit is not None:
        return fused[: max(1, int(limit))]
    return fused
