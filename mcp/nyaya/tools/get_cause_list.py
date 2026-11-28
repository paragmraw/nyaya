"""get_cause_list: search local CauseListStore / Railway Bucket live sync or BYO live docket adapter."""

from __future__ import annotations

import threading
from collections.abc import Sequence
from datetime import date as Date
from typing import Any, Literal

from ..citations import canonicalize_court
from ..config import get_settings
from ..models import CauseListResponse, SourceProvenance
from ..storage import get_backend
from ..storage.cause_list_store import CauseListEntry, CauseListStore, _is_valid_iso_date
from ..storage.live_docket import get_live_docket_adapter
from ._error import structured_errors
from ._util import ensure_framed, parse_optional_date, run_sync

_store_lock = threading.Lock()
_cause_list_store: CauseListStore | None = None


def set_cause_list_store(store: CauseListStore | None) -> None:
    """Override or clear the process-wide CauseListStore (primarily for tests)."""
    global _cause_list_store
    with _store_lock:
        _cause_list_store = store


def get_cause_list_store() -> CauseListStore | None:
    """Return any explicitly configured CauseListStore override."""
    with _store_lock:
        return _cause_list_store


def _entry_provenance(entry: CauseListEntry, *, source_mode: str, fallback_date: Date | None) -> SourceProvenance:
    as_of = fallback_date
    if as_of is None and entry.cause_list_date:
        try:
            as_of = Date.fromisoformat(entry.cause_list_date[:10])
        except ValueError:
            as_of = None
    return SourceProvenance(
        source_id=f"cause_list_{source_mode}",
        source_name=f"Official Cause List ({entry.court or 'Court'})",
        source_url=entry.source_url or "https://www.sci.gov.in",
        license_spdx="IN-S52-1-q",
        commercial_safe=True,
        terms_status="cleared",
        as_of=as_of or Date.today(),
    )


def _frame_entry(entry: CauseListEntry, *, source_mode: str, fallback_date: Date | None) -> CauseListEntry:
    prov = _entry_provenance(entry, source_mode=source_mode, fallback_date=fallback_date)
    doc_base = f"causelist:{entry.court}:{entry.cause_list_date}:{entry.case_number or entry.item_number or 'item'}"

    framed_parties = (
        ensure_framed(entry.parties, doc_id=f"{doc_base}:parties", provenance=prov)
        if entry.parties
        else None
    )
    framed_purpose = (
        ensure_framed(entry.purpose, doc_id=f"{doc_base}:purpose", provenance=prov)
        if entry.purpose
        else None
    )
    framed_bench = (
        ensure_framed(entry.bench, doc_id=f"{doc_base}:bench", provenance=prov)
        if entry.bench
        else None
    )
    framed_judge = (
        ensure_framed(entry.judge, doc_id=f"{doc_base}:judge", provenance=prov)
        if entry.judge
        else None
    )
    framed_advocates = [
        ensure_framed(adv, doc_id=f"{doc_base}:adv{idx}", provenance=prov)
        for idx, adv in enumerate(entry.advocates)
        if adv
    ]

    return entry.model_copy(
        update={
            "parties": framed_parties,
            "purpose": framed_purpose,
            "bench": framed_bench,
            "judge": framed_judge,
            "advocates": framed_advocates,
        }
    )


def _summarize_coverage(entries: Sequence[CauseListEntry]) -> tuple[list[str], str | None]:
    forums: set[str] = set()
    dates: list[str] = []
    for entry in entries:
        raw = entry.court.strip()
        if raw:
            forums.add(canonicalize_court(raw) or raw)
        if _is_valid_iso_date(entry.cause_list_date):
            dates.append(entry.cause_list_date[:10])
    return sorted(forums), (max(dates) if dates else None)


def get_cause_list(
    court: str | None = None,
    date: Date | str | None = None,
    bench: str | None = None,
    judge: str | None = None,
    party: str | None = None,
    advocate: str | None = None,
    case_number: str | None = None,
    cnr: str | None = None,
    live: bool = False,
    limit: int = 25,
) -> CauseListResponse:
    """Search Supreme Court / High Court / Tribunal daily cause lists locally or via BYO live docket adapter."""
    parsed_date = parse_optional_date(date, field="date")
    date_str = parsed_date.isoformat() if parsed_date else None
    clamped_limit = max(1, min(int(limit), 100))

    raw_entries: list[CauseListEntry]
    source_mode: Literal["local", "live"]
    covered_forums: list[str] = []
    latest_date: str | None = None

    if live:
        adapter = get_live_docket_adapter()
        raw_entries = adapter.search_cause_lists(
            court=court,
            date=date_str,
            bench=bench,
            judge=judge,
            party=party,
            advocate=advocate,
            case_number=case_number,
            cnr=cnr,
            limit=clamped_limit,
        )
        source_mode = "live"
        covered_forums, latest_date = _summarize_coverage(raw_entries)
    else:
        source_mode = "local"
        override_store = get_cause_list_store()
        if override_store is not None:
            raw_entries = override_store.search_cause_lists(
                court=court,
                date=date_str,
                bench=bench,
                judge=judge,
                party=party,
                advocate=advocate,
                case_number=case_number,
                cnr=cnr,
                limit=clamped_limit,
            )
            covered_forums = override_store.covered_forums()
            latest_date = override_store.latest_date()
        else:
            settings = get_settings()
            backend = get_backend()
            search_fn = getattr(backend, "search_cause_lists", None)
            backend_entries: list[CauseListEntry] = (
                list(
                    search_fn(
                        court=court,
                        date=date_str,
                        bench=bench,
                        judge=judge,
                        party=party,
                        advocate=advocate,
                        case_number=case_number,
                        cnr=cnr,
                        limit=clamped_limit,
                    )
                )
                if callable(search_fn)
                else []
            )

            store = CauseListStore(data_dir=settings.data_dir, settings=settings)
            bucket_active = settings.has_bucket_config and not settings.offline_only
            use_store = (not callable(search_fn)) or (not backend_entries)
            if not use_store and bucket_active:
                store_latest = store.latest_date()
                _, backend_latest = _summarize_coverage(backend_entries)
                if store_latest is not None and (
                    backend_latest is None or store_latest > backend_latest
                ):
                    use_store = True

            if use_store:
                store_entries = store.search_cause_lists(
                    court=court,
                    date=date_str,
                    bench=bench,
                    judge=judge,
                    party=party,
                    advocate=advocate,
                    case_number=case_number,
                    cnr=cnr,
                    limit=clamped_limit,
                )
                raw_entries = store_entries if store_entries else backend_entries
            else:
                raw_entries = backend_entries

            entry_forums, entry_latest = _summarize_coverage(raw_entries)
            store_forums = store.covered_forums() if (use_store or bucket_active) else []
            store_latest_date = store.latest_date() if (use_store or bucket_active) else None
            covered_forums = sorted(set(entry_forums) | set(store_forums))
            date_candidates = [d for d in (entry_latest, store_latest_date) if d]
            latest_date = max(date_candidates) if date_candidates else None

            if not covered_forums and callable(search_fn):
                probe = list(search_fn(limit=100))
                covered_forums, latest_date = _summarize_coverage(probe)

    framed = [
        _frame_entry(e, source_mode=source_mode, fallback_date=parsed_date)
        for e in raw_entries[:clamped_limit]
    ]
    response_kwargs: dict[str, Any] = {
        "total": len(framed),
        "returned": len(framed),
        "source": source_mode,
        "entries": framed,
    }
    if "covered_forums" in CauseListResponse.model_fields:
        response_kwargs["covered_forums"] = covered_forums
    if "latest_date" in CauseListResponse.model_fields:
        response_kwargs["latest_date"] = latest_date
    return CauseListResponse(**response_kwargs)


def register(mcp: Any) -> None:
    @mcp.tool(
        name="get_cause_list",
        description=(
            "Search daily cause lists across Supreme Court, High Court, and Tribunal feeds by court, "
            "date (YYYY-MM-DD), bench, judge, party, advocate, case_number, or CNR. Set live=True to "
            "query a configured BYO official/licensed live docket endpoint."
        ),
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
            "title": "Search court daily cause lists",
        },
    )
    @structured_errors
    @run_sync
    def _tool(
        court: str | None = None,
        date: str | None = None,
        bench: str | None = None,
        judge: str | None = None,
        party: str | None = None,
        advocate: str | None = None,
        case_number: str | None = None,
        cnr: str | None = None,
        live: bool = False,
        limit: int = 25,
    ) -> CauseListResponse:
        return get_cause_list(
            court=court,
            date=date,
            bench=bench,
            judge=judge,
            party=party,
            advocate=advocate,
            case_number=case_number,
            cnr=cnr,
            live=live,
            limit=limit,
        )
