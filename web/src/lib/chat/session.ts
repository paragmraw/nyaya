// The chat streaming state machine, extracted from the useChat hook so the
// whole turn (fetch, SSE read loop, rAF-batched accumulators, incremental
// citation stripping, tool events, the composing reset, the correction
// rebase, error bookends, stream timeout, and cancel) runs headless against
// injected fakes (node-testable, no React, no DOM).
//
// useChat stays a thin adapter: it owns the message list, history building,
// retry trimming, and persistence, and scopes this machine's patches to the
// streaming assistant bubble.
//
// SSE events consumed (contract: mcp/nyaya/preview/routes.py):
//   meta, status, plan, token, reasoning, tool_start, tool_result,
//   citations, correction, ping, error, done.

import type { ChatCitation, ChatHistoryTurn, ChatMessage, ChatToolEvent } from "../api";
import { humanizeError } from "./errors";
import { parseCitations, stripCitationMarkers } from "./citations";
import { StreamingCitationStripper } from "./citation-stream";
import { createFrameBatcher, parseSseBlock } from "./sse";
import { uid } from "./retry";

export type ChatSessionPatch = Partial<ChatMessage> & { requestId?: string };

// Structural minimum of a fetch Response the machine consumes (the injectable
// fetchFn lets tests hand back fake SSE bodies without the DOM's Response).
export type ChatFetchResult = {
  ok: boolean;
  status?: number;
  statusText?: string;
  headers?: { get(name: string): string | null };
  body?: { getReader(): { read(): Promise<{ done: boolean; value?: Uint8Array }> } };
  json?: () => Promise<unknown>;
};
export type ChatFetch = (input: string, init?: RequestInit) => Promise<ChatFetchResult>;

export type RunParams = {
  message: string;
  history: ChatHistoryTurn[];
  onPatch: (patch: ChatSessionPatch) => void;
  onError: (human: string, rid: string) => void;
};

export type ChatSessionOptions = {
  fetchFn?: ChatFetch;
  raf?: (cb: () => void) => number;
  caf?: (handle: number) => void;
  setTimeoutFn?: (cb: () => void, ms: number) => unknown;
  clearTimeoutFn?: (handle: unknown) => void;
  connectTimeoutMs?: number;
  streamTimeoutMs?: number;
  hardTimeoutMs?: number;
  retryDelayMs?: number;
  maxRetries?: number;
};

export type ChatSession = {
  run: (params: RunParams) => Promise<void>;
  cancel: () => void;
};

const CONNECT_TIMEOUT_MS = 15_000;
const IDLE_TIMEOUT_MS = 85_000;
const HARD_TURN_DEADLINE_MS = 150_000;
const DEFAULT_RETRY_DELAY_MS = 400;
const DEFAULT_MAX_RETRIES = 1;
const MAX_AUTO_RETRY_AFTER_MS = 10_000;

function parseRetryAfter(raw: string | null | undefined): { label: string; ms: number } | null {
  if (!raw) return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  if (/^\d+(?:\.\d+)?$/.test(trimmed)) {
    const num = Number(trimmed);
    if (!Number.isFinite(num)) {
      return { label: "Retry shortly", ms: MAX_AUTO_RETRY_AFTER_MS + 1 };
    }
    const sec = Math.max(0, Math.ceil(num));
    return { label: `Retry after ${sec}s`, ms: Math.max(0, num * 1000) };
  }
  const ts = Date.parse(trimmed);
  if (!Number.isNaN(ts)) {
    const ms = Math.max(0, ts - Date.now());
    const sec = Math.ceil(ms / 1000);
    return { label: `Retry after ${sec}s`, ms };
  }
  return { label: `Retry after ${trimmed}`, ms: 0 };
}

function isTransientFailure(code: string, httpStatus?: number): boolean {
  const c = code.trim();
  if (/^(cancelled|aborted|aborterror)$/i.test(c)) return false;
  if (/^(preview_ai_unconfigured|ai_disabled)$/i.test(c)) return false;
  if (/^validation_error$/i.test(c)) return false;
  if (httpStatus !== undefined && httpStatus >= 400 && httpStatus < 500) return false;
  if (/^4\d\d\b/.test(c)) return false;
  if (/^rate_limit(?:ed)?$/i.test(c)) return false;

  if (httpStatus === 502 || httpStatus === 503 || httpStatus === 504) return true;
  if (/^(502|503|504)\b/.test(c)) return true;
  if (
    /^(empty_response|empty response|no response body|interrupted|stream_timeout|upstream_timeout|upstream_rate_limit|agent_error|agent_unavailable|internal_error|degraded|storage_unavailable|database_unavailable|bucket_unavailable)$/i.test(
      c,
    )
  ) {
    return true;
  }
  if (/timed?\s?out|timeout/i.test(c)) return true;
  if (/failed to fetch|networkerror|load failed|network request failed|network/i.test(c)) return true;
  return false;
}

function formatErrorDetail(raw: unknown): string {
  if (typeof raw === "string") return raw;
  if (Array.isArray(raw)) {
    return raw
      .map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item === "object") {
          const o = item as { loc?: unknown; msg?: unknown };
          const loc = Array.isArray(o.loc)
            ? o.loc.filter((x) => x !== "body").join(".")
            : "";
          const msg = typeof o.msg === "string" ? o.msg : JSON.stringify(item);
          return loc ? `${loc}: ${msg}` : msg;
        }
        return String(item);
      })
      .filter(Boolean)
      .join("; ");
  }
  return "";
}

// Error thrown when the server replies non-2xx, carrying the unified error
// contract's {message, detail, rid} fields so the catch path can humanize
// them and surface the request id for support/debugging.
class RequestError extends Error {
  detail: string;
  rid: string;
  httpStatus?: number;
  retryAfterMs?: number;
  constructor(code: string, detail = "", rid = "", httpStatus?: number, retryAfterMs?: number) {
    super(code);
    this.detail = detail;
    this.rid = rid;
    this.httpStatus = httpStatus;
    this.retryAfterMs = retryAfterMs;
  }
}

// Final assistant-message patch when the reader loop exits. With `done` seen
// (a `correction` counts, since it already rebased the accumulator onto the
// authoritative text) the tokens become the verified answer: one full
// parseCitations pass, contentFinal flips the bubble to the markdown render.
// Without `done` the connection dropped before the stream was bookended, so
// the text must NOT be finalized (a truncated answer can contain half-finished
// constructs like an unclosed **bold** or a torn table): the partial text is
// kept in streaming-plain form, and when no `error` event arrived either the
// run is marked interrupted so the retry affordance appears. Exported for
// unit testing.
export function finalizeAssistantPatch(
  accContent: string,
  sawDone: boolean,
  sawError: boolean,
): { patch: ChatSessionPatch; interrupted: boolean } {
  if (sawDone) {
    const { text, citations } = parseCitations(accContent);
    return {
      patch: { content: text, citations, status: undefined, contentFinal: true },
      interrupted: false,
    };
  }
  return {
    patch: {
      content: stripCitationMarkers(accContent),
      status: undefined,
      ...(sawError ? {} : { error: humanizeError("interrupted") }),
    },
    interrupted: !sawError,
  };
}

export function createChatSession(options: ChatSessionOptions = {}): ChatSession {
  const fetchFn: ChatFetch =
    options.fetchFn ?? ((input, init) => fetch(input, init) as unknown as Promise<ChatFetchResult>);
  // rAF defaults: browsers always have requestAnimationFrame; node (tests,
  // headless runs) does not, so fall back to a timer frame. Same for cancel.
  const raf =
    options.raf ??
    (typeof requestAnimationFrame === "function"
      ? (cb: () => void) => requestAnimationFrame(cb)
      : (cb: () => void) => setTimeout(cb, 16) as unknown as number);
  const caf =
    options.caf ??
    (typeof cancelAnimationFrame === "function"
      ? (h: number) => cancelAnimationFrame(h)
      : (h: number) => clearTimeout(h as unknown as ReturnType<typeof setTimeout>));
  const setT =
    options.setTimeoutFn ?? ((cb: () => void, ms: number) => globalThis.setTimeout(cb, ms));
  const clearT =
    options.clearTimeoutFn ?? ((h: unknown) => globalThis.clearTimeout(h as ReturnType<typeof setTimeout>));
  const connectTimeoutMs = options.connectTimeoutMs ?? CONNECT_TIMEOUT_MS;
  const streamTimeoutMs = options.streamTimeoutMs ?? IDLE_TIMEOUT_MS;
  const hardTimeoutMs = options.hardTimeoutMs ?? Math.max(HARD_TURN_DEADLINE_MS, streamTimeoutMs);
  const retryDelayMs = options.retryDelayMs ?? DEFAULT_RETRY_DELAY_MS;
  const maxRetries = options.maxRetries ?? DEFAULT_MAX_RETRIES;

  // Current run's abort plumbing: cancel() (and the connect/stream timeouts)
  // abort the fetch AND reject the pending connect/reader promise directly, so
  // a run ends even when a fake/real fetch or reader does not observe the
  // abort signal itself. The sequence guard keeps a finishing run's cleanup
  // from clobbering a newer run's plumbing (the cancel-then-send sequence: the
  // old run's rejection lands asynchronously, after the new run has claimed
  // the refs).
  let abortController: AbortController | null = null;
  let rejectConnectFn: ((err: Error) => void) | null = null;
  let rejectReadFn: ((err: Error) => void) | null = null;
  let rejectRetryWaitFn: ((err: Error) => void) | null = null;
  let onAttemptTimeoutFn: ((hard: boolean) => void) | null = null;
  let connectTimeoutHandle: unknown = null;
  let idleTimeoutHandle: unknown = null;
  let hardTimeoutHandle: unknown = null;
  let retryTimerHandle: unknown = null;
  let runSeq = 0;
  let cancelledRunSeq = 0;

  const fireTimeout = (hard = false) => {
    onAttemptTimeoutFn?.(hard);
    abortController?.abort();
    rejectConnectFn?.(Object.assign(new Error("connect timeout"), { name: "TimeoutError" }));
    rejectReadFn?.(Object.assign(new Error("stream timeout"), { name: "TimeoutError" }));
  };

  const clearStreamTimeout = () => {
    if (connectTimeoutHandle !== null) {
      clearT(connectTimeoutHandle);
      connectTimeoutHandle = null;
    }
    if (idleTimeoutHandle !== null) {
      clearT(idleTimeoutHandle);
      idleTimeoutHandle = null;
    }
    if (hardTimeoutHandle !== null) {
      clearT(hardTimeoutHandle);
      hardTimeoutHandle = null;
    }
  };

  const resetIdleTimeout = () => {
    if (idleTimeoutHandle !== null) {
      clearT(idleTimeoutHandle);
      idleTimeoutHandle = null;
    }
    idleTimeoutHandle = setT(() => fireTimeout(false), streamTimeoutMs);
  };

  const startStreamTimeouts = (hardBudgetMs: number) => {
    clearStreamTimeout();
    hardTimeoutHandle = setT(() => fireTimeout(true), Math.max(10, hardBudgetMs));
    idleTimeoutHandle = setT(() => fireTimeout(false), streamTimeoutMs);
  };

  async function _runOnce(
    params: RunParams,
    myRun: number,
    canRetry: boolean,
    turnDeadlineMs: number,
  ): Promise<{ shouldRetry: boolean; retryAfterMs?: number }> {
    const { message, history, onPatch, onError } = params;
    let attemptTimedOut = false;
    let hardDeadlineReached = false;
    onAttemptTimeoutFn = (hard: boolean) => {
      attemptTimedOut = true;
      if (hard) hardDeadlineReached = true;
    };
    let tools: ChatToolEvent[] = [];

    // Token/reasoning/plan deltas accumulate and are flushed to onPatch at
    // most once per animation frame: per-token patches would re-render the
    // markdown bubble per token. `correction` and the final flush bypass the
    // batcher so the last state written is always the authoritative one.
    const stripper = new StreamingCitationStripper();
    let accContent = "";
    let accReasoning = "";
    let accPlan = "";
    let display = ""; // stripper output so far (streaming-plain text)
    let contentDirty = false;
    let reasoningDirty = false;
    let planDirty = false;
    // Bookend detection: the final flush below must only trust the text as
    // the verified answer when the stream was properly bookended. `done`
    // marks a complete stream; an `error` event means the failure was
    // reported; a `correction` already rebased the accumulator.
    let sawDone = false;
    let sawError = false;
    let sawCorrection = false;
    const pendingSseError: {
      current: { code: string; detail: string; rid: string; human: string } | null;
    } = { current: null };
    // The `citations` event carries the backend's VERIFIED citation list (the
    // verification pass may have stripped ungrounded markers, so it can
    // disagree with a re-parse of the answer text). It is authoritative: the
    // final flush below must not clobber it with a re-derived list; least
    // surprise rule, an explicit event beats a re-parse.
    let eventCitations: ChatCitation[] | null = null;
    // Set once the response is OK and reading has begun: an error thrown from
    // here on is a mid-stream failure (connection drop), which reads as an
    // interruption (the answer was partial and retryable), not as the raw
    // transport error text.
    let streamOpen = false;

    const batcher = createFrameBatcher(
      () => {
        if (contentDirty) {
          contentDirty = false;
          onPatch({ content: display });
        }
        if (reasoningDirty) {
          reasoningDirty = false;
          onPatch({ reasoning: accReasoning });
        }
        if (planDirty) {
          planDirty = false;
          onPatch({ plan: accPlan });
        }
      },
      raf,
      caf,
    );

    const controller = new AbortController();
    abortController = controller;

    try {
      const connectAbortPromise = new Promise<never>((_, rej) => {
        rejectConnectFn = rej;
      });
      connectAbortPromise.catch(() => {});
      connectTimeoutHandle = setT(() => fireTimeout(false), connectTimeoutMs);

      const res = await Promise.race([
        fetchFn("/preview/turn", {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
          body: JSON.stringify({ message, history }),
          signal: controller.signal,
        }),
        connectAbortPromise,
      ]);
      if (!res.ok) {
        // Non-2xx responses carry the unified error shape {message, detail, rid}
        // (e.g. 503 preview_ai_unconfigured or 422 validation_error), or a
        // FastAPI list-shaped `detail`. Fall back to the status line otherwise.
        const statusPart = res.status !== undefined ? String(res.status) : "";
        const statusTextPart = res.statusText ?? "";
        let code = [statusPart, statusTextPart].filter(Boolean).join(" ") || "request_failed";
        let detail = "";
        let rid = "";
        let hasMessageField = false;
        try {
          const body: unknown = await (res.json ? Promise.race([res.json(), connectAbortPromise]) : Promise.resolve(undefined));
          if (body && typeof body === "object") {
            const b = body as { message?: unknown; detail?: unknown; rid?: unknown };
            if (typeof b.message === "string" && b.message) {
              code = b.message;
              hasMessageField = true;
            }
            detail = formatErrorDetail(b.detail);
            if (typeof b.rid === "string") rid = b.rid;
          }
        } catch (jsonErr) {
          if (jsonErr instanceof Error && (jsonErr.name === "TimeoutError" || jsonErr.name === "AbortError")) {
            throw jsonErr;
          }
          /* non-JSON body: keep the status-line message */
        }
        if (!hasMessageField && res.status === 422) {
          code = "validation_error";
        }
        let retryAfterMs: number | undefined;
        if (res.status === 429 || res.status === 503) {
          const retryHeader = res.headers?.get("Retry-After") ?? res.headers?.get("retry-after");
          const parsedRetry = parseRetryAfter(retryHeader);
          if (parsedRetry) {
            retryAfterMs = parsedRetry.ms;
            if (!detail) {
              detail = parsedRetry.label;
            } else if (!/retry[\s-]*after|\bin\s+\d+\s*s|\b\d+\s*(?:s|sec|seconds?)\b/i.test(detail)) {
              detail = `${detail}; ${parsedRetry.label}`;
            }
          }
        }
        throw new RequestError(code, detail, rid, res.status, retryAfterMs);
      }
      if (!res.body) throw new RequestError("no response body");

      if (myRun === runSeq) {
        rejectConnectFn = null;
      }
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      streamOpen = true;
      // Reject the pending read when cancel()/timeout fires even if the
      // underlying reader never observes the abort signal.
      const abortPromise = new Promise<never>((_, rej) => {
        rejectReadFn = rej;
      });
      abortPromise.catch(() => {}); // a late rejection after a clean finish is expected

      startStreamTimeouts(turnDeadlineMs - Date.now());

      const handleSseBlock = (block: string) => {
        const evt = parseSseBlock(block);
        if (!evt) return;
        if (evt.event !== "ping") {
          resetIdleTimeout();
        }
        let payload: Record<string, unknown> = {};
        try { payload = evt.data ? JSON.parse(evt.data) : {}; } catch { /* keep empty */ }
        switch (evt.event) {
          case "meta":
            onPatch({ requestId: (payload.request_id as string) || "" });
            break;
          case "token": {
            const c = (payload.content as string) || "";
            accContent += c;
            display += stripper.feed(c);
            contentDirty = true;
            batcher.schedule();
            break;
          }
          case "reasoning":
          case "thinking": {
            accReasoning += (payload.content as string) || "";
            reasoningDirty = true;
            batcher.schedule();
            break;
          }
          case "plan": {
            accPlan += (payload.content as string) || "";
            planDirty = true;
            batcher.schedule();
            break;
          }
          case "trace": {
            if (typeof payload.content === "string" && payload.content) {
              accPlan += payload.content;
              planDirty = true;
              batcher.schedule();
            } else if (typeof payload.msg === "string" && payload.msg) {
              onPatch({ status: payload.msg });
            }
            break;
          }
          case "tool_start": {
            const ev: ChatToolEvent = {
              id: (payload.id as string) || uid(),
              name: (payload.name as string) || "",
              args: payload.args as Record<string, unknown> | undefined,
              state: "start",
            };
            tools = [...tools.filter((t) => t.id !== ev.id), ev];
            onPatch({ tools });
            break;
          }
          case "tool_result": {
            const ev: ChatToolEvent = {
              id: (payload.id as string) || uid(),
              name: (payload.name as string) || "",
              summary: (payload.summary as string) || "",
              state: "result",
              ...(payload.raw_json !== undefined ? { raw_json: payload.raw_json } : {}),
              ...(typeof payload.is_error === "boolean" ? { is_error: payload.is_error } : {}),
              ...(typeof payload.duration_ms === "number" ? { duration_ms: payload.duration_ms } : {}),
              ...(payload.jsonrpc_request && typeof payload.jsonrpc_request === "object"
                ? { jsonrpc_request: payload.jsonrpc_request as Record<string, unknown> }
                : {}),
              ...(payload.jsonrpc_response && typeof payload.jsonrpc_response === "object"
                ? { jsonrpc_response: payload.jsonrpc_response as Record<string, unknown> }
                : {}),
            };
            tools = [
              ...tools.filter((t) => t.id !== ev.id),
              { ...(tools.find((t) => t.id === ev.id) ?? ev), ...ev },
            ];
            onPatch({ tools });
            break;
          }
          case "status":
            // A second answer round ("composing") starts a FRESH answer:
            // the earlier round's text was already replaced by its verified
            // correction (or superseded). Without this reset the new
            // round's tokens append to the old round's text and the answer
            // body shows both glued together.
            if ((payload.msg as string) === "composing" && accContent) {
              accContent = "";
              display = "";
              stripper.restart("");
              contentDirty = true;
              batcher.schedule();
            }
            onPatch({ status: (payload.msg as string) || "" });
            break;
          case "ping":
            break;
          case "citations": {
            const cites = (payload.citations as ChatCitation[]) || [];
            if (cites.length > 0) {
              eventCitations = cites;
              onPatch({ citations: cites });
            }
            break;
          }
          case "correction": {
            const correctedText = (payload.content as string) || "";
            if (correctedText) {
              // Authoritative replacement: drop any pending batched flush so
              // it cannot overwrite the correction with stale accumulated
              // tokens, and rebase the accumulator onto the corrected text,
              // otherwise the final flush below would re-apply the raw
              // pre-correction tokens and win over the verified answer.
              batcher.cancel();
              contentDirty = false;
              sawCorrection = true;
              accContent = correctedText;
              display = correctedText;
              stripper.restart(correctedText);
              const { text, citations } = parseCitations(correctedText);
              // The corrected text is authoritative: final markdown render
              // starts here even though the stream is still open (done
              // follows immediately).
              onPatch({ content: text, citations, status: undefined, contentFinal: true });
            }
            break;
          }
          case "error": {
            sawError = true;
            // Unified error shape: {message, detail, rid}.
            const code = (payload.message as string) || "agent_error";
            const detail = (payload.detail as string) || "";
            const rid = (payload.rid as string) || "";
            const human = humanizeError(code, detail);
            if (canRetry && accContent.trim() === "" && isTransientFailure(code)) {
              pendingSseError.current = { code, detail, rid, human };
            } else {
              pendingSseError.current = null;
              onError(human, rid);
              onPatch({
                // The human phrasing is what gets rendered; the request id
                // (rid) is surfaced next to it for support/debugging.
                error: human,
                status: undefined,
                ...(rid ? { requestId: rid } : {}),
              });
            }
            break;
          }
          case "done":
            sawDone = true;
            break;
          default:
            break;
        }
      };

      const drainSseBuffer = (flushTrailing: boolean) => {
        buffer = buffer.replace(/\r\n/g, "\n");
        let sep: number;
        while ((sep = buffer.indexOf("\n\n")) !== -1) {
          const block = buffer.slice(0, sep);
          buffer = buffer.slice(sep + 2);
          handleSseBlock(block);
        }
        if (flushTrailing && buffer.trim()) {
          const trailing = buffer;
          buffer = "";
          handleSseBlock(trailing);
        }
      };

      while (true) {
        const { done, value } = await Promise.race([reader.read(), abortPromise]);
        if (done) {
          if (value) buffer += decoder.decode(value, { stream: true });
          buffer += decoder.decode();
          drainSseBuffer(true);
          break;
        }
        buffer += decoder.decode(value, { stream: true });
        drainSseBuffer(false);
      }

      batcher.cancel();
      if (cancelledRunSeq === myRun) {
        const human = humanizeError("cancelled");
        onError(human, "");
        onPatch({ error: human, status: undefined });
        return { shouldRetry: false };
      }
      if (myRun !== runSeq) {
        return { shouldRetry: false };
      }

      if (pendingSseError.current) {
        if (accContent.trim() === "") {
          if (canRetry) {
            return { shouldRetry: true };
          }
          const sseErr = pendingSseError.current;
          onError(sseErr.human, sseErr.rid);
          onPatch({
            error: sseErr.human,
            status: undefined,
            ...(sseErr.rid ? { requestId: sseErr.rid } : {}),
          });
          return { shouldRetry: false };
        }
        // Later content arrived in the same stream: drop superseded deferred error.
        pendingSseError.current = null;
      }

      if ((sawDone || sawCorrection) && accContent.trim() === "" && !sawError) {
        if (canRetry) {
          return { shouldRetry: true };
        }
        const emptyHuman = humanizeError("empty_response");
        onError(emptyHuman, "");
        onPatch({ error: emptyHuman, status: undefined });
        return { shouldRetry: false };
      }

      // Stream complete: flush the final accumulated text authoritatively.
      // With `done` seen, ONE full parseCitations pass (markdown links +
      // citations list), and the bubble switches from streaming-plain to markdown
      // render. Without `done` the connection dropped before the bookend:
      // finalizeAssistantPatch keeps the partial text plain and marks the run
      // interrupted (retryable) instead of rendering truncated markdown.
      const { patch, interrupted } = finalizeAssistantPatch(accContent, sawDone || sawCorrection, sawError);
      if (interrupted && canRetry && accContent.trim() === "") {
        return { shouldRetry: true };
      }
      if (eventCitations && !(patch.citations && patch.citations.length > 0)) {
        patch.citations = eventCitations;
      }
      if (interrupted) {
        onError(patch.error as string, "");
      }
      onPatch(patch);
      return { shouldRetry: false };
    } catch (err) {
      if (myRun !== runSeq && cancelledRunSeq !== myRun) {
        return { shouldRetry: false };
      }
      // Humanize the failure for both the footer note and the failed assistant
      // bubble: stream timeouts (the deliberate abort must keep the timeout
      // copy, not read as a user cancellation), user stops, network errors,
      // non-2xx RequestErrors (message + detail + rid), and anything else.
      // A failure AFTER the stream opened is a dropped connection mid-answer:
      // it reads as an interruption (partial, retryable) rather than surfacing
      // the raw transport error text.
      const isAbort = err instanceof Error && err.name === "AbortError";
      const isCancelled = cancelledRunSeq === myRun || (isAbort && !attemptTimedOut);
      const isDrop = streamOpen && !(err instanceof RequestError);
      const hasSubstantiveContent = accContent.trim() !== "";
      const retryAfterTooLong =
        err instanceof RequestError &&
        err.retryAfterMs !== undefined &&
        err.retryAfterMs > MAX_AUTO_RETRY_AFTER_MS;
      const isTransient =
        !isCancelled &&
        !hardDeadlineReached &&
        !hasSubstantiveContent &&
        !retryAfterTooLong &&
        (attemptTimedOut ||
          isDrop ||
          (err instanceof RequestError ? isTransientFailure(err.message, err.httpStatus) : true));
      if (canRetry && myRun === runSeq && isTransient) {
        return {
          shouldRetry: true,
          retryAfterMs: err instanceof RequestError ? err.retryAfterMs : undefined,
        };
      }
      const human = attemptTimedOut
        ? humanizeError("stream_timeout")
        : isCancelled
          ? humanizeError("cancelled")
          : isDrop
            ? humanizeError("interrupted")
            : err instanceof RequestError
              ? humanizeError(err.message, err.detail)
              : humanizeError(err instanceof Error ? err.message : "request_failed");
      const rid = err instanceof RequestError ? err.rid : "";
      if (myRun !== runSeq) {
        return { shouldRetry: false };
      }
      onError(human, rid);
      onPatch({
        error: human,
        status: undefined,
        ...(rid ? { requestId: rid } : {}),
      });
      return { shouldRetry: false };
    } finally {
      // No pending frame may fire after abort/error/timeout: a late flush would
      // write partial accumulated text into the aborted assistant bubble.
      batcher.cancel();
      contentDirty = false;
      reasoningDirty = false;
      planDirty = false;
      // Shared abort plumbing only resets while this is still the current
      // run, see the sequence guard above.
      if (myRun === runSeq) {
        clearStreamTimeout();
        abortController = null;
        rejectConnectFn = null;
        rejectReadFn = null;
        onAttemptTimeoutFn = null;
      }
    }
  }

  async function waitForRetry(ms: number): Promise<void> {
    if (ms <= 0) return;
    await new Promise<void>((resolve, reject) => {
      rejectRetryWaitFn = reject;
      retryTimerHandle = setT(() => {
        retryTimerHandle = null;
        rejectRetryWaitFn = null;
        resolve();
      }, ms);
    });
  }

  async function run(params: RunParams): Promise<void> {
    const myRun = ++runSeq;
    const turnDeadlineMs = Date.now() + hardTimeoutMs;
    for (let attempt = 0; attempt <= maxRetries; attempt++) {
      if (cancelledRunSeq === myRun || myRun !== runSeq) return;
      const canRetry = attempt < maxRetries && Date.now() < turnDeadlineMs;
      const { shouldRetry, retryAfterMs } = await _runOnce(params, myRun, canRetry, turnDeadlineMs);
      if (!shouldRetry || cancelledRunSeq === myRun || myRun !== runSeq) return;

      params.onPatch({
        status: "retrying",
        error: undefined,
        content: "",
        tools: [],
        citations: [],
        reasoning: undefined,
        plan: undefined,
        requestId: undefined,
      });

      if (cancelledRunSeq === myRun || myRun !== runSeq) {
        if (myRun === runSeq) {
          const human = humanizeError("cancelled");
          params.onError(human, "");
          params.onPatch({ error: human, status: undefined });
        }
        return;
      }

      const waitMs = retryAfterMs !== undefined ? Math.max(retryDelayMs, retryAfterMs) : retryDelayMs;
      try {
        await waitForRetry(waitMs);
      } catch {
        // Cancelled during retry backoff: report cancelled and abort immediately.
        if (myRun === runSeq) {
          const human = humanizeError("cancelled");
          params.onError(human, "");
          params.onPatch({ error: human, status: undefined });
        }
        return;
      }
    }
  }

  return {
    run,
    cancel() {
      cancelledRunSeq = runSeq;
      clearStreamTimeout();
      if (retryTimerHandle !== null) {
        clearT(retryTimerHandle);
        retryTimerHandle = null;
      }
      rejectRetryWaitFn?.(Object.assign(new Error("cancelled"), { name: "AbortError" }));
      rejectRetryWaitFn = null;
      abortController?.abort();
      abortController = null;
      rejectConnectFn?.(Object.assign(new Error("cancelled"), { name: "AbortError" }));
      rejectReadFn?.(Object.assign(new Error("cancelled"), { name: "AbortError" }));
    },
  };
}