"""Central input bounds for the Nyaya runtime.

Every externally supplied string, list, offset, limit and cursor is bounded here
so the tool layer, REST layer, parser and storage layer cannot drift apart.
The values are deliberately generous for legitimate legal citations while
keeping every request far below the cost of a full-corpus scan.
"""

from __future__ import annotations

from .exceptions import InvalidFilter

# Free-text queries and filters.
MAX_QUERY_LENGTH = 4096
MAX_FILTER_LENGTH = 256
MAX_IDENTIFIER_LENGTH = 512
MAX_CITATION_LENGTH = 512
MAX_REF_LENGTH = 128
MAX_URL_LENGTH = 2048
MAX_CURSOR_CHARS = 256

# Pagination. Deep pagination is intentionally bounded; callers should refine
# the query instead of walking a result set.
MAX_OFFSET = 10_000
MAX_LIMIT = 100
MAX_BATCH_ITEMS = 20

# Lists.
MAX_COURT_FILTERS = 16
MAX_COURT_ITEM_LENGTH = 64
MAX_ACT_FILTERS = 16

# Citation parsing.
MAX_PARSED_CITATIONS = 200
MAX_CHAIN_REFS = 32
MAX_SCORING_TOKENS = 32

# Citation audit / quote verification.
MAX_CITATIONS = 50
MAX_VERIFY_QUOTES = 10
MAX_VERIFY_QUOTE_LENGTH = 4096

# Response envelopes.
MAX_API_RESULT_CHARS = 262_144
MAX_TOOL_PAYLOAD_CHARS = 262_144


def _label(field: str) -> str:
    return field


def validate_text_length(
    value: str | None,
    max_length: int = MAX_QUERY_LENGTH,
    *,
    field: str = "query",
    required: bool = False,
) -> str:
    """Validate an optional or required user string against ``max_length``."""
    if value is None:
        if required:
            raise InvalidFilter(
                f"{field} is required.",
                kind=field,
                hint=f"Provide a {_label(field)}.",
            )
        return ""
    text = str(value)
    if required and not text.strip():
        raise InvalidFilter(
            f"{field} must not be empty.",
            kind=field,
            hint=f"Provide a {_label(field)}.",
        )
    if len(text) > max_length:
        raise InvalidFilter(
            f"{field} too long ({len(text)} chars); maximum is {max_length}.",
            kind=field,
            hint=f"Shorten {_label(field)} to at most {max_length} characters.",
        )
    return text


def validate_offset(value: int | str | None, *, field: str = "offset") -> int:
    """Validate a pagination offset, rejecting negative or unbounded values."""
    try:
        offset = int(value) if value is not None else 0
    except (TypeError, ValueError):
        raise InvalidFilter(
            f"{field} must be an integer.",
            kind=field,
            hint=f"Use an integer between 0 and {MAX_OFFSET}.",
        ) from None
    if offset < 0 or offset > MAX_OFFSET:
        raise InvalidFilter(
            f"{field} must be between 0 and {MAX_OFFSET}; got {offset}.",
            kind=field,
            hint=f"Use an integer between 0 and {MAX_OFFSET}.",
        )
    return offset


def validate_limit(value: int | str | None, *, field: str = "limit", default: int = 10) -> int:
    """Validate and clamp a page size to ``[1, MAX_LIMIT]``."""
    try:
        limit = int(value) if value is not None else default
    except (TypeError, ValueError):
        raise InvalidFilter(
            f"{field} must be an integer.",
            kind=field,
            hint=f"Use an integer between 1 and {MAX_LIMIT}.",
        ) from None
    if limit < 1:
        raise InvalidFilter(
            f"{field} must be at least 1; got {limit}.",
            kind=field,
            hint=f"Use an integer between 1 and {MAX_LIMIT}.",
        )
    return min(limit, MAX_LIMIT)


def validate_cursor(value: str | None, *, field: str = "cursor") -> str | None:
    if value is None:
        return None
    text = str(value)
    if len(text) > MAX_CURSOR_CHARS:
        raise InvalidFilter(
            f"{field} too long ({len(text)} chars); maximum is {MAX_CURSOR_CHARS}.",
            kind=field,
            hint="Use the cursor returned by a previous page.",
        )
    return text


def validate_string_list(
    values: str | list[str] | None,
    *,
    field: str,
    max_items: int = MAX_COURT_FILTERS,
    max_item_length: int = MAX_COURT_ITEM_LENGTH,
) -> list[str]:
    """Validate and deduplicate a list-valued filter (order preserved)."""
    if values is None:
        return []
    items = [values] if isinstance(values, str) else list(values)
    if len(items) > max_items:
        raise InvalidFilter(
            f"{field} accepts at most {max_items} values; got {len(items)}.",
            kind=field,
            hint=f"Use at most {max_items} values in {field}.",
        )
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        if len(text) > max_item_length:
            raise InvalidFilter(
                f"{field} item too long ({len(text)} chars); maximum is {max_item_length}.",
                kind=field,
                hint=f"Shorten each {field} value to at most {max_item_length} characters.",
            )
        if text not in seen:
            seen.add(text)
            cleaned.append(text)
    return cleaned
