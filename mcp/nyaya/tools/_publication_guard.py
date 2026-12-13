"""Shared publication-ban guard for every tool read path.

The guard deliberately runs :func:`check_publication_ban` on the *whole*
resolved record (or the whole extracted PDF, bounded by the page cap) before a
caller-selected window is built, so a suppression directive that falls outside
the requested page/paragraph range can never be paginated around.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from typing import Any

from ..exceptions import TextUnavailableMetadataOnly
from ..sanitize import PublicationBanResult, check_publication_ban

_MAX_CACHE_ENTRIES = 256
# The cache key is (case_id, text hash, pdf key); the value is the ban result or
# ``None`` when the document could not be scanned (callers must then fail closed).
_DOCUMENT_BAN_CACHE: OrderedDict[tuple[str, str, str], PublicationBanResult | None] = OrderedDict()


def _cache_get(key: tuple[str, str, str]) -> tuple[bool, PublicationBanResult | None]:
    if key in _DOCUMENT_BAN_CACHE:
        _DOCUMENT_BAN_CACHE.move_to_end(key)
        return True, _DOCUMENT_BAN_CACHE[key]
    return False, None


def _cache_put(key: tuple[str, str, str], value: PublicationBanResult | None) -> None:
    _DOCUMENT_BAN_CACHE[key] = value
    _DOCUMENT_BAN_CACHE.move_to_end(key)
    while len(_DOCUMENT_BAN_CACHE) > _MAX_CACHE_ENTRIES:
        _DOCUMENT_BAN_CACHE.popitem(last=False)


def clear_document_ban_cache() -> None:
    """Clear the per-process document ban cache (tests and corpus reloads)."""
    _DOCUMENT_BAN_CACHE.clear()


def record_text(*parts: Any) -> str:
    """Join non-empty record/field fragments for a ban scan, with a hard size bound."""
    chunks = [str(p) for p in parts if p is not None and str(p).strip()]
    if not chunks:
        return ""
    return "\n".join(chunks)[:2_000_000]


def record_ban(
    texts: Iterable[Any] = (),
    metadata: Mapping[str, Any] | None = None,
) -> PublicationBanResult:
    """Check the concatenation of every supplied field for an operative ban."""
    return check_publication_ban(record_text(*texts), metadata)


def assert_record_allowed(
    texts: Iterable[Any] = (),
    metadata: Mapping[str, Any] | None = None,
    *,
    doc_id: str = "",
    label: str = "judgment",
) -> None:
    """Raise :class:`TextUnavailableMetadataOnly` when the record is banned."""
    ban = record_ban(texts, metadata)
    if ban.blocked:
        identifier = f" {doc_id}" if doc_id else ""
        raise TextUnavailableMetadataOnly(
            f"{label.capitalize()}{identifier} is subject to a statutory/judicial "
            f"publication ban ({ban.statute}: {ban.reason}).",
            kind=label,
            metadata={"case_id": doc_id, "statute": ban.statute, "reason": ban.reason}
            if doc_id
            else {"statute": ban.statute, "reason": ban.reason},
            hint=(
                "Operative sealed-cover, in-camera, and s.228A/BNS s.72 "
                "victim-identity suppression orders are excluded."
            ),
        )


def excerpt_allowed(text: str | None, metadata: Mapping[str, Any] | None = None) -> bool:
    """Return False when an excerpt carries an operative suppression directive."""
    if not text:
        return True
    return not check_publication_ban(text, metadata).blocked


async def document_ban(meta: Any) -> PublicationBanResult | None:
    """Return the ban verdict for a judgment's full document, or ``None`` if unscannable.

    The full extracted text is obtained from :class:`DirectS3PdfFetcher` (which
    enforces the 1200-page cap) and the verdict is cached by case id plus text
    hash so repeated window requests never re-scan.
    """
    key = (
        str(getattr(meta, "case_id", "") or ""),
        str(getattr(meta, "text_sha256", "") or ""),
        str(getattr(meta, "pdf_s3_key", "") or ""),
    )
    hit, cached = _cache_get(key)
    if hit:
        return cached

    text: str | None = None
    try:
        from ..storage import get_pdf_fetcher

        fetcher = get_pdf_fetcher()
        text = await fetcher.fetch_document_text(meta)
    except TextUnavailableMetadataOnly:
        # A scanned PDF with no text layer cannot be scanned for a suppression
        # directive; propagate the existing metadata-only refusal (with its OCR
        # hint) instead of treating it as "allowed".
        raise
    except Exception:
        text = None

    result: PublicationBanResult | None
    if not text:
        result = None
    else:
        result = await asyncio.to_thread(
            check_publication_ban, text, getattr(meta, "docket_extra", None)
        )
    _cache_put(key, result)
    return result


async def enforce_document_ban(meta: Any, *, doc_id: str = "") -> bool:
    """Check the full document; return False when it cannot be scanned.

    Raises ``TextUnavailableMetadataOnly`` when a ban is detected. Callers must
    treat a ``False`` return as "metadata only" and never expose document text.
    """
    ban = await document_ban(meta)
    if ban is None:
        return False
    if ban.blocked:
        # The full-document verdict is authoritative even when the metadata
        # snippet is clean, so raise directly instead of re-checking snippets.
        raise TextUnavailableMetadataOnly(
            f"Judgment {doc_id or getattr(meta, 'case_id', '')} is subject to a "
            f"statutory/judicial publication ban ({ban.statute}: {ban.reason}).",
            kind="judgment",
            metadata={
                "case_id": doc_id or str(getattr(meta, "case_id", "") or ""),
                "statute": ban.statute,
                "reason": ban.reason,
            },
            hint=(
                "Operative sealed-cover, in-camera, and s.228A/BNS s.72 "
                "victim-identity suppression orders are excluded."
            ),
        )
    return True
