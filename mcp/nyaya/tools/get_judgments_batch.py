"""get_judgments_batch: fetch up to 20 judgments with publication-ban and OWASP framing enforcement."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from ..exceptions import AmbiguousReference, InvalidFilter, NotFound, NyayaError
from ..models import BatchJudgmentsResponse, JudgmentViewResponse
from ._error import structured_errors
from ._publication_guard import DocumentBanBudget, ban_scan_budget
from ._util import effective_commercial_safe
from .get_judgment import get_judgment

MAX_BATCH_JUDGMENTS = 20
# A single batch must not fan out into unbounded full-document PDF downloads and
# ban scans. Cache hits are free; only this many cold documents are scanned per
# request, and the rest degrade to verified metadata with a clear warning.
MAX_BATCH_PDF_SCANS = 3
BatchViewMode = Literal["overview", "paragraphs", "pages", "docket"]
_ALLOWED_VIEWS = frozenset({"overview", "paragraphs", "pages", "docket"})


async def get_judgments_batch(
    identifiers: list[str],
    view: BatchViewMode = "overview",
    commercial_safe_only: bool = False,
) -> BatchJudgmentsResponse:
    """Fetch up to 20 judgments in one partial-success call, enforcing publication bans & framing."""
    if not identifiers:
        raise InvalidFilter(
            "identifiers must contain at least 1 judgment identifier.",
            kind="batch",
            hint="Pass up to 20 CNRs, neutral citations, AIR/SCC/SCR citations, or case IDs.",
        )
    if len(identifiers) > MAX_BATCH_JUDGMENTS:
        raise InvalidFilter(
            f"Batch size {len(identifiers)} exceeds maximum of {MAX_BATCH_JUDGMENTS} judgments.",
            kind="batch",
            hint=f"Split the request into batches of at most {MAX_BATCH_JUDGMENTS} identifiers.",
        )
    if view == "search_within":
        raise InvalidFilter(
            "view='search_within' is not supported in batch mode because 'within_query' is not a batch parameter.",
            kind="view",
            allowed_values=sorted(_ALLOWED_VIEWS),
            hint="Call get_judgment(identifier=..., view='search_within', within_query=...) for a single judgment instead.",
        )
    if view not in _ALLOWED_VIEWS:
        raise InvalidFilter(
            f"Unsupported view {view!r}.",
            kind="view",
            allowed_values=sorted(_ALLOWED_VIEWS),
        )

    cs_only = effective_commercial_safe(commercial_safe_only)
    results: list[JudgmentViewResponse] = []
    not_found: list[str] = []
    ambiguous: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    # Deduplicate while preserving first-seen order: a repeated identifier must
    # not cost a second cold PDF scan (and concurrent scans would both miss the
    # document-ban cache before either writes its verdict).
    unique_idents: list[str] = []
    seen: set[str] = set()
    for raw_ident in identifiers:
        key = str(raw_ident or "").strip()
        if key in seen:
            continue
        seen.add(key)
        unique_idents.append(raw_ident)

    sem = asyncio.Semaphore(4)

    async def _fetch_one(
        raw_ident: str,
    ) -> tuple[Literal["ok", "not_found", "ambiguous", "error"], Any]:
        ident = str(raw_ident or "").strip()
        if not ident:
            return (
                "error",
                {
                    "identifier": raw_ident,
                    "code": "invalid_filter",
                    "message": "Blank judgment identifier.",
                },
            )
        async with sem:
            try:
                res = await get_judgment(
                    identifier=ident,
                    view=view,
                    commercial_safe_only=cs_only,
                )
                return ("ok", res)
            except NotFound:
                return ("not_found", ident)
            except AmbiguousReference as exc:
                return (
                    "ambiguous",
                    {
                        "identifier": ident,
                        "message": exc.message,
                        "candidates": exc.candidates,
                    },
                )
            except NyayaError as exc:
                err_dict = exc.to_dict()
                err_dict["identifier"] = ident
                return ("error", err_dict)

    # One shared cold-PDF scan budget for the whole request. Cache hits are
    # free; only the first few cache-miss documents are downloaded and scanned,
    # and the rest degrade to verified metadata with a clear warning.
    budget = DocumentBanBudget(MAX_BATCH_PDF_SCANS)
    with ban_scan_budget(budget):
        outcomes = await asyncio.gather(
            *(_fetch_one(raw_ident) for raw_ident in unique_idents)
        )
    for kind, payload in outcomes:
        if kind == "ok":
            results.append(payload)
        elif kind == "not_found":
            not_found.append(payload)
        elif kind == "ambiguous":
            ambiguous.append(payload)
        else:
            errors.append(payload)

    return BatchJudgmentsResponse(
        total_requested=len(identifiers),
        returned=len(results),
        view=view,
        results=results,
        not_found=not_found,
        ambiguous=ambiguous,
        errors=errors,
    )


def register(mcp: Any) -> None:
    @mcp.tool(
        name="get_judgments_batch",
        description=(
            "Fetch up to 20 judgments (overview, paragraphs, pages, or docket views) in a single "
            "partial-success call; search_within is not supported in batch mode. At most 3 cold "
            "PDF ban scans run per batch (MAX_BATCH_PDF_SCANS = 3); cache hits are free and "
            "remaining uncached items degrade to verified metadata with a warning. Enforces "
            "statutory/judicial publication bans (check_publication_ban) and OWASP <corpus_text> "
            "framing on every excerpt and snippet."
        ),
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
            "title": "Batch fetch judgments",
        },
    )
    @structured_errors
    async def _tool(
        identifiers: list[str],
        view: BatchViewMode = "overview",
        commercial_safe_only: bool = False,
    ) -> BatchJudgmentsResponse:
        return await get_judgments_batch(
            identifiers=identifiers,
            view=view,
            commercial_safe_only=commercial_safe_only,
        )
