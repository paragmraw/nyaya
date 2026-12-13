"""BYO live docket adapter protocol & httpx client with strict upstream URL hygiene."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import date as Date
from typing import Any, Protocol, runtime_checkable
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import httpx

from ..exceptions import StorageUnavailable
from ..ingest.lockfile import _BANNED_URI_SUBSTRINGS
from .cause_list_store import CauseListEntry, parse_cause_list_feed

MAX_LIVE_DOCKET_BYTES = 8 * 1024 * 1024
MAX_LIVE_DOCKET_ENTRIES = 5_000
MAX_LIVE_DOCKET_CALLS_PER_MINUTE = 30
_CREDENTIAL_QUERY_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "api-key",
        "key",
        "token",
        "access_token",
        "accesstoken",
        "auth",
        "authorization",
        "secret",
        "client_secret",
        "password",
        "sig",
        "signature",
    }
)


def _redact_url(url: str | None) -> str:
    """Return a URL with userinfo and query/fragment removed (never log secrets)."""
    if not url:
        return "<unset>"
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


class _UpstreamBudget:
    """Process-wide sliding-window budget for live-docket upstream calls."""

    def __init__(self, max_calls: int = MAX_LIVE_DOCKET_CALLS_PER_MINUTE) -> None:
        self.max_calls = max(1, int(max_calls))
        self._times: list[float] = []
        self._lock = threading.Lock()

    def try_acquire(self) -> bool:
        now = time.monotonic()
        with self._lock:
            cutoff = now - 60.0
            self._times = [t for t in self._times if t >= cutoff]
            if len(self._times) >= self.max_calls:
                return False
            self._times.append(now)
            return True


_upstream_budget = _UpstreamBudget()


@runtime_checkable
class LiveDocketAdapter(Protocol):
    """Protocol for user-supplied official/licensed live cause-list & docket adapters."""

    def search_cause_lists(
        self,
        *,
        court: str | None = None,
        date: Date | str | None = None,
        bench: str | None = None,
        judge: str | None = None,
        party: str | None = None,
        advocate: str | None = None,
        case_number: str | None = None,
        cnr: str | None = None,
        limit: int = 25,
    ) -> list[CauseListEntry]: ...


class ByoLiveDocketAdapter:
    """Bring-your-own licensed/official live docket HTTP adapter.

    - Rejects any URL containing banned substrings from ``_BANNED_URI_SUBSTRINGS`` on init.
    - Raises ``StorageUnavailable`` when ``api_url`` or ``api_key`` are unset.
    - Queries the configured endpoint via ``httpx`` when configured.
    """

    def __init__(
        self,
        api_url: str | None = None,
        api_key: str | None = None,
        transport: httpx.BaseTransport | None = None,
        *,
        timeout_s: float = 10.0,
    ) -> None:
        cleaned_url = api_url.strip() if api_url else None
        if cleaned_url:
            lower_url = cleaned_url.lower()
            for banned in _BANNED_URI_SUBSTRINGS:
                if banned in lower_url:
                    raise ValueError(
                        f"Live docket api_url {cleaned_url!r} contains banned upstream {banned!r}."
                    )
            parsed = urlsplit(cleaned_url)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                raise ValueError(
                    f"Live docket api_url {_redact_url(cleaned_url)!r} must be a valid http(s) URL."
                )
            if parsed.username or parsed.password:
                raise ValueError(
                    "Live docket api_url must not embed userinfo credentials; "
                    "pass the bearer token via NYAYA_LIVE_DOCKET_API_KEY."
                )
            cred_params = [
                name
                for name, _ in parse_qsl(parsed.query, keep_blank_values=True)
                if name.strip().lower() in _CREDENTIAL_QUERY_KEYS
            ]
            if cred_params:
                raise ValueError(
                    "Live docket api_url must not embed credential-like query "
                    f"parameters ({', '.join(sorted(set(cred_params)))}); "
                    "pass the bearer token via NYAYA_LIVE_DOCKET_API_KEY."
                )

        self.api_url: str | None = cleaned_url
        self.api_key: str | None = api_key.strip() if api_key else None
        self.transport: httpx.BaseTransport | None = transport
        self.timeout_s = timeout_s

    @property
    def is_configured(self) -> bool:
        return bool(self.api_url and self.api_key)

    def search_cause_lists(
        self,
        *,
        court: str | None = None,
        date: Date | str | None = None,
        bench: str | None = None,
        judge: str | None = None,
        party: str | None = None,
        advocate: str | None = None,
        case_number: str | None = None,
        cnr: str | None = None,
        limit: int = 25,
    ) -> list[CauseListEntry]:
        if not self.api_url or not self.api_key:
            raise StorageUnavailable(
                "Live docket adapter is not configured. Provide NYAYA_LIVE_DOCKET_URL and "
                "NYAYA_LIVE_DOCKET_API_KEY (or pass api_url and api_key) to enable live queries.",
                degraded_capabilities=["live_docket"],
                hint="Use live=False to query the local CauseListStore.",
            )

        params: dict[str, Any] = {"limit": max(1, min(int(limit), 100))}
        if court:
            params["court"] = court
        if date:
            params["date"] = date.isoformat() if isinstance(date, Date) else str(date)[:10]
        if bench:
            params["bench"] = bench
        if judge:
            params["judge"] = judge
        if party:
            params["party"] = party
        if advocate:
            params["advocate"] = advocate
        if case_number:
            params["case_number"] = case_number
        if cnr:
            params["cnr"] = cnr

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }
        safe_url = _redact_url(self.api_url)

        if not _upstream_budget.try_acquire():
            raise StorageUnavailable(
                "Live docket upstream call budget exhausted; retry shortly.",
                degraded_capabilities=["live_docket"],
            )

        deadline = time.monotonic() + max(1.0, float(self.timeout_s))
        try:
            with httpx.Client(
                transport=self.transport,
                follow_redirects=False,
                timeout=httpx.Timeout(
                    connect=min(5.0, self.timeout_s),
                    read=max(1.0, float(self.timeout_s)),
                    write=max(1.0, float(self.timeout_s)),
                    pool=5.0,
                ),
            ) as client:
                with client.stream("GET", self.api_url, params=params, headers=headers) as resp:
                    resp.raise_for_status()
                    cl_raw = resp.headers.get("content-length")
                    if cl_raw is not None:
                        try:
                            if int(cl_raw) > MAX_LIVE_DOCKET_BYTES:
                                raise StorageUnavailable(
                                    "Live docket response exceeded the "
                                    f"{MAX_LIVE_DOCKET_BYTES}-byte safety cap.",
                                    degraded_capabilities=["live_docket"],
                                )
                        except ValueError:
                            pass
                    buf = bytearray()
                    for chunk in resp.iter_bytes():
                        if time.monotonic() > deadline:
                            raise StorageUnavailable(
                                f"Live docket query to {safe_url} exceeded its overall deadline.",
                                degraded_capabilities=["live_docket"],
                            )
                        if len(buf) + len(chunk) > MAX_LIVE_DOCKET_BYTES:
                            raise StorageUnavailable(
                                "Live docket response exceeded the "
                                f"{MAX_LIVE_DOCKET_BYTES}-byte safety cap.",
                                degraded_capabilities=["live_docket"],
                            )
                        buf.extend(chunk)
                data = json.loads(bytes(buf).decode("utf-8", errors="replace"))
        except StorageUnavailable:
            raise
        except httpx.HTTPError as exc:
            raise StorageUnavailable(
                f"Live docket query to {safe_url} failed: {type(exc).__name__}",
                degraded_capabilities=["live_docket"],
            ) from exc
        except (ValueError, json.JSONDecodeError) as exc:
            raise StorageUnavailable(
                f"Live docket endpoint {safe_url} returned invalid JSON: {type(exc).__name__}",
                degraded_capabilities=["live_docket"],
            ) from exc

        # Bound the number of entries BEFORE building pydantic models.
        data = _truncate_feed_entries(data, MAX_LIVE_DOCKET_ENTRIES)
        return parse_cause_list_feed(
            data,
            court=court or "",
            cause_list_date=date,
            bench=bench,
            judge=judge,
            # Never default entry source_url to the operator's configured endpoint.
            source_url="",
        )[: params["limit"]]


def _truncate_feed_entries(data: Any, limit: int) -> Any:
    """Cap the raw feed list before pydantic construction."""
    if isinstance(data, list):
        return data[:limit]
    if isinstance(data, dict):
        for key in ("entries", "results", "data", "cause_list", "items"):
            value = data.get(key)
            if isinstance(value, list):
                bounded = dict(data)
                bounded[key] = value[:limit]
                return bounded
    return data


_adapter_lock = threading.Lock()
_live_adapter: LiveDocketAdapter | None = None


def get_live_docket_adapter() -> LiveDocketAdapter:
    """Return the configured LiveDocketAdapter (lazily reading NYAYA_LIVE_DOCKET_* env vars)."""
    with _adapter_lock:
        if _live_adapter is not None:
            return _live_adapter
        return ByoLiveDocketAdapter(
            api_url=(
                os.environ.get("NYAYA_LIVE_DOCKET_API_URL")
                or os.environ.get("NYAYA_LIVE_DOCKET_URL")
                or None
            ),
            api_key=os.environ.get("NYAYA_LIVE_DOCKET_API_KEY") or None,
        )


def set_live_docket_adapter(adapter: LiveDocketAdapter | None) -> None:
    """Override or clear the process-wide LiveDocketAdapter (primarily for tests)."""
    global _live_adapter
    with _adapter_lock:
        _live_adapter = adapter
