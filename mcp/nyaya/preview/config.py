"""Configuration, request/health schemas, and safe Tier-1 guardrail for Nyaya MCP Preview."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse, urlsplit, urlunsplit

from pydantic import BaseModel, Field, field_validator

from ..config import _is_truthy
from ..exceptions import ConfigurationError

DEFAULT_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"
MAX_MESSAGE_CHARS = 16_000
MAX_HISTORY_TURN_CHARS = 16_000


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


_URL_RE = re.compile(r"https?://[^\s\"'<>)]+", re.IGNORECASE)


def scrub_url_secrets(text: str) -> str:
    """Mask URL userinfo credentials and strip query strings from ``text``."""

    def _clean(match: re.Match[str]) -> str:
        raw = match.group(0)
        parts = urlsplit(raw)
        netloc = parts.netloc
        if parts.hostname and (parts.username or parts.password):
            netloc = f"***@{parts.hostname}"
            if parts.port:
                netloc += f":{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))

    return _URL_RE.sub(_clean, text)


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    h = host.strip().lower().strip("[]")
    if h in {"localhost", "::1", "0.0.0.0", "host.docker.internal"}:
        return True
    try:
        import ipaddress

        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def is_nvidia_provider(base_url: str) -> bool:
    """Return True when the configured OpenAI-compatible endpoint targets NVIDIA NIM."""
    parsed = urlparse(base_url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    return host == "nvidia.com" or host.endswith(".nvidia.com")


@dataclass(frozen=True)
class PreviewSettings:
    """Model-agnostic settings for the native FastMCP preview endpoint."""

    api_key: str | None = None
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    temperature: float = 0.1
    max_tokens: int = 6144
    timeout_s: float = 45.0
    turn_budget_s: float = 120.0
    max_history: int = 8
    max_tool_rounds: int = 3
    max_tool_chars: int = 16_000
    per_tool_timeout_s: float = 45.0
    max_total_tool_chars: int = 24_000
    max_context_chars: int = 40_000
    sse_keepalive_s: float = 15.0
    thinking: bool = False

    @property
    def ai_enabled(self) -> bool:
        return bool(self.api_key and self.api_key.strip())

    @property
    def is_nvidia_provider(self) -> bool:
        return is_nvidia_provider(self.base_url)

    @property
    def is_nvidia(self) -> bool:
        return is_nvidia_provider(self.base_url)


@lru_cache(maxsize=1)
def get_preview_settings() -> PreviewSettings:
    """Load preview settings from NYAYA_PREVIEW_* env vars with zero required secrets."""
    api_key = (
        os.environ.get("NYAYA_PREVIEW_API_KEY")
        or os.environ.get("NVIDIA_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or ""
    ).strip() or None
    base_url = (os.environ.get("NYAYA_PREVIEW_BASE_URL") or DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
    parsed_base = urlparse(base_url)
    if parsed_base.scheme.lower() not in {"http", "https"} or not parsed_base.hostname:
        raise ConfigurationError(
            f"NYAYA_PREVIEW_BASE_URL must be an http(s) URL with a valid host, got {base_url!r}"
        )
    if parsed_base.scheme.lower() != "https" and not _is_loopback_host(parsed_base.hostname):
        raise ConfigurationError(
            "NYAYA_PREVIEW_BASE_URL must use https for non-loopback hosts; "
            f"got {base_url!r}"
        )
    model = (os.environ.get("NYAYA_PREVIEW_MODEL") or DEFAULT_MODEL).strip()
    return PreviewSettings(
        api_key=api_key,
        base_url=base_url,
        model=model or DEFAULT_MODEL,
        temperature=_env_float("NYAYA_PREVIEW_TEMPERATURE", 0.1),
        max_tokens=max(1, _env_int("NYAYA_PREVIEW_MAX_TOKENS", 6144)),
        timeout_s=max(1.0, _env_float("NYAYA_PREVIEW_TIMEOUT_S", 45.0)),
        turn_budget_s=max(5.0, _env_float("NYAYA_PREVIEW_TURN_BUDGET_S", 120.0)),
        max_history=max(0, _env_int("NYAYA_PREVIEW_MAX_HISTORY", 8)),
        max_tool_rounds=max(1, _env_int("NYAYA_PREVIEW_MAX_TOOL_ROUNDS", 3)),
        max_tool_chars=max(2000, _env_int("NYAYA_PREVIEW_MAX_TOOL_CHARS", 16_000)),
        per_tool_timeout_s=max(1.0, _env_float("NYAYA_PREVIEW_TOOL_TIMEOUT_S", 45.0)),
        max_total_tool_chars=max(2000, _env_int("NYAYA_PREVIEW_MAX_TOTAL_TOOL_CHARS", 24_000)),
        max_context_chars=max(4000, _env_int("NYAYA_PREVIEW_MAX_CONTEXT_CHARS", 40_000)),
        sse_keepalive_s=max(0.0, _env_float("NYAYA_PREVIEW_SSE_KEEPALIVE_S", 15.0)),
        thinking=bool(_is_truthy(os.environ.get("NYAYA_PREVIEW_THINKING"))),
    )


def reset_preview_settings_cache() -> None:
    """Clear the cached PreviewSettings instance (used by tests)."""
    get_preview_settings.cache_clear()


class HistoryTurn(BaseModel):
    """Single prior conversation turn, safely bounded instead of rejecting on 422."""

    role: Literal["user", "assistant"]
    content: str

    @field_validator("content")
    @classmethod
    def _compact_long_content(cls, value: str) -> str:
        if len(value) <= MAX_HISTORY_TURN_CHARS:
            return value
        suffix = "\n...[truncated]"
        return value[: MAX_HISTORY_TURN_CHARS - len(suffix)] + suffix


class PreviewTurnRequest(BaseModel):
    """Request payload for POST /preview/turn."""

    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    history: list[HistoryTurn] = Field(default_factory=list)
    commercial_safe_only: bool = False

    @field_validator("message")
    @classmethod
    def _require_non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("message must not be blank")
        return value


class PreviewHealthResponse(BaseModel):
    """Response payload for GET /preview/health."""

    status: Literal["healthy", "degraded"]
    ai_enabled: bool
    model: str
    provider_base_url: str
    is_nvidia_provider: bool
    is_nvidia: bool
    tools_loaded: int
    reason: str | None = None


class Intent(StrEnum):
    """Deterministic Tier-1 intent classes (never false-blocks legal queries)."""

    LEGAL = "legal"
    GREETING = "greeting"
    THANKS = "thanks"


_GREETING_RE = re.compile(
    r"^\s*(?:hi|hello+|hey+"
    r"|good\s+(?:morning|afternoon|evening|night)"
    r"|greetings|howdy|yo|sup"
    r"|hi\s+there|hello\s+there"
    r")[\s!.?~]*$",
    re.IGNORECASE,
)

_THANKS_RE = re.compile(
    r"^\s*(?:thanks|thank\s+you|thx|ty"
    r"|great|awesome|perfect|helpful|excellent|wonderful|amazing|brilliant"
    r"|much\s+obliged|appreciate\s+it|very\s+helpful"
    r"|well\s+done|good\s+job|nice\s+work"
    r")[\s!.?]*$",
    re.IGNORECASE,
)

_LEGAL_HINT_RE = re.compile(
    r"\b(?:ipc|bns|crpc|bnss|iea|bsa|cpc|constitution|art(?:icle)?|sec(?:tion)?|"
    r"act|court|judgment|bail|writ|petition|statute|tribunal|sebi|rbi|"
    r"citation|precedent|amendment|schedule|cnr|insc)\b",
    re.IGNORECASE,
)

_CANNED_RESPONSES: dict[Intent, str] = {
    Intent.GREETING: (
        "Hello! I'm Nyaya, an assistant for Indian law. I can answer questions "
        "about the Constitution of India, IPC, CrPC, CPC, Evidence Act, BNS/BNSS/BSA 2023, "
        "Central and State/UT statutes, regulators (SEBI, RBI), tribunals (NCLT, NCLAT, ITAT), "
        "and Supreme Court and High Court judgments. "
        "Ask me about any provision, section, or case. I'll cite the exact source."
    ),
    Intent.THANKS: "You're welcome! Feel free to ask another question about Indian law.",
}


def classify_tier1(message: str) -> Intent:
    """Fast (<1ms) deterministic greeting/thanks check for <=120-char inputs only."""
    stripped = message.strip()
    if len(stripped) > 120 or _LEGAL_HINT_RE.search(stripped):
        return Intent.LEGAL
    if _GREETING_RE.match(stripped):
        return Intent.GREETING
    if _THANKS_RE.match(stripped):
        return Intent.THANKS
    return Intent.LEGAL


def get_canned_response(intent: Intent) -> str:
    """Return canned prose for non-legal Tier-1 intents."""
    return _CANNED_RESPONSES.get(intent, _CANNED_RESPONSES[Intent.GREETING])
