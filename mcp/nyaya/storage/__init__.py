"""Lazy storage/retrieval/PDF/analytics backend registry (zero import-time I/O)."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import date as Date
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import duckdb

from ..config import Settings, get_settings
from ..exceptions import StorageUnavailable
from ..models import CorpusStatusResponse
from .duckdb_store import DuckDBStore, _sql_literal, build_s3_secret_sql
from .lance_store import LanceStore
from .manifest import CorpusManifest, load_manifest
from .pdf_fetcher import DirectS3PdfFetcher
from .protocols import AnalyticsEngine, CorpusBackend, PdfFetcher, RetrievalEngine
from .sqlite_store import SqliteStore

log = logging.getLogger("nyaya.storage")

DEFAULT_MANIFEST_TTL_S = 600.0

_lock = threading.Lock()
_refresh_lock = threading.Lock()
_backend: CorpusBackend | None = None
_retrieval: RetrievalEngine | None = None
_pdf_fetcher: PdfFetcher | None = None
_analytics: AnalyticsEngine | None = None
_lance: LanceStore | None = None
_duckdb: DuckDBStore | None = None
_cold_settings: Settings | None = None
_manifest: CorpusManifest | None = None
_manifest_fetched_at: float = 0.0


def build_lance_storage_options(settings: Settings) -> dict[str, str]:
    """Build LanceDB/object_store S3 storage_options compatible with Tigris/Railway Buckets."""
    if not settings.has_bucket_config:
        return {}
    storage_opts: dict[str, str] = {}
    if settings.bucket_endpoint:
        raw_ep = settings.bucket_endpoint.strip()
        if "://" not in raw_ep:
            raw_ep = f"https://{raw_ep}"
        parsed = urlsplit(raw_ep)
        netloc = parsed.netloc
        # LanceDB's Rust object_store does not prepend <bucket>. to a custom
        # aws_endpoint under virtual-hosted-style mode, so normalize it here.
        if (
            settings.bucket_url_style == "vhost"
            and settings.bucket_name
            and netloc
            and not netloc.lower().startswith(f"{settings.bucket_name.lower()}.")
        ):
            netloc = f"{settings.bucket_name}.{netloc}"
        endpoint = urlunsplit((parsed.scheme, netloc, parsed.path.rstrip("/"), "", ""))
        storage_opts["aws_endpoint"] = endpoint
        if parsed.scheme.lower() == "http":
            storage_opts["aws_allow_http"] = "true"
    if settings.bucket_access_key_id:
        storage_opts["aws_access_key_id"] = settings.bucket_access_key_id
    if settings.bucket_secret_access_key:
        storage_opts["aws_secret_access_key"] = settings.bucket_secret_access_key
    storage_opts["aws_region"] = settings.bucket_region
    storage_opts["aws_virtual_hosted_style_request"] = (
        "true" if settings.bucket_url_style == "vhost" else "false"
    )
    return storage_opts


def _build_lance(
    settings: Settings,
    *,
    manifest: CorpusManifest | None = None,
) -> LanceStore:
    local_dir = settings.data_dir / "lancedb"
    bucket_uri: str | None = None
    table_bucket_uris: dict[str, str] = {}
    if settings.has_bucket_config and settings.bucket_name:
        if manifest is not None and manifest.lancedb_prefix:
            prefix = manifest.lancedb_prefix.strip().lstrip("/")
            bucket_uri = f"s3://{settings.bucket_name}/{prefix}"
        else:
            bucket_uri = f"s3://{settings.bucket_name}/lancedb"
        if manifest is not None and manifest.lancedb_tables:
            for tbl_name, raw_prefix in manifest.lancedb_tables.items():
                cleaned = str(raw_prefix).strip()
                if not cleaned:
                    continue
                if cleaned.startswith("s3://"):
                    table_bucket_uris[tbl_name] = cleaned
                else:
                    table_bucket_uris[tbl_name] = (
                        f"s3://{settings.bucket_name}/{cleaned.lstrip('/')}"
                    )
    storage_opts = build_lance_storage_options(settings)
    if settings.hybrid_search:
        from ..retrieval.hybrid import EmbeddingProvider, get_default_embedding_provider

        embedder: EmbeddingProvider | None = get_default_embedding_provider(settings)
    else:
        embedder = None
    return LanceStore(
        local_dir=local_dir,
        bucket_uri=bucket_uri,
        table_bucket_uris=table_bucket_uris or None,
        storage_options=storage_opts,
        offline_only=settings.offline_only,
        default_commercial_safe_only=settings.commercial_safe_only,
        embedding_provider=embedder,
    )


def fetch_bucket_manifest(settings: Settings) -> CorpusManifest:
    """Fetch ``s3://{bucket}/current/manifest.json`` via DuckDB ``httpfs`` and cache locally."""
    if not settings.has_bucket_config or not settings.bucket_name:
        raise StorageUnavailable(
            "Bucket configuration is incomplete.",
            degraded_capabilities=["parquet_cold"],
        )
    secret_sql = build_s3_secret_sql(settings)
    if not secret_sql:
        raise StorageUnavailable(
            "Failed to build S3 secret for manifest fetch.",
            degraded_capabilities=["parquet_cold"],
        )

    s3_uri = f"s3://{settings.bucket_name}/current/manifest.json"
    con = duckdb.connect(":memory:")
    try:
        if settings.duckdb_ext_dir is not None:
            con.execute(f"SET extension_directory={_sql_literal(str(settings.duckdb_ext_dir))}")
        con.execute("SET autoinstall_known_extensions=false")
        con.execute("SET autoload_known_extensions=false")
        con.execute("LOAD httpfs")
        con.execute("SET http_timeout=4000")
        con.execute("SET http_retries=2")
        con.execute(secret_sql)
        row = con.execute("SELECT content FROM read_text(?)", [s3_uri]).fetchone()
    finally:
        con.close()

    if not row or not row[0]:
        raise StorageUnavailable(
            f"Empty manifest returned from {s3_uri}",
            degraded_capabilities=["parquet_cold"],
        )
    raw_text = str(row[0])
    manifest = CorpusManifest.model_validate(json.loads(raw_text))

    try:
        settings.cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = settings.cache_dir / "manifest.json"
        tmp_path = settings.cache_dir / "manifest.json.tmp"
        tmp_path.write_text(raw_text, encoding="utf-8")
        tmp_path.replace(cache_path)
    except Exception:
        log.warning("Failed to cache bucket manifest to %s", settings.cache_dir, exc_info=True)

    return manifest


def _load_optional_manifest(settings: Settings) -> CorpusManifest | None:
    for cand in (settings.data_dir / "manifest.json", settings.data_dir / "parquet" / "manifest.json"):
        if cand.is_file():
            try:
                return load_manifest(cand, offline_only=settings.offline_only)
            except Exception:
                log.warning("Failed to load local manifest at %s", cand, exc_info=True)
    if settings.has_bucket_config and not settings.offline_only:
        try:
            return fetch_bucket_manifest(settings)
        except Exception:
            log.warning(
                "Failed to fetch remote manifest from s3://%s/current/manifest.json",
                settings.bucket_name,
                exc_info=True,
            )
    if settings.manifest_url and not settings.offline_only:
        try:
            return load_manifest(settings.manifest_url, offline_only=False)
        except Exception:
            log.warning("Failed to fetch remote manifest from %s", settings.manifest_url, exc_info=True)
    cached = settings.cache_dir / "manifest.json"
    if cached.is_file():
        try:
            return load_manifest(cached, offline_only=settings.offline_only)
        except Exception:
            log.warning("Failed to load cached manifest at %s", cached, exc_info=True)
    return None


def _manifest_ttl_s() -> float:
    raw = os.environ.get("NYAYA_MANIFEST_TTL_S")
    if raw is None or not raw.strip():
        return DEFAULT_MANIFEST_TTL_S
    try:
        val = float(raw.strip())
    except ValueError:
        log.warning("Invalid NYAYA_MANIFEST_TTL_S=%r; using default %.0fs", raw, DEFAULT_MANIFEST_TTL_S)
        return DEFAULT_MANIFEST_TTL_S
    return max(0.0, val)


def _fetch_live_manifest(settings: Settings) -> CorpusManifest | None:
    for cand in (settings.data_dir / "manifest.json", settings.data_dir / "parquet" / "manifest.json"):
        if cand.is_file():
            return load_manifest(cand, offline_only=settings.offline_only)
    if settings.has_bucket_config and not settings.offline_only:
        return fetch_bucket_manifest(settings)
    if settings.manifest_url and not settings.offline_only:
        return load_manifest(settings.manifest_url, offline_only=False)
    return None


def _sync_cold_settings_unlocked(settings: Settings) -> None:
    global _lance, _duckdb, _cold_settings, _manifest, _manifest_fetched_at
    if _cold_settings != settings:
        if _duckdb is not None:
            try:
                _duckdb.close()
            except Exception:
                pass
            _duckdb = None
        if _lance is not None:
            try:
                _lance.close()
            except Exception:
                pass
            _lance = None
        _manifest = None
        _manifest_fetched_at = 0.0
        _cold_settings = settings


def _refresh_manifest_if_due(settings: Settings) -> None:
    """Fetch a fresh remote manifest outside `_lock` when TTL has expired, then swap atomically."""
    global _manifest, _manifest_fetched_at, _duckdb, _lance, _analytics
    with _lock:
        _sync_cold_settings_unlocked(settings)
        cur_manifest = _manifest
        fetched_at = _manifest_fetched_at
    if cur_manifest is None or settings.offline_only:
        return
    if (time.monotonic() - fetched_at) < _manifest_ttl_s():
        return
    if not _refresh_lock.acquire(blocking=False):
        return
    try:
        with _lock:
            if _cold_settings != settings or _manifest is None:
                return
            if (time.monotonic() - _manifest_fetched_at) < _manifest_ttl_s():
                return
            _manifest_fetched_at = time.monotonic()
        try:
            fresh = _fetch_live_manifest(settings)
        except Exception:
            log.warning("Failed to refresh corpus manifest; keeping current manifest.", exc_info=True)
            return
        if fresh is None:
            return
        with _lock:
            if _cold_settings != settings or _manifest is None:
                return
            changed = (
                fresh.release_tag != _manifest.release_tag
                or fresh.generated_at != _manifest.generated_at
            )
            if not changed:
                return
            _manifest = fresh
            if _duckdb is not None:
                old_duck = _duckdb
                new_duck = DuckDBStore(
                    manifest=_manifest,
                    settings=settings,
                    offline_only=settings.offline_only,
                    default_commercial_safe_only=settings.commercial_safe_only,
                )
                _duckdb = new_duck
                if _analytics is old_duck:
                    _analytics = new_duck
                if _retrieval is not None and getattr(_retrieval, "duckdb", None) is old_duck:
                    _retrieval.duckdb = new_duck  # type: ignore[attr-defined]
            if _lance is not None:
                old_lance = _lance
                new_lance = _build_lance(settings, manifest=_manifest)
                _lance = new_lance
                if _retrieval is not None and getattr(_retrieval, "lance", None) is old_lance:
                    _retrieval.lance = new_lance  # type: ignore[attr-defined]
    finally:
        _refresh_lock.release()


def _maybe_refresh_manifest_unlocked(settings: Settings) -> CorpusManifest | None:
    global _manifest, _manifest_fetched_at
    _sync_cold_settings_unlocked(settings)
    if _manifest is None:
        _manifest = _load_optional_manifest(settings)
        _manifest_fetched_at = time.monotonic()
    return _manifest


def _get_duckdb_unlocked(settings: Settings) -> DuckDBStore:
    global _duckdb
    manifest = _maybe_refresh_manifest_unlocked(settings)
    if _duckdb is None:
        _duckdb = DuckDBStore(
            manifest=manifest,
            settings=settings,
            offline_only=settings.offline_only,
            default_commercial_safe_only=settings.commercial_safe_only,
        )
    return _duckdb


def _get_lance_unlocked(settings: Settings) -> LanceStore:
    global _lance
    manifest = _maybe_refresh_manifest_unlocked(settings)
    if _lance is None:
        _lance = _build_lance(settings, manifest=manifest)
    return _lance


def _snapshot_cold_tiers() -> tuple[Any, Any]:
    settings = get_settings()
    _refresh_manifest_if_due(settings)
    with _lock:
        lance = getattr(_retrieval, "lance", None) if _retrieval is not None else None
        if lance is None:
            lance = _get_lance_unlocked(settings)
        duck = _analytics if _analytics is not None else _get_duckdb_unlocked(settings)
    return lance, duck


def get_cold_tier_statuses() -> dict[str, str]:
    """Safely probe cold-tier health statuses (``lance_fts``, ``duckdb_parquet``) without raising."""
    try:
        lance, duck = _snapshot_cold_tiers()
    except Exception:
        return {"lance_fts": "degraded", "duckdb_parquet": "degraded"}

    try:
        lance_health = lance.health() if hasattr(lance, "health") else {"status": "ok"}
        lance_status = str(lance_health.get("status", "degraded"))
    except Exception:
        lance_status = "degraded"

    try:
        duck_health = duck.health() if hasattr(duck, "health") else {"status": "ok"}
        duck_status = str(duck_health.get("status", "degraded"))
    except Exception:
        duck_status = "degraded"

    return {
        "lance_fts": lance_status,
        "duckdb_parquet": duck_status,
    }


def enrich_corpus_status(
    resp: CorpusStatusResponse,
    *,
    commercial_safe_only: bool | None = None,
) -> CorpusStatusResponse:
    """Attach live 3-tier health statuses and roll up bucket manifest counts onto ``resp``."""
    settings: Settings | None = None
    try:
        settings = get_settings()
        cs_only = (
            settings.commercial_safe_only
            if commercial_safe_only is None
            else bool(commercial_safe_only)
        )
    except Exception:
        cs_only = bool(commercial_safe_only)

    resp.retrieval_mode = (
        "hybrid_rrf_graph"
        if (settings is not None and settings.hybrid_search)
        else "lexical_metadata_graph"
    )

    try:
        lance, duck = _snapshot_cold_tiers()
    except Exception:
        lance, duck = None, None

    lance_status = "degraded" if lance is None else "ok"
    if lance is not None:
        try:
            lance_health = lance.health() if hasattr(lance, "health") else {"status": "ok"}
            lance_status = str(lance_health.get("status", "degraded"))
        except Exception:
            lance_status = "degraded"

        if lance_status == "ok":
            try:
                cad_tbl = lance._open_table("cad_debates") if hasattr(lance, "_open_table") else None
                if cad_tbl is not None and hasattr(cad_tbl, "count_rows"):
                    cad_rows = int(cad_tbl.count_rows())
                    if cad_rows > int(getattr(resp.counts, "cad_debates", 0)):
                        resp.counts.cad_debates = cad_rows
            except Exception:
                pass

    duck_status = "degraded" if duck is None else "ok"
    if duck is not None:
        try:
            duck_health = duck.health() if hasattr(duck, "health") else {"status": "ok"}
            duck_status = str(duck_health.get("status", "degraded"))
        except Exception:
            duck_status = "degraded"

        try:
            if hasattr(duck, "manifest_counts"):
                extra_counts = duck.manifest_counts(commercial_safe_only=cs_only)
                for field_name, remote_val in extra_counts.items():
                    current_val = int(getattr(resp.counts, field_name, 0))
                    if remote_val > current_val:
                        setattr(resp.counts, field_name, remote_val)
        except Exception:
            log.warning("Failed to roll up DuckDB manifest counts", exc_info=True)

        try:
            manifest = getattr(duck, "manifest", None)
            datasets = getattr(manifest, "datasets", None) if manifest is not None else None
            if isinstance(datasets, dict):
                trib_ds = datasets.get("tribunal")
                if trib_ds is not None:
                    trib_parts = getattr(trib_ds, "partitions", [])
                    has_forum_parts = any(getattr(p, "forum_code", None) for p in trib_parts)
                    if cs_only and not getattr(trib_ds, "commercial_safe", True):
                        if has_forum_parts:
                            resp.counts.populated_tribunals = 0
                    elif has_forum_parts:
                        resp.counts.populated_tribunals = len(
                            {
                                p.forum_code
                                for p in trib_parts
                                if getattr(p, "rows", 0) > 0 and getattr(p, "forum_code", None)
                            }
                        )
            gen_at = getattr(manifest, "generated_at", None) if manifest is not None else None
            if gen_at:
                m_date = Date.fromisoformat(str(gen_at)[:10])
                if resp.as_of is None or m_date > resp.as_of:
                    resp.as_of = m_date
        except Exception:
            log.warning("Failed to parse DuckDB manifest generated_at", exc_info=True)

    tiers = dict(resp.tiers)
    tiers.setdefault("sqlite_core", "ok")
    tiers["lance_fts"] = lance_status
    tiers["duckdb_parquet"] = duck_status
    resp.tiers = tiers
    return resp


def get_backend() -> CorpusBackend:
    global _backend
    with _lock:
        if _backend is None:
            settings = get_settings()
            _backend = SqliteStore(
                settings.data_dir / "nyaya-core.sqlite",
                default_commercial_safe_only=settings.commercial_safe_only,
            )
        return _backend


def set_backend(backend: CorpusBackend | None) -> None:
    global _backend, _retrieval
    with _lock:
        if _retrieval is not None:
            close_fn = getattr(_retrieval, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
        if _backend is not None and _backend is not backend:
            try:
                _backend.close()
            except Exception:
                pass
        _backend = backend
        _retrieval = None


def get_retrieval() -> RetrievalEngine:
    global _retrieval, _backend
    with _lock:
        settings = get_settings()
        if _retrieval is None:
            from ..retrieval import build_retrieval_engine

            backend = _backend
            if backend is None:
                backend = SqliteStore(
                    settings.data_dir / "nyaya-core.sqlite",
                    default_commercial_safe_only=settings.commercial_safe_only,
                )
                _backend = backend
            _retrieval = build_retrieval_engine(
                settings,
                backend,
                lance=_get_lance_unlocked(settings),
                duckdb=_get_duckdb_unlocked(settings),
            )
        else:
            _maybe_refresh_manifest_unlocked(settings)
        return _retrieval


def set_retrieval(engine: RetrievalEngine | None) -> None:
    global _retrieval
    with _lock:
        if _retrieval is not None and _retrieval is not engine:
            close_fn = getattr(_retrieval, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
        _retrieval = engine


def get_pdf_fetcher() -> PdfFetcher:
    global _pdf_fetcher
    with _lock:
        if _pdf_fetcher is None:
            settings = get_settings()
            _pdf_fetcher = DirectS3PdfFetcher(
                cache_dir=settings.cache_dir,
                offline_only=settings.offline_only,
                enable_ocr=settings.enable_ocr,
                max_pdf_bytes=settings.max_pdf_bytes,
            )
        return _pdf_fetcher


def set_pdf_fetcher(fetcher: PdfFetcher | None) -> None:
    global _pdf_fetcher
    with _lock:
        _pdf_fetcher = fetcher


def get_analytics() -> AnalyticsEngine:
    global _analytics
    with _lock:
        settings = get_settings()
        if _analytics is None:
            _analytics = _get_duckdb_unlocked(settings)
        else:
            _maybe_refresh_manifest_unlocked(settings)
        return _analytics


def set_analytics(analytics: AnalyticsEngine | None) -> None:
    global _analytics
    with _lock:
        _analytics = analytics


def close_all() -> None:
    global _backend, _retrieval, _pdf_fetcher, _analytics, _lance, _duckdb, _cold_settings, _manifest, _manifest_fetched_at
    with _lock:
        for obj in (_retrieval, _backend, _lance, _duckdb, _analytics):
            if obj is not None:
                close_fn = getattr(obj, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
        _backend = None
        _retrieval = None
        _analytics = None
        _lance = None
        _duckdb = None
        _cold_settings = None
        _manifest = None
        _manifest_fetched_at = 0.0


async def aclose_all() -> None:
    global _pdf_fetcher
    fetcher: Any
    with _lock:
        fetcher = _pdf_fetcher
        _pdf_fetcher = None
    if fetcher is not None:
        try:
            await fetcher.aclose()
        except Exception:
            pass
    close_all()
