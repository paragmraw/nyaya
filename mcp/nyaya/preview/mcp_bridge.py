"""In-process FastMCP 15-tool discovery, execution, balanced pruning, and UI summaries."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from fastmcp import FastMCP

from ..citations import canonicalize_court
from ..sanitize import escape_corpus_delimiters, strip_control_chars
from ..tools._util import effective_commercial_safe

log = logging.getLogger("nyaya.preview.bridge")

_CORPUS_OPEN_TOKEN = "<corpus_text"
_CORPUS_CLOSE_TOKEN = "</corpus_text"
_MAX_TAG_CHARS = 256
_MAX_RECORD_CHARS = 262_144
_SNIPPET_CHARS = 300


def _strip_linear(text: str) -> str:
    """Remove corpus tags with a single linear scan.

    The old regex used ``[^>]*`` followed by a literal ``>``; on a crafted
    string containing many ``<corpus_text`` occurrences and no ``>`` it was
    quadratic. This scanner bounds tag detection to ``_MAX_TAG_CHARS`` and
    treats an unterminated token as literal text, so cost stays O(n).
    """
    if not text:
        return text
    lower = text.lower()
    n = len(text)
    has_open = _CORPUS_OPEN_TOKEN in lower
    has_close = _CORPUS_CLOSE_TOKEN in lower
    if not has_open and not has_close:
        return text
    out: list[str] = []
    i = 0
    while i < n:
        if not has_open:
            o = -1
        else:
            o = lower.find(_CORPUS_OPEN_TOKEN, i)
        if not has_close:
            c = -1
        else:
            c = lower.find(_CORPUS_CLOSE_TOKEN, i)
        if o < 0 and c < 0:
            out.append(text[i:])
            break
        if o < 0:
            nxt, token = c, _CORPUS_CLOSE_TOKEN
        elif c < 0:
            nxt, token = o, _CORPUS_OPEN_TOKEN
        elif o <= c:
            nxt, token = o, _CORPUS_OPEN_TOKEN
        else:
            nxt, token = c, _CORPUS_CLOSE_TOKEN
        out.append(text[i:nxt])
        gt = text.find(">", nxt + len(token), nxt + _MAX_TAG_CHARS)
        if gt < 0:
            # Unterminated tag: emit the literal token and keep scanning.
            out.append(text[nxt : nxt + len(token)])
            i = nxt + len(token)
            continue
        i = gt + 1
        if i < n and text[i] == "\n":
            i += 1
        elif token == _CORPUS_CLOSE_TOKEN and out and out[-1].endswith("\n"):
            out[-1] = out[-1][:-1]
    return "".join(out)


def strip_corpus_tags(text: str) -> str:
    """Remove all ``<corpus_text ...>...</corpus_text>`` wrappers in linear time."""
    return _strip_linear(text)


def strip_corpus_tags_deep(obj: Any) -> Any:
    """Recursively strip ``<corpus_text>`` tags from all string values in JSON-like data."""
    if isinstance(obj, str):
        return strip_corpus_tags(obj)
    if isinstance(obj, list):
        return [strip_corpus_tags_deep(item) for item in obj]
    if isinstance(obj, dict):
        return {k: strip_corpus_tags_deep(v) for k, v in obj.items()}
    return obj


def wrap_corpus_for_model(text: str) -> str:
    """Always strip, sanitize and re-frame tool output sent to the synthesis LLM.

    Re-wrapping is never trusted to the input: attacker-controlled text can copy
    the envelope shape exactly, so every string is stripped, control/BiDi/tag
    characters are removed and fence delimiters are escaped before the outer
    ``<corpus_text>`` envelope is emitted.
    """
    inner = strip_corpus_tags(text)
    inner = escape_corpus_delimiters(strip_control_chars(inner))
    return f"<corpus_text>\n{inner}\n</corpus_text>"


def _truncate_balanced(text: str, limit: int) -> str:
    """Truncate text to ``<= limit`` chars while preserving balanced ``<corpus_text>`` tags."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    lower = text.lower()
    has_open = _CORPUS_OPEN_TOKEN in lower
    has_close = _CORPUS_CLOSE_TOKEN in lower
    if has_open and has_close:
        # Recover the (bounded) opening tag for the balanced wrapper; a missing
        # '>' degrades to the bare envelope below instead of scanning to the end.
        pos = lower.find(_CORPUS_OPEN_TOKEN)
        gt = text.find(">", pos, pos + _MAX_TAG_CHARS)
        open_tag = text[pos : gt + 1].rstrip("\n") if pos >= 0 and gt >= 0 else "<corpus_text"
        inner = strip_corpus_tags(text)
        suffix = "\n…\n</corpus_text>"
        overhead = len(open_tag) + 1 + len(suffix)
        if limit >= overhead:
            budget = limit - overhead
            return f"{open_tag}\n{inner[:budget]}{suffix}"
        bare_open = "<corpus_text>"
        bare_overhead = len(bare_open) + 1 + len(suffix)
        if limit >= bare_overhead:
            budget = limit - bare_overhead
            return f"{bare_open}\n{inner[:budget]}{suffix}"
        if limit <= 1:
            return inner[:limit]
        return inner[: limit - 1] + "…"
    clean = strip_corpus_tags(text)
    if len(clean) <= limit:
        return clean
    if limit <= 1:
        return clean[:limit]
    return clean[: limit - 1] + "…"


_PRUNE_CONFIG: dict[str, dict[str, Any]] = {
    "search_statutes": {
        "list_keys": ("results",),
        "keep_hit_fields": (
            "act",
            "jurisdiction",
            "kind",
            "ref",
            "title",
            "status",
            "replaced_by",
            "bm25_score",
        ),
        "keep_snippet_field": "snippet",
    },
    "browse_statute": {
        "list_keys": ("provisions", "acts", "chapters_or_parts"),
        "keep_hit_fields": (
            "short_name",
            "full_name",
            "jurisdiction",
            "ref",
            "title",
            "status",
            "number",
            "chapter_num",
            "chapter_title",
            "part",
            "kind",
            "provision_count",
        ),
        "keep_snippet_field": "snippet",
    },
    "get_provision_history": {
        "list_keys": ("amendments",),
        "keep_hit_fields": (
            "number",
            "title",
            "year",
            "enactment_date",
            "provisions_affected",
        ),
        "keep_snippet_field": "summary",
    },
    "search_judgments": {
        "list_keys": ("results",),
        "keep_hit_fields": (
            "case_id",
            "cnr",
            "neutral_citation",
            "reporter_citations",
            "title",
            "court",
            "court_tier",
            "bench",
            "decision_date",
            "bench_strength",
            "disposal_nature",
            "authority_level",
            "text_availability",
        ),
        "keep_snippet_field": "snippet",
    },
    "trace_precedent": {
        "list_keys": ("edges",),
        "keep_hit_fields": (
            "direction",
            "bench_comparison",
            "citing_para_num",
            "related_case",
        ),
        "keep_snippet_field": "quoting_excerpt",
    },
}

_FALLBACK_LIST_KEYS = (
    "results",
    "provisions",
    "acts",
    "chapters_or_parts",
    "amendments",
    "edges",
    "links",
    "entries",
    "findings",
    "buckets",
)


def _condense_hit(hit: Any, keep_fields: tuple[str, ...], snippet_field: str) -> Any:
    if not isinstance(hit, dict):
        return hit
    out = {k: hit[k] for k in keep_fields if k in hit}
    snippet = hit.get(snippet_field)
    if isinstance(snippet, str):
        out[snippet_field] = _truncate_balanced(snippet, _SNIPPET_CHARS)
    return out


def _shrink_large_strings(node: Any, str_cap: int) -> Any:
    if isinstance(node, str):
        return _truncate_balanced(node, str_cap)
    if isinstance(node, list):
        return [_shrink_large_strings(item, str_cap) for item in node]
    if isinstance(node, dict):
        return {k: _shrink_large_strings(v, str_cap) for k, v in node.items()}
    return node


def prune_for_model(raw_text: str, tool_name: str, *, max_chars: int = 16_000) -> str:
    """Structure-aware JSON pruning keeping hit 0 intact and ``<corpus_text>`` tags balanced."""
    if len(raw_text) <= max_chars:
        return raw_text
    stripped = raw_text.strip()
    if len(stripped) <= max_chars:
        return stripped

    if not stripped.startswith("{"):
        return _truncate_balanced(stripped, max_chars)

    try:
        data = json.loads(stripped)
    except (json.JSONDecodeError, TypeError):
        return _truncate_balanced(stripped, max_chars)

    if not isinstance(data, dict):
        return _truncate_balanced(stripped, max_chars)

    cfg = _PRUNE_CONFIG.get(tool_name)
    list_keys: tuple[str, ...] = tuple(cfg["list_keys"]) if cfg else _FALLBACK_LIST_KEYS
    active_key: str | None = None
    items: list[Any] | None = None
    for candidate in list_keys:
        val = data.get(candidate)
        if isinstance(val, list) and val:
            active_key = candidate
            items = list(val)
            break

    if active_key is not None and items is not None:
        if cfg and len(items) > 1:
            keep_fields: tuple[str, ...] = cfg["keep_hit_fields"]
            snippet_field: str = cfg["keep_snippet_field"]
            items = [items[0], *(_condense_hit(h, keep_fields, snippet_field) for h in items[1:])]
        # Bound list length and per-item string size BEFORE a single
        # serialization. The previous implementation popped one item and
        # re-serialized the whole list each time (O(n^2) for large findings).
        max_items = max(1, min(len(items), 50))
        if len(items) > max_items:
            items = items[:max_items]
        if items:
            items = [items[0], *(_shrink_large_strings(h, 1000) for h in items[1:])]
        data[active_key] = items
        serialized = json.dumps(data, ensure_ascii=False, default=str)
        if len(serialized) <= max_chars:
            return serialized

    # Fallback: progressively shrink long string fields while preserving valid JSON + balanced tags.
    serialized = stripped
    for cap in (2000, 1000, 400, 150, 50):
        shrunk = _shrink_large_strings(data, cap)
        serialized = json.dumps(shrunk, ensure_ascii=False, default=str)
        if len(serialized) <= max_chars:
            return serialized
        data = shrunk

    return _truncate_balanced(serialized, max_chars)


_TOOL_SUMMARIZERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "search_statutes": lambda d: (
        f"Found {d.get('returned', len(d.get('results', [])))} of "
        f"{d.get('total', 0)} statutory provisions"
    ),
    "get_provision": lambda d: (
        f"{d.get('act', '')} {d.get('ref', '')}: {d.get('title') or 'provision'} "
        f"({(d.get('validity') or {}).get('status', 'in_force')})".strip()
    ),
    "get_provisions_batch": lambda d: (
        f"Batch provisions: {d.get('returned', len(d.get('results', [])))} of "
        f"{d.get('total_requested', 0)} returned"
    ),
    "browse_statute": lambda d: (
        f"Browse ({d.get('mode', 'catalog')}): {d.get('returned', 0)} of {d.get('total', 0)} entries"
    ),
    "compare_provisions": lambda d: (
        f"Comparison ({d.get('mapping_type', 'one_to_one')}): "
        f"{(d.get('source_provision') or {}).get('act', '')} "
        f"{(d.get('source_provision') or {}).get('ref', '')}".strip()
    ),
    "get_provision_history": lambda d: (
        f"History for {d.get('act', 'Constitution')} {d.get('ref') or ''}: "
        f"{len(d.get('amendments', []))} amendments, "
        f"{len(d.get('judicial_validity_events', []))} judicial events".strip()
    ),
    "cross_reference": lambda d: (
        f"Cross-references for {(d.get('source') or {}).get('act', '')} "
        f"{(d.get('source') or {}).get('ref', '')}: "
        f"{d.get('returned', len(d.get('links', [])))} links"
    ),
    "search_judgments": lambda d: (
        f"Found {d.get('returned', len(d.get('results', [])))} of {d.get('total', 0)} judgments"
    ),
    "get_judgment": lambda d: (
        f"{(d.get('card') or {}).get('title', 'Judgment')} ({d.get('view', 'overview')})"
    ),
    "get_judgments_batch": lambda d: (
        f"Batch judgments ({d.get('view', 'overview')}): "
        f"{d.get('returned', len(d.get('results', [])))} of "
        f"{d.get('total_requested', 0)} returned"
    ),
    "trace_precedent": lambda d: (
        f"Precedent trace for {(d.get('target') or {}).get('title', '')}: "
        f"{len(d.get('edges', []))} edges ({d.get('precedent_status', 'unverified_automated')})"
    ),
    "verify_citations": lambda d: f"Verified {len(d.get('findings', []))} citations",
    "judgment_analytics": lambda d: (
        f"Analytics ({d.get('court_tier', 'all')} by {d.get('group_by', '')}): "
        f"{d.get('total_matched', 0)} matched cases"
    ),
    "get_cause_list": lambda d: (
        f"Cause list ({d.get('source', 'local')}): "
        f"{d.get('returned', len(d.get('entries', [])))} of {d.get('total', 0)} entries"
    ),
    "corpus_status": lambda d: (
        f"Corpus status v{d.get('service_version', '2.2.0')} "
        f"({d.get('retrieval_mode', 'lexical_metadata_graph')})"
    ),
}


def summarize_tool_result(tool_name: str, data: Any) -> str:
    """Return a clean human-readable summary with all ``<corpus_text>`` tags stripped."""
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            code = err.get("code", "error")
            msg = err.get("message", "")
            return strip_control_chars(strip_corpus_tags(f"{code}: {msg}".strip(": ")))
        summarizer = _TOOL_SUMMARIZERS.get(tool_name)
        if summarizer is not None:
            try:
                return strip_control_chars(strip_corpus_tags(summarizer(data)))
            except Exception:
                pass
    raw = json.dumps(data, ensure_ascii=False, default=str) if not isinstance(data, str) else data
    clean = strip_control_chars(strip_corpus_tags(raw))
    return clean if len(clean) <= 240 else clean[:239] + "…"


def build_jsonrpc_envelope(
    tc_id: str,
    name: str,
    args: dict[str, Any],
    raw_json: Any,
    *,
    is_error: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build MCP JSON-RPC 2.0 ``tools/call`` request and response envelopes."""
    req_env = {
        "jsonrpc": "2.0",
        "id": tc_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": args},
    }
    resp_env = {
        "jsonrpc": "2.0",
        "id": tc_id,
        "result": {
            "isError": is_error,
            "structuredContent": raw_json,
        },
    }
    return req_env, resp_env


@dataclass(frozen=True)
class ToolCallRecord:
    """Full result record of a single in-process FastMCP tool invocation."""

    id: str
    name: str
    args: dict[str, Any]
    raw_json: Any
    raw_text: str
    model_text: str
    summary: str
    is_error: bool
    duration_ms: float
    jsonrpc_request: dict[str, Any]
    jsonrpc_response: dict[str, Any]


def _unwrap_tool_result(result: Any) -> tuple[Any, bool]:
    is_err = bool(getattr(result, "is_error", False))
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured, is_err
    content = getattr(result, "content", None) or []
    parts: list[str] = []
    for item in content:
        txt = getattr(item, "text", None)
        if isinstance(txt, str):
            parts.append(txt)
    joined = "\n".join(parts).strip()
    if joined.startswith("{") or joined.startswith("["):
        try:
            return json.loads(joined), is_err
        except json.JSONDecodeError:
            pass
    if is_err:
        return {"error": {"code": "tool_error", "message": joined or "Tool execution failed"}}, True
    return {"text": joined}, False


class FastMCPBridge:
    """Bridge exposing all FastMCP tools to OpenAI-compatible tool calling and REST."""

    def __init__(self, mcp: FastMCP, *, max_tool_chars: int = 16_000) -> None:
        self._mcp = mcp
        self._max_tool_chars = max_tool_chars
        self._openai_tools: list[dict[str, Any]] | None = None
        self._doc_list: str = ""
        self._tool_props: dict[str, set[str]] = {}

    async def _ensure_loaded(self) -> None:
        if self._openai_tools is not None:
            return
        fastmcp_tools = await self._mcp.list_tools()
        tools_out: list[dict[str, Any]] = []
        doc_lines: list[str] = []
        props_map: dict[str, set[str]] = {}
        for ft in fastmcp_tools:
            mt = ft.to_mcp_tool()
            schema = dict(mt.inputSchema or {"type": "object", "properties": {}})
            desc = mt.description or ""
            tools_out.append(
                {
                    "type": "function",
                    "function": {
                        "name": mt.name,
                        "description": desc,
                        "parameters": schema,
                    },
                }
            )
            first_sentence = desc.strip().splitlines()[0] if desc.strip() else mt.name
            doc_lines.append(f"- {mt.name}: {first_sentence}")
            raw_props = schema.get("properties")
            props_map[mt.name] = set(raw_props.keys()) if isinstance(raw_props, dict) else set()
        self._openai_tools = tools_out
        self._doc_list = "\n".join(doc_lines)
        self._tool_props = props_map

    async def get_openai_tools(self) -> tuple[list[dict[str, Any]], str]:
        await self._ensure_loaded()
        assert self._openai_tools is not None
        return self._openai_tools, self._doc_list

    async def has_tool(self, name: str) -> bool:
        await self._ensure_loaded()
        return name in self._tool_props

    async def call_tool_logged(
        self,
        tc_id: str,
        name: str,
        args: dict[str, Any],
        *,
        commercial_safe_only: bool = False,
        dedup_cache: dict[str, ToolCallRecord] | None = None,
        timeout_s: float | None = None,
    ) -> ToolCallRecord:
        await self._ensure_loaded()
        clean_args = dict(args)
        tool_props = self._tool_props.get(name, set())
        effective_cs = effective_commercial_safe(
            commercial_safe_only or bool(clean_args.get("commercial_safe_only"))
        )
        if "commercial_safe_only" in tool_props:
            if effective_cs:
                clean_args["commercial_safe_only"] = True
        else:
            clean_args.pop("commercial_safe_only", None)

        cache_key = f"{name}:{json.dumps(clean_args, sort_keys=True, default=str)}"
        if dedup_cache is not None and cache_key in dedup_cache:
            cached = dedup_cache[cache_key]
            req_env, resp_env = build_jsonrpc_envelope(
                tc_id,
                name,
                clean_args,
                cached.raw_json,
                is_error=cached.is_error,
            )
            return replace(
                cached,
                id=tc_id,
                duration_ms=0.0,
                jsonrpc_request=req_env,
                jsonrpc_response=resp_env,
            )

        t0 = time.monotonic()
        is_timeout = False
        try:
            if timeout_s is not None:
                if timeout_s <= 0:
                    raise TimeoutError("tool timeout budget exhausted")
                async with asyncio.timeout(timeout_s):
                    result = await self._mcp.call_tool(name, clean_args)
            else:
                result = await self._mcp.call_tool(name, clean_args)
            raw_json, is_err = _unwrap_tool_result(result)
        except TimeoutError:
            eff_timeout = timeout_s if timeout_s is not None else 0.0
            raw_json = {
                "error": {
                    "code": "tool_timeout",
                    "message": f"Tool {name} timed out after {eff_timeout:.1f}s",
                }
            }
            is_err = True
            is_timeout = True
        except Exception:
            # Never stringify an unexpected exception back to an anonymous
            # caller: internal paths/SQL/upstream URLs stay in the server log.
            log.error(
                "unexpected tool error (tool=%s, call_id=%s)", name, tc_id, exc_info=True
            )
            raw_json = {
                "error": {
                    "code": "tool_error",
                    "message": "Tool execution failed due to an internal error.",
                }
            }
            is_err = True
        duration_ms = round((time.monotonic() - t0) * 1000.0, 1)

        raw_text = (
            raw_json
            if isinstance(raw_json, str)
            else json.dumps(raw_json, ensure_ascii=False, default=str)
        )
        summary = summarize_tool_result(name, raw_json)
        # Bound the record before it is duplicated into raw_json AND
        # jsonrpc_response.structuredContent (and streamed in SSE events).
        if len(raw_text) > _MAX_RECORD_CHARS:
            raw_json = {
                "truncated": True,
                "original_chars": len(raw_text),
                "preview": raw_text[:4096],
            }
            raw_text = json.dumps(raw_json, ensure_ascii=False, default=str)
        model_text = wrap_corpus_for_model(
            prune_for_model(raw_text, name, max_chars=self._max_tool_chars)
        )
        req_env, resp_env = build_jsonrpc_envelope(
            tc_id,
            name,
            clean_args,
            raw_json,
            is_error=is_err,
        )
        rec = ToolCallRecord(
            id=tc_id,
            name=name,
            args=clean_args,
            raw_json=raw_json,
            raw_text=raw_text,
            model_text=model_text,
            summary=summary,
            is_error=is_err,
            duration_ms=duration_ms,
            jsonrpc_request=req_env,
            jsonrpc_response=resp_env,
        )
        if dedup_cache is not None and not is_timeout:
            dedup_cache[cache_key] = rec
        return rec


def get_cached_bridge(
    app: Any,
    mcp: FastMCP,
    *,
    max_tool_chars: int = 16_000,
) -> FastMCPBridge:
    """Return a cached ``FastMCPBridge`` on ``app.state``, keyed by ``max_tool_chars``."""
    cache: dict[int, FastMCPBridge] | None = getattr(app.state, "_mcp_bridges", None)
    if not isinstance(cache, dict):
        cache = {}
        app.state._mcp_bridges = cache
    bridge = cache.get(max_tool_chars)
    if bridge is None or bridge._mcp is not mcp:
        bridge = FastMCPBridge(mcp, max_tool_chars=max_tool_chars)
        cache[max_tool_chars] = bridge
    return bridge


def _clean_text(val: Any, *, max_len: int = 600) -> str:
    if val is None:
        return ""
    text = strip_control_chars(strip_corpus_tags(str(val))).strip()
    text = escape_corpus_delimiters(text)
    text = re.sub(r"\s+", " ", text)
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def _format_validity_warnings(validity: Any, *, replaced_by: Any = None) -> list[str]:
    lines: list[str] = []
    if isinstance(validity, dict):
        status = str(validity.get("status") or "").strip()
        if status and status != "in_force":
            lines.append(f"- **Statutory Validity Warning:** Status is `{status}`.")
        rep = validity.get("replaced_by") or replaced_by
        if isinstance(rep, list) and rep:
            rep_strs = [
                f"{r.get('act', '')} {r.get('ref', '')}".strip()
                for r in rep
                if isinstance(r, dict)
            ]
            rep_strs = [s for s in rep_strs if s]
            if rep_strs:
                lines.append(f"- **Replaced by:** {', '.join(rep_strs)}")
        inv = validity.get("invalidating_judgment")
        if isinstance(inv, dict):
            case_name = _clean_text(inv.get("case_name"), max_len=160)
            cite = _clean_text(inv.get("neutral_citation") or inv.get("citation"), max_len=80)
            effect = _clean_text(inv.get("effect"), max_len=60)
            holding = _clean_text(inv.get("holding_summary"), max_len=280)
            label = " ".join(p for p in (case_name, f"({cite})" if cite else "") if p)
            lines.append(
                f"- **Judicial Invalidation ({effect or 'invalidated'}):** {label}"
                + (f" — {holding}" if holding else "")
            )
        note = _clean_text(validity.get("transitional_note"), max_len=240)
        if note:
            lines.append(f"- **Transitional Note:** {note}")
    elif isinstance(replaced_by, list) and replaced_by:
        rep_strs = [
            f"{r.get('act', '')} {r.get('ref', '')}".strip()
            for r in replaced_by
            if isinstance(r, dict)
        ]
        rep_strs = [s for s in rep_strs if s]
        if rep_strs:
            lines.append(f"- **Replaced by:** {', '.join(rep_strs)}")
    return lines


def _format_provision_block(item: dict[str, Any]) -> list[str]:
    act = _clean_text(item.get("act"), max_len=80)
    ref = _clean_text(item.get("ref"), max_len=80)
    title = _clean_text(item.get("title"), max_len=200)
    body = _clean_text(item.get("text") or item.get("snippet"), max_len=600)
    marker = f" [[act: {act}, ref: {ref}]]" if act and ref else ""
    heading = " ".join(p for p in (act, ref) if p) or "Statutory Provision"
    if title:
        heading = f"{heading}: {title}"
    out = [f"### {heading}"]
    if body:
        out.append(f"{body}{marker}.")
    elif marker:
        out.append(f"Retrieved provision{marker}.")
    status = str(item.get("status") or "").strip()
    if status and status != "in_force" and not isinstance(item.get("validity"), dict):
        out.append(f"- **Statutory Validity Warning:** Status is `{status}`.")
    out.extend(_format_validity_warnings(item.get("validity"), replaced_by=item.get("replaced_by")))
    return out


def _judgment_marker(card: dict[str, Any]) -> str:
    court_code = _clean_text(card.get("court_code"), max_len=40)
    canon_court = canonicalize_court(court_code) if court_code else None
    act_label = canon_court or "judgment"
    neutral = _clean_text(card.get("neutral_citation"), max_len=80)
    reporters = card.get("reporter_citations") or []
    rep0 = ""
    if isinstance(reporters, list):
        for r in reporters:
            cand = _clean_text(r, max_len=80)
            if cand and "[" not in cand and "]" not in cand:
                rep0 = cand
                break
    cnr = _clean_text(card.get("cnr"), max_len=40)
    case_id = _clean_text(card.get("case_id"), max_len=100)
    cite_ref = neutral or rep0 or cnr or case_id
    if not cite_ref or "[" in cite_ref or "]" in cite_ref:
        return ""
    return f"[[act: {act_label}, ref: {cite_ref}]]"


def _format_judgment_block(card: dict[str, Any], excerpts: list[Any] | None = None) -> list[str]:
    title = _clean_text(card.get("title"), max_len=200) or "Judgment"
    neutral = _clean_text(card.get("neutral_citation"), max_len=80)
    reporters = card.get("reporter_citations") or []
    rep_str = ", ".join(_clean_text(r, max_len=80) for r in reporters[:2] if r) if isinstance(reporters, list) else ""
    court = _clean_text(card.get("court") or card.get("court_name"), max_len=120)
    decision_date = _clean_text(card.get("decision_date"), max_len=40)
    marker = _judgment_marker(card)

    cite_label = neutral or rep_str
    heading = f"### {title}" + (f" ({cite_label})" if cite_label else "")
    out = [heading]
    meta_parts = [p for p in (court, decision_date) if p]
    if meta_parts:
        out.append(f"- **Court / Date:** {' | '.join(meta_parts)}")

    snippet = _clean_text(card.get("snippet"), max_len=500)
    excerpt_texts: list[str] = []
    if excerpts:
        for ex in excerpts[:2]:
            if isinstance(ex, dict):
                txt = _clean_text(ex.get("text"), max_len=450)
                if txt:
                    pnum = ex.get("para_num")
                    prefix = f"Para {pnum}: " if pnum is not None else ""
                    excerpt_texts.append(f"{prefix}{txt}")

    summary_text = " ".join(excerpt_texts) if excerpt_texts else snippet
    if summary_text:
        out.append(f"{summary_text} {marker}.".strip())
    elif marker:
        out.append(f"Retrieved judgment {marker}.")
    return out


def build_grounded_corpus_fallback(
    records: list[ToolCallRecord],
    question: str,
    *,
    max_total_chars: int = 16_000,
) -> str:
    """Format a deterministic, citation-grounded Markdown summary from successful MCP tool calls."""
    ok_records = [
        rec
        for rec in records
        if not rec.is_error
        and isinstance(rec.raw_json, dict)
        and "error" not in rec.raw_json
    ]
    q_clean = _clean_text(question, max_len=200)
    sections: list[str] = [
        "## Grounded Legal Sources",
        (
            "> **Note:** Live AI narrative synthesis was temporarily unavailable; "
            "below are the verified primary legal sources retrieved from the Nyaya corpus"
            + (f' for: *"{q_clean}"*.' if q_clean else ".")
        ),
    ]
    disclaimer = "*This is not legal advice; verify citations before filing.*"
    total_len = sum(len(s) + 2 for s in sections) + len(disclaimer) + 2

    for rec in ok_records:
        data = rec.raw_json
        assert isinstance(data, dict)
        name = rec.name
        rec_sections: list[str] = []
        if name == "get_provision":
            rec_sections.extend(_format_provision_block(data))
        elif name == "get_provisions_batch":
            for item in (data.get("results") or [])[:5]:
                if isinstance(item, dict):
                    rec_sections.extend(_format_provision_block(item))
        elif name == "search_statutes":
            hits = (data.get("results") or [])[:5]
            if not hits:
                rec_sections.append(f"### Statute Search ({_clean_text(data.get('query'), max_len=100)})\nNo matching statutory provisions found.")
            for hit in hits:
                if isinstance(hit, dict):
                    rec_sections.extend(_format_provision_block(hit))
        elif name == "compare_provisions":
            src = data.get("source_provision")
            if isinstance(src, dict):
                rec_sections.extend(_format_provision_block(src))
            for tgt in (data.get("target_provisions") or [])[:3]:
                if isinstance(tgt, dict):
                    rec_sections.extend(_format_provision_block(tgt))
            for label, key in (
                ("Comparison Summary", "diff_summary"),
                ("Punishment Delta", "punishment_delta"),
                ("Procedural Delta", "procedural_delta"),
                ("Transitional Rule", "transitional_rule"),
            ):
                val = _clean_text(data.get(key), max_len=400)
                if val:
                    rec_sections.append(f"- **{label}:** {val}")
        elif name == "get_provision_history":
            act = _clean_text(data.get("act"), max_len=80)
            ref = _clean_text(data.get("ref"), max_len=80)
            rec_sections.append(f"### Provision History: {act} {ref}".strip())
            for am in (data.get("amendments") or [])[:5]:
                if isinstance(am, dict):
                    rec_sections.append(
                        f"- **{_clean_text(am.get('title'), max_len=160)}** "
                        f"({_clean_text(am.get('year'), max_len=10)}): "
                        f"{_clean_text(am.get('summary'), max_len=240)}"
                    )
            for inv in (data.get("judicial_validity_events") or [])[:3]:
                if isinstance(inv, dict):
                    rec_sections.extend(_format_validity_warnings({"status": inv.get("effect", "invalidated"), "invalidating_judgment": inv}))
        elif name == "get_judgment":
            card = data.get("card")
            excerpts = data.get("excerpts") if isinstance(data.get("excerpts"), list) else None
            if isinstance(card, dict):
                rec_sections.extend(_format_judgment_block(card, excerpts))
            warn = _clean_text(data.get("warning"), max_len=240)
            if warn:
                rec_sections.append(f"- **Notice:** {warn}")
        elif name == "get_judgments_batch":
            for item in (data.get("results") or [])[:5]:
                if isinstance(item, dict) and isinstance(item.get("card"), dict):
                    ex = item.get("excerpts") if isinstance(item.get("excerpts"), list) else None
                    rec_sections.extend(_format_judgment_block(item["card"], ex))
        elif name == "search_judgments":
            hits = (data.get("results") or [])[:5]
            if not hits:
                rec_sections.append("### Judgment Search\nNo matching judgments found.")
            for card in hits:
                if isinstance(card, dict):
                    rec_sections.extend(_format_judgment_block(card))
        elif name == "trace_precedent":
            target = data.get("target")
            if isinstance(target, dict):
                rec_sections.extend(_format_judgment_block(target))
            pstat = _clean_text(data.get("precedent_status") or "unverified_automated", max_len=60)
            rec_sections.append(f"- **Precedent Status:** `{pstat}` ({len(data.get('edges') or [])} edges)")
        elif name == "verify_citations":
            rec_sections.append("### Citation Audit Findings")
            for f in (data.get("findings") or [])[:8]:
                if isinstance(f, dict):
                    rec_sections.append(
                        f"- `{_clean_text(f.get('raw_citation'), max_len=100)}`: "
                        f"**{_clean_text(f.get('status'), max_len=60)}**"
                    )
        else:
            rec_sections.append(f"### {_clean_text(name, max_len=80)}\n{_clean_text(rec.summary, max_len=400)}")

        if not rec_sections:
            continue
        block_cost = sum(len(s) + 2 for s in rec_sections)
        if total_len + block_cost > max_total_chars:
            if len(sections) <= 2:
                joined_head = "\n\n".join(rec_sections)[: max(200, max_total_chars - total_len)]
                sections.append(joined_head)
            else:
                sections.append("> *Additional retrieved records omitted for brevity.*")
            break
        sections.extend(rec_sections)
        total_len += block_cost

    sections.append(disclaimer)
    return strip_control_chars(strip_corpus_tags("\n\n".join(sections)))
