"""In-process FastMCP 15-tool discovery, execution, balanced pruning, and UI summaries."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from fastmcp import FastMCP

from ..tools._util import effective_commercial_safe

_CORPUS_OPEN_RE = re.compile(r"<corpus_text\b[^>]*>\n?", re.IGNORECASE)
_CORPUS_CLOSE_RE = re.compile(r"\n?</corpus_text\b[^>]*>", re.IGNORECASE)
_SNIPPET_CHARS = 300


def strip_corpus_tags(text: str) -> str:
    """Remove all ``<corpus_text ...>...</corpus_text>`` wrappers if present."""
    text = _CORPUS_OPEN_RE.sub("", text)
    return _CORPUS_CLOSE_RE.sub("", text)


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
    """Ensure tool output sent to the synthesis LLM is enclosed in outer ``<corpus_text>``."""
    stripped = text.strip()
    opens = _CORPUS_OPEN_RE.findall(stripped)
    closes = _CORPUS_CLOSE_RE.findall(stripped)
    if (
        len(opens) == 1
        and len(closes) == 1
        and _CORPUS_OPEN_RE.match(stripped) is not None
        and stripped.lower().endswith("</corpus_text>")
    ):
        return text
    inner = strip_corpus_tags(text)
    return f"<corpus_text>\n{inner}\n</corpus_text>"


def _truncate_balanced(text: str, limit: int) -> str:
    """Truncate text to ``<= limit`` chars while preserving balanced ``<corpus_text>`` tags."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    m_open = _CORPUS_OPEN_RE.search(text)
    m_close = _CORPUS_CLOSE_RE.search(text)
    if m_open is not None and m_close is not None:
        open_tag = m_open.group(0).rstrip("\n")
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
        data[active_key] = items
        serialized = json.dumps(data, ensure_ascii=False, default=str)
        if len(serialized) <= max_chars:
            return serialized

        # Pop trailing items while keeping hit 0 intact unless hit 0 alone exceeds budget.
        while len(items) > 1 and len(serialized) > max_chars:
            items.pop()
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
            return strip_corpus_tags(f"{code}: {msg}".strip(": "))
        summarizer = _TOOL_SUMMARIZERS.get(tool_name)
        if summarizer is not None:
            try:
                return strip_corpus_tags(summarizer(data))
            except Exception:
                pass
    raw = json.dumps(data, ensure_ascii=False, default=str) if not isinstance(data, str) else data
    clean = strip_corpus_tags(raw)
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
        try:
            result = await self._mcp.call_tool(name, clean_args)
            raw_json, is_err = _unwrap_tool_result(result)
        except Exception as exc:
            raw_json = {"error": {"code": "tool_error", "message": str(exc)}}
            is_err = True
        duration_ms = round((time.monotonic() - t0) * 1000.0, 1)

        raw_text = (
            raw_json
            if isinstance(raw_json, str)
            else json.dumps(raw_json, ensure_ascii=False, default=str)
        )
        model_text = wrap_corpus_for_model(
            prune_for_model(raw_text, name, max_chars=self._max_tool_chars)
        )
        summary = summarize_tool_result(name, raw_json)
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
        if dedup_cache is not None:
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
