"""Safe HTTP streamer enforcing domain allowlist, CDN/same-site redirects, circuit breaker, size cap & SHA-256."""

from __future__ import annotations

import hashlib
import logging
import random
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

log = logging.getLogger("nyaya.ingest.http")

DEFAULT_USER_AGENT = "NyayaMCP-Ingest/2.2 (+https://github.com/paragmraw/nyaya)"

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_RETRYABLE_EXCEPTIONS = (
    httpx.RemoteProtocolError,
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.ReadError,
)
_ARCHIVE_CDN_RE = re.compile(r"^(?:www\.|ia[a-z0-9-]*(?:\.[a-z0-9-]+)?\.)?archive\.org$")


class SecurityError(RuntimeError):
    """Raised when an upstream fetch violates domain allowlist, redirect, size, or SHA-256 gates."""


class ChecksumMismatchError(SecurityError):
    """Raised when an upstream response fails SHA-256 verification."""


class CircuitOpenError(httpx.TransportError):
    """Raised when a host circuit breaker is open after consecutive upstream failures."""


class RequestBudgetExceeded(httpx.TimeoutException):
    """Raised when a request exceeds its wall-clock deadline or retry-sleep budget.

    This is deliberately *not* retried: the whole point of the budget is to stop
    a hostile or wedged upstream from extending the fetch indefinitely.
    """


_BANNED_HOSTS = frozenset(
    {
        "indiankanoon.org",
        "www.indiankanoon.org",
    }
)


def _is_same_site_www_redirect(initial_host: str, next_host: str) -> bool:
    """Allow same-host and allowlisted apex <-> ``www.`` host transitions only."""
    return (
        next_host == initial_host
        or next_host == f"www.{initial_host}"
        or initial_host == f"www.{next_host}"
    )


def _is_trusted_cdn_host(group: str, host: str) -> bool:
    if group == "hf":
        return (
            host == "huggingface.co"
            or host.endswith(".huggingface.co")
            or host.endswith(".hf.co")
        )
    if group == "dropbox":
        return (
            host in {"dropbox.com", "www.dropbox.com", "dl.dropboxusercontent.com"}
            or host.endswith(".dl.dropboxusercontent.com")
            or host.endswith(".dropboxusercontent.com")
        )
    if group == "archive":
        return host == "archive.org" or bool(_ARCHIVE_CDN_RE.match(host))
    return False


def _is_trusted_cdn_redirect(initial_host: str, next_host: str) -> bool:
    for group in ("hf", "dropbox", "archive"):
        if _is_trusted_cdn_host(group, initial_host) and _is_trusted_cdn_host(group, next_host):
            return True
    return False


def _is_permanent_error(exc: BaseException) -> bool:
    """Return True when an exception wraps a permanent DNS or TLS certificate error."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (socket.gaierror, ssl.SSLCertVerificationError)):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _parse_retry_after(resp: httpx.Response, *, max_seconds: float = 120.0) -> float | None:
    raw = (resp.headers.get("Retry-After") or "").strip()
    if not raw:
        return None
    try:
        secs = float(raw)
        return max(0.0, min(secs, max_seconds))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        secs = (dt - datetime.now(UTC)).total_seconds()
        return max(0.0, min(secs, max_seconds))
    except (TypeError, ValueError, OverflowError):
        return None


class SafeHttpFetcher:
    """Domain-allowlisted pooled HTTP client with circuit breaker, CDN redirects, and SHA-256 verification."""

    is_thread_safe: bool = True

    def __init__(
        self,
        *,
        allowed_domains: Iterable[str],
        max_bytes: int = 5 * 1024 * 1024 * 1024,
        max_redirects: int = 3,
        timeout_s: float = 30.0,
        timeout: httpx.Timeout | None = None,
        connect_timeout_s: float = 10.0,
        write_timeout_s: float = 10.0,
        pool_timeout_s: float = 10.0,
        max_retries: int = 4,
        retry_backoff_s: float = 1.0,
        retry_jitter: float = 0.25,
        # F37: an upstream must not be able to stall the run forever. Every
        # request gets an overall wall-clock deadline (covering connect, body
        # streaming and sleeps), a total budget of retry sleeps, and a cap on
        # any upstream-supplied ``Retry-After``. ``None`` disables the deadline.
        request_deadline_s: float | None = 3600.0,
        retry_budget_s: float = 120.0,
        max_retry_sleep_s: float = 30.0,
        circuit_breaker_threshold: int = 3,
        max_connections: int = 32,
        max_keepalive_connections: int = 16,
        user_agent: str = DEFAULT_USER_AGENT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.allowed_domains = {d.strip().lower() for d in allowed_domains if d.strip()}
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.timeout_s = float(timeout_s)
        self.timeout = timeout or httpx.Timeout(
            connect=min(float(connect_timeout_s), self.timeout_s),
            read=self.timeout_s,
            write=float(write_timeout_s),
            pool=float(pool_timeout_s),
        )
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))
        self.retry_jitter = max(0.0, float(retry_jitter))
        self.request_deadline_s = (
            None if request_deadline_s is None else max(0.1, float(request_deadline_s))
        )
        self.retry_budget_s = max(0.0, float(retry_budget_s))
        self.max_retry_sleep_s = max(0.0, float(max_retry_sleep_s))
        self.circuit_breaker_threshold = int(circuit_breaker_threshold)
        self.user_agent = user_agent
        self._limits = httpx.Limits(
            max_connections=max(1, int(max_connections)),
            max_keepalive_connections=max(0, int(max_keepalive_connections)),
        )
        self._transport = transport
        self._client_lock = threading.RLock()
        self._client: httpx.Client | None = None
        self._cb_lock = threading.Lock()
        self._host_failures: dict[str, int] = {}
        self._open_circuits: set[str] = set()

    def allows_domain(self, host: str) -> bool:
        """Return ``True`` when ``host`` exactly matches an allowlisted domain."""
        return host in self.allowed_domains

    def _get_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.Client(
                    timeout=self.timeout,
                    limits=self._limits,
                    follow_redirects=False,
                    headers={"User-Agent": self.user_agent},
                    transport=self._transport,
                )
            return self._client

    def close(self) -> None:
        """Close the underlying pooled ``httpx.Client``."""
        with self._client_lock:
            if self._client is not None and not self._client.is_closed:
                self._client.close()
            self._client = None

    def __enter__(self) -> SafeHttpFetcher:
        self._get_client()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _check_circuit(self, host: str) -> None:
        if self.circuit_breaker_threshold <= 0:
            return
        with self._cb_lock:
            if host in self._open_circuits:
                raise CircuitOpenError(
                    f"Circuit breaker open for host {host!r} after "
                    f"{self.circuit_breaker_threshold} consecutive failures"
                )

    def _record_host_success(self, host: str) -> None:
        with self._cb_lock:
            self._host_failures[host] = 0

    def _record_host_failure(self, host: str) -> None:
        if self.circuit_breaker_threshold <= 0:
            return
        with self._cb_lock:
            count = self._host_failures.get(host, 0) + 1
            self._host_failures[host] = count
            if count >= self.circuit_breaker_threshold and host not in self._open_circuits:
                self._open_circuits.add(host)
                log.warning(
                    "Tripping circuit breaker for host %s after %d consecutive failures",
                    host,
                    count,
                )

    def _validate_url(self, url: str, *, redirect_from_host: str | None = None) -> str:
        clean = (url or "").strip()
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean):
            raise SecurityError(f"Disallowed non-printable characters in URL {url!r}")
        try:
            parsed = urlsplit(clean)
            parsed.port  # validate non-numeric / out-of-range ports
        except ValueError as exc:
            raise SecurityError(f"Disallowed malformed URL {url!r}: {exc}") from exc
        if parsed.scheme != "https":
            raise SecurityError(f"Disallowed non-HTTPS URL scheme in {url!r}")
        host = (parsed.hostname or "").lower()
        if not host or host in _BANNED_HOSTS:
            raise SecurityError(
                f"Disallowed domain {host!r} in URL {url!r}; allowed={sorted(self.allowed_domains)}"
            )
        if host in self.allowed_domains:
            if redirect_from_host is None:
                return host
            if _is_same_site_www_redirect(redirect_from_host, host) or _is_trusted_cdn_redirect(
                redirect_from_host, host
            ):
                return host
            raise SecurityError(
                f"Cross-domain redirect blocked from {redirect_from_host!r} to {host!r}"
            )
        if redirect_from_host is not None and _is_trusted_cdn_redirect(redirect_from_host, host):
            return host
        raise SecurityError(
            f"Disallowed domain {host!r} in URL {url!r}; allowed={sorted(self.allowed_domains)}"
        )

    def _stream_once(
        self,
        url: str,
        initial_host: str,
        *,
        cap: int,
        expected_sha256: str | None,
        write_chunk: Callable[[bytes], object],
        deadline: float | None = None,
    ) -> str:
        current_url = url
        client = self._get_client()
        for _ in range(self.max_redirects + 1):
            self._raise_if_deadline_exceeded(deadline, current_url)
            with client.stream("GET", current_url) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location")
                    if not location:
                        raise SecurityError(
                            f"Redirect response missing Location header for {current_url!r}"
                        )
                    next_url = urljoin(current_url, location)
                    self._validate_url(next_url, redirect_from_host=initial_host)
                    current_url = next_url
                    continue
                resp.raise_for_status()
                hasher = hashlib.sha256()
                total_bytes = 0
                for chunk in resp.iter_bytes(chunk_size=65536):
                    # A hostile upstream can trickle bytes just under the per-read
                    # timeout indefinitely; enforce the overall request deadline
                    # at each chunk so the fetch cannot stall the run (F37).
                    self._raise_if_deadline_exceeded(deadline, current_url)
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > cap:
                        raise SecurityError(
                            f"Download from {current_url!r} exceeded size cap "
                            f"({total_bytes} > {cap} bytes)"
                        )
                    hasher.update(chunk)
                    write_chunk(chunk)
                actual_sha = hasher.hexdigest()
                if expected_sha256 and actual_sha.lower() != expected_sha256.strip().lower():
                    raise ChecksumMismatchError(
                        f"SHA-256 mismatch for {current_url!r}: "
                        f"expected {expected_sha256}, got {actual_sha}"
                    )
                return actual_sha

        raise SecurityError(f"Exceeded max_redirects ({self.max_redirects}) for {url!r}")

    @staticmethod
    def _raise_if_deadline_exceeded(deadline: float | None, url: str) -> None:
        if deadline is not None and time.monotonic() >= deadline:
            raise RequestBudgetExceeded(
                f"Request deadline exceeded while fetching {url!r}"
            )

    def _compute_backoff(self, attempt: int, *, retry_after: float | None = None) -> float:
        base = self.retry_backoff_s * (2**attempt)
        if base > 0 and self.retry_jitter > 0:
            delay = base * (1.0 + random.uniform(0.0, self.retry_jitter))
        else:
            delay = base
        if retry_after is not None:
            return max(delay, retry_after)
        return delay

    def _stream_with_retry(
        self,
        url: str,
        *,
        expected_sha256: str | None,
        max_bytes: int | None,
        write_chunk: Callable[[bytes], object],
        reset_sink: Callable[[], object],
    ) -> str:
        cap = self.max_bytes if max_bytes is None else max_bytes
        initial_host = self._validate_url(url)
        self._check_circuit(initial_host)
        deadline = (
            None
            if self.request_deadline_s is None
            else time.monotonic() + self.request_deadline_s
        )
        retry_sleep_spent = 0.0

        for attempt in range(self.max_retries + 1):
            self._raise_if_deadline_exceeded(deadline, url)
            reset_sink()
            try:
                digest = self._stream_once(
                    url,
                    initial_host,
                    cap=cap,
                    expected_sha256=expected_sha256,
                    write_chunk=write_chunk,
                    deadline=deadline,
                )
                self._record_host_success(initial_host)
                return digest
            except RequestBudgetExceeded:
                # Budget exhausted: do not retry, surface to the caller so the
                # run can advance to the next artifact.
                self._record_host_failure(initial_host)
                raise
            except SecurityError:
                raise
            except _RETRYABLE_EXCEPTIONS as exc:
                if _is_permanent_error(exc):
                    self._record_host_failure(initial_host)
                    raise
                if attempt >= self.max_retries:
                    self._record_host_failure(initial_host)
                    raise
                delay = self._compute_backoff(attempt)
                log.warning(
                    "Transient HTTP error fetching %s (attempt %d/%d), retrying in %.2fs: %s",
                    url,
                    attempt + 1,
                    self.max_retries + 1,
                    delay,
                    exc,
                )
                retry_sleep_spent = self._sleep_within_budget(
                    delay,
                    deadline=deadline,
                    spent=retry_sleep_spent,
                    url=url,
                )
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                is_retryable = status in _RETRYABLE_STATUS_CODES or 500 <= status < 600
                if not is_retryable:
                    raise
                if attempt >= self.max_retries:
                    self._record_host_failure(initial_host)
                    raise
                retry_after = (
                    _parse_retry_after(
                        exc.response, max_seconds=self.max_retry_sleep_s
                    )
                    if status in (429, 503)
                    else None
                )
                delay = self._compute_backoff(attempt, retry_after=retry_after)
                log.warning(
                    "Transient HTTP %d fetching %s (attempt %d/%d), retrying in %.2fs",
                    status,
                    url,
                    attempt + 1,
                    self.max_retries + 1,
                    delay,
                )
                retry_sleep_spent = self._sleep_within_budget(
                    delay,
                    deadline=deadline,
                    spent=retry_sleep_spent,
                    url=url,
                )

        raise RuntimeError(f"Unreachable retry loop exit for {url!r}")  # pragma: no cover

    def _sleep_within_budget(
        self,
        delay: float,
        *,
        deadline: float | None,
        spent: float,
        url: str,
    ) -> float:
        """Sleep for a retry, bounded by the retry budget and request deadline.

        Returns the updated total of retry sleeps for this request. Raises
        ``RequestBudgetExceeded`` when either budget is exhausted so a hostile
        upstream cannot pin the worker with repeated 429/503 responses (F37).
        """
        remaining_budget = self.retry_budget_s - spent
        if remaining_budget <= 0:
            raise RequestBudgetExceeded(
                f"Retry-sleep budget ({self.retry_budget_s:.0f}s) exhausted for {url!r}"
            )
        capped = min(max(0.0, float(delay)), remaining_budget)
        if deadline is not None:
            remaining_deadline = deadline - time.monotonic()
            if remaining_deadline <= 0:
                raise RequestBudgetExceeded(
                    f"Request deadline exceeded while retrying {url!r}"
                )
            capped = min(capped, remaining_deadline)
        if capped > 0:
            time.sleep(capped)
            spent += capped
        if deadline is not None and time.monotonic() >= deadline:
            raise RequestBudgetExceeded(
                f"Request deadline exceeded while retrying {url!r}"
            )
        return spent

    def fetch_bytes(
        self,
        url: str,
        *,
        expected_sha256: str | None = None,
        max_bytes: int | None = None,
    ) -> bytes:
        buf = bytearray()
        self._stream_with_retry(
            url,
            expected_sha256=expected_sha256,
            max_bytes=max_bytes,
            write_chunk=buf.extend,
            reset_sink=buf.clear,
        )
        return bytes(buf)

    def download_to_file(
        self,
        url: str,
        dest_path: Path,
        *,
        expected_sha256: str | None = None,
        max_bytes: int | None = None,
    ) -> str:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
        try:
            with tmp_path.open("wb") as fh:
                def _reset_file() -> None:
                    fh.seek(0)
                    fh.truncate(0)

                digest = self._stream_with_retry(
                    url,
                    expected_sha256=expected_sha256,
                    max_bytes=max_bytes,
                    write_chunk=fh.write,
                    reset_sink=_reset_file,
                )
            tmp_path.replace(dest_path)
            return digest
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
