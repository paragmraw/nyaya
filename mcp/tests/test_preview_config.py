"""Tests for nyaya.preview.config: settings, schemas, and safe Tier-1 guardrail."""

from __future__ import annotations

import pytest
from pydantic import ValidationError


def test_long_fact_pattern_16k_accepted_and_never_false_blocked() -> None:
    from nyaya.preview.config import Intent, PreviewTurnRequest, classify_tier1

    long_msg = (
        "My client faces wrongful restraint and cheating under IPC s. 420 involving a doctor. "
        "Advise on how to make a bail application and first amendment comparison. "
        + ("Detailed factual background. " * 450)
    )
    assert 4000 < len(long_msg) <= 16000
    req = PreviewTurnRequest(message=long_msg)
    assert len(req.message) == len(long_msg)
    assert classify_tier1(long_msg) == Intent.LEGAL
    assert classify_tier1("hi") == Intent.GREETING
    assert classify_tier1("hello there!") == Intent.GREETING
    assert classify_tier1("thank you!") == Intent.THANKS
    assert classify_tier1("What is the weather and doctor recipe?") == Intent.LEGAL


def test_blank_or_over_16k_message_rejected() -> None:
    from nyaya.preview.config import PreviewTurnRequest

    with pytest.raises(ValidationError):
        PreviewTurnRequest(message="   ")
    with pytest.raises(ValidationError):
        PreviewTurnRequest(message="x" * 16_001)


def test_history_turn_over_16000_chars_compacts_instead_of_422() -> None:
    from nyaya.preview.config import MAX_HISTORY_TURN_CHARS, PreviewTurnRequest

    long_reply = "A" * 18_500
    req = PreviewTurnRequest(
        message="Follow up on BNSS s. 531",
        history=[{"role": "assistant", "content": long_reply}],  # type: ignore[list-item]
    )
    assert len(req.history[0].content) <= MAX_HISTORY_TURN_CHARS
    assert req.history[0].content.endswith("...[truncated]")


def test_preview_settings_zero_secrets_and_env_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from nyaya.preview.config import (
        get_preview_settings,
        is_nvidia_provider,
        reset_preview_settings_cache,
    )

    for k in (
        "NYAYA_PREVIEW_API_KEY",
        "NVIDIA_API_KEY",
        "OPENAI_API_KEY",
        "NYAYA_PREVIEW_BASE_URL",
        "NYAYA_PREVIEW_MODEL",
        "NYAYA_PREVIEW_TIMEOUT_S",
        "NYAYA_PREVIEW_TURN_BUDGET_S",
        "NYAYA_PREVIEW_MAX_TOOL_ROUNDS",
        "NYAYA_PREVIEW_TOOL_TIMEOUT_S",
        "NYAYA_PREVIEW_MAX_TOTAL_TOOL_CHARS",
        "NYAYA_PREVIEW_MAX_CONTEXT_CHARS",
    ):
        monkeypatch.delenv(k, raising=False)
    reset_preview_settings_cache()
    s = get_preview_settings()
    assert s.ai_enabled is False
    assert s.turn_budget_s == 120.0
    assert s.timeout_s == 45.0
    assert s.max_tool_rounds == 3
    assert s.max_tool_chars == 16_000
    assert s.per_tool_timeout_s == 45.0
    assert s.max_total_tool_chars == 24_000
    assert s.max_context_chars == 40_000
    assert s.is_nvidia_provider is True

    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-key-1234567890")
    reset_preview_settings_cache()
    s_nv = get_preview_settings()
    assert s_nv.ai_enabled is True
    assert s_nv.api_key == "nvapi-test-key-1234567890"
    assert s_nv.is_nvidia_provider is True

    monkeypatch.setenv("NYAYA_PREVIEW_API_KEY", "preview-override")
    monkeypatch.setenv("NYAYA_PREVIEW_BASE_URL", "https://api.openai.com/v1")
    reset_preview_settings_cache()
    s2 = get_preview_settings()
    assert s2.ai_enabled is True
    assert s2.api_key == "preview-override"
    assert s2.is_nvidia_provider is False
    assert is_nvidia_provider("https://integrate.api.nvidia.com/v1") is True
    assert is_nvidia_provider("https://nvidia.com/v1") is True
    assert is_nvidia_provider("https://evilnvidia.com/v1") is False
    assert is_nvidia_provider("javascript:nvidia.com") is False
    assert is_nvidia_provider("http://localhost:11434/v1") is False


def test_preview_base_url_scheme_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    from nyaya.exceptions import ConfigurationError
    from nyaya.preview.config import get_preview_settings, reset_preview_settings_cache

    for bad_url in ("file:///etc/passwd", "javascript:alert(1)", "ftp://example.com/v1", "not-a-url"):
        monkeypatch.setenv("NYAYA_PREVIEW_BASE_URL", bad_url)
        reset_preview_settings_cache()
        with pytest.raises(ConfigurationError):
            get_preview_settings()
    monkeypatch.delenv("NYAYA_PREVIEW_BASE_URL", raising=False)
    reset_preview_settings_cache()
