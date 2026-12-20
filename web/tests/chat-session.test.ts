// Unit tests for the extracted chat streaming state machine
// (chat/session.ts createChatSession).
//
// createChatSession owns everything between "user pressed send" and the final
// assistant patch: the fetch, the SSE read loop, rAF-batched accumulators,
// incremental citation stripping, tool events, the composing reset, the
// correction rebase, error bookends, stream timeout, and cancel. fetch, rAF,
// and timers are injected so the whole machine runs in node against fake SSE
// ReadableStreams. Run with: npm test

import { test } from "node:test";
import assert from "node:assert/strict";
import type { ChatMessage } from "../src/lib/api";
import { createChatSession, type ChatFetchResult, type ChatSessionPatch } from "../src/lib/chat/session";

// ─── Fakes ─────────────────────────────────────────────────────────

const encoder = new TextEncoder();

function block(event: string, data: unknown): Uint8Array {
  return encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`);
}

// A fully-buffered SSE response (all events arrive, stream closes).
function sseResponse(events: Array<[string, unknown]>): ChatFetchResult {
  const chunks = events.map(([e, d]) => block(e, d));
  return {
    ok: true,
    body: new ReadableStream<Uint8Array>({
      start(c) {
        for (const ch of chunks) c.enqueue(ch);
        c.close();
      },
    }),
  };
}

function errorResponse(status: number, body: unknown): ChatFetchResult {
  return { ok: false, status, statusText: String(status), json: () => Promise.resolve(body) };
}

// A stream whose bytes the test pushes and closes manually; it lets us assert
// mid-stream state (batched patches) before the run settles.
function controlledStream() {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({ start(c) { controller = c; } });
  return {
    body: { stream },
    push: (event: string, data: unknown) => controller.enqueue(block(event, data)),
    error: (err: Error) => controller.error(err),
    close: () => controller.close(),
  };
}

// Manual rAF: callbacks queue until pump().
function manualRaf() {
  const queue: Array<() => void> = [];
  return {
    raf: (cb: () => void) => {
      queue.push(cb);
      return queue.length;
    },
    caf: () => {
      /* tests drive pumps manually */
    },
    pump() {
      const cbs = [...queue];
      queue.length = 0;
      for (const cb of cbs) cb();
    },
    get pending() {
      return queue.length;
    },
  };
}

function manualTimeouts() {
  let cb: (() => void) | null = null;
  return {
    setTimeoutFn: (f: () => void) => {
      cb = f;
      return 1;
    },
    clearTimeoutFn: () => {
      cb = null;
    },
    fire() {
      const f = cb;
      cb = null;
      f?.();
    },
  };
}

const tick = () => new Promise((r) => setTimeout(r, 5));

// Run against a closed stream; resolves with everything the run emitted.
async function runClosed(
  events: Array<[string, unknown]>,
  opts?: Parameters<typeof createChatSession>[0],
): Promise<{ patches: ChatSessionPatch[]; errors: Array<{ human: string; rid: string }> }> {
  const patches: ChatSessionPatch[] = [];
  const errors: Array<{ human: string; rid: string }> = [];
  const session = createChatSession({ fetchFn: async () => sseResponse(events), ...opts });
  await session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (human, rid) => errors.push({ human, rid }),
  });
  return { patches, errors };
}

const last = (patches: ChatSessionPatch[], key: keyof ChatMessage): unknown =>
  [...patches].reverse().find((p) => key in p)?.[key];

// ─── Token streaming & batching ─────────────────────────────────────

test("tokens accumulate and flush as one content patch per pumped frame", async () => {
  const raf = manualRaf();
  const ctl = controlledStream();
  const patches: ChatSessionPatch[] = [];
  const errors: string[] = [];
  const session = createChatSession({ fetchFn: async () => ({ ok: true, body: ctl.body.stream }), ...raf });
  const runP = session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (h) => errors.push(h),
  });
  ctl.push("token", { content: "Hel" });
  ctl.push("token", { content: "lo " });
  ctl.push("token", { content: "world" });
  await tick();
  assert.equal(raf.pending, 1, "one frame is pending regardless of token count");
  raf.pump();
  const contentPatches = patches.filter((p) => "content" in p);
  assert.equal(contentPatches.length, 1, "coalesced into one patch");
  assert.equal(contentPatches[0].content, "Hello world");
  ctl.push("done", {});
  ctl.close();
  await runP;
  assert.equal(errors.length, 0);
});

test("citation markers stream as chips and finalize as markdown links", async () => {
  const raf = manualRaf();
  const ctl = controlledStream();
  const patches: ChatSessionPatch[] = [];
  const session = createChatSession({ fetchFn: async () => ({ ok: true, body: ctl.body.stream }), ...raf });
  const runP = session.run({ message: "q", history: [], onPatch: (p) => patches.push(p), onError: () => {} });
  ctl.push("token", { content: "Murder [[act: IPC, ref: s. 302]]." });
  ctl.push("done", {});
  await tick();
  raf.pump();
  const streamingPatch = patches.find((p) => "content" in p && !("contentFinal" in p));
  assert.ok(streamingPatch, "a streaming-plain patch fired");
  assert.equal(streamingPatch!.content, "Murder [IPC · s. 302].");
  ctl.close();
  await runP;
  // The final flush (contentFinal) re-parses to markdown links + citations.
  const finalPatch = patches.find((p) => p.contentFinal);
  assert.ok(finalPatch);
  assert.match(finalPatch!.content as string, /\[IPC · s\. 302\]\(\/corpus\/\?act=IPC/);
  assert.deepEqual(finalPatch!.citations, [{ act: "IPC", ref: "s. 302" }]);
});

test("citation markers split across token deltas stream correctly", async () => {
  const raf = manualRaf();
  const ctl = controlledStream();
  const patches: ChatSessionPatch[] = [];
  const session = createChatSession({ fetchFn: async () => ({ ok: true, body: ctl.body.stream }), ...raf });
  const runP = session.run({ message: "q", history: [], onPatch: (p) => patches.push(p), onError: () => {} });
  ctl.push("token", { content: "See [[act: IPC, re" });
  ctl.push("token", { content: "f: s. 302]] now" });
  await tick();
  raf.pump();
  const streamingPatch = patches.find((p) => "content" in p && !("contentFinal" in p));
  assert.equal(streamingPatch!.content, "See [IPC · s. 302] now");
  ctl.close();
  await runP;
});

// ─── Multi-leg semantics ─────────────────────────────────────────────

test("a composing status resets the answer accumulator", async () => {
  const { patches } = await runClosed([
    ["token", { content: "stale leg-1 text" }],
    ["status", { msg: "composing", rid: "r1" }],
    ["token", { content: "fresh answer" }],
    ["done", {}],
  ]);
  const final = patches.find((p) => p.contentFinal);
  assert.ok(final);
  // The final content must NOT contain the stale leg-1 text.
  assert.ok(!(final!.content as string).includes("stale"));
  assert.equal(final!.content, "fresh answer");
});

test("plan and reasoning events patch their fields when a frame flushes", async () => {
  const raf = manualRaf();
  const ctl = controlledStream();
  const patches: ChatSessionPatch[] = [];
  const session = createChatSession({ fetchFn: async () => ({ ok: true, body: ctl.body.stream }), ...raf });
  const runP = session.run({ message: "q", history: [], onPatch: (p) => patches.push(p), onError: () => {} });
  ctl.push("plan", { content: "looking up IPC" });
  ctl.push("token", { content: "x" });
  ctl.push("reasoning", { content: "thinking" });
  ctl.push("status", { msg: "searching", rid: "r" });
  await tick();
  raf.pump();
  assert.equal(last(patches, "plan"), "looking up IPC");
  assert.equal(last(patches, "reasoning"), "thinking");
  assert.equal(last(patches, "status"), "searching");
  ctl.close();
  await runP;
});

test("tool events accumulate into a merged tools list", async () => {
  const { patches } = await runClosed([
    ["tool_start", { id: "t1", name: "search_statutes", args: { query: "murder" } }],
    ["tool_result", { id: "t1", name: "search_statutes", summary: "5 hits" }],
    ["done", {}],
  ]);
  const tools = last(patches, "tools") as ChatMessage["tools"];
  assert.equal(tools.length, 1);
  assert.equal(tools[0].state, "result");
  assert.equal(tools[0].summary, "5 hits");
  assert.deepEqual(tools[0].args, { query: "murder" });
});

test("citations events land as a citations patch", async () => {
  const { patches } = await runClosed([
    ["token", { content: "text" }],
    ["citations", { citations: [{ act: "IPC", ref: "s. 420" }] }],
    ["done", {}],
  ]);
  assert.deepEqual(last(patches, "citations"), [{ act: "IPC", ref: "s. 420" }]);
});

test("a correction rebases content onto the verified markdown", async () => {
  const raf = manualRaf();
  const { patches } = await runClosed([
    ["token", { content: "raw unverified" }],
    ["correction", { content: "verified [[act: IPC, ref: s. 302]]" }],
    ["done", {}],
  ], { ...raf });
  const rebase = patches.find((p) => p.contentFinal);
  assert.ok(rebase);
  assert.match(rebase!.content as string, /\[IPC · s\. 302\]/);
  assert.deepEqual(rebase!.citations, [{ act: "IPC", ref: "s. 302" }]);
  // The final flush must NOT re-apply the raw pre-correction tokens.
  const finalPatch = patches[patches.length - 1];
  assert.ok(!(finalPatch.content as string).includes("raw unverified"));
});

test("meta request id lands as a requestId patch", async () => {
  const { patches } = await runClosed([
    ["meta", { request_id: "req-42" }],
    ["done", {}],
  ]);
  assert.equal(last(patches, "requestId"), "req-42");
});

// ─── Failure paths ───────────────────────────────────────────────────

test("an error event humanizes and patches the bubble", async () => {
  const { patches, errors } = await runClosed([
    ["token", { content: "partial" }],
    ["error", { message: "timeout", detail: "too slow", rid: "r9" }],
    ["done", {}],
  ]);
  assert.equal(errors.length, 1);
  assert.match(errors[0].human, /too long to respond/);
  assert.match(last(patches, "error") as string, /too long to respond/);
  assert.equal(last(patches, "requestId"), "r9");
});

test("non-2xx responses surface the unified error shape", async () => {
  const { patches, errors } = await runClosed([], {
    fetchFn: async () => errorResponse(503, { message: "agent_unavailable", detail: "warming", rid: "rr" }),
  });
  assert.equal(errors.length, 1);
  assert.match(errors[0].human, /temporarily unavailable/);
  assert.match(last(patches, "error") as string, /temporarily unavailable/);
});

test("a connection drop before done marks the run interrupted", async () => {
  const ctl = controlledStream();
  const patches: ChatSessionPatch[] = [];
  const errors: string[] = [];
  const session = createChatSession({ fetchFn: async () => ({ ok: true, body: ctl.body.stream }) });
  const runP = session.run({ message: "q", history: [], onPatch: (p) => patches.push(p), onError: (h) => errors.push(h) });
  ctl.push("token", { content: "half an" });
  await tick();
  ctl.error(new Error("connection reset"));
  await runP;
  const finalPatch = patches[patches.length - 1];
  assert.ok(!finalPatch.contentFinal);
  assert.match(finalPatch.error as string, /interrupted/);
  assert.equal(errors.length, 1);
});

test("cancel mid-stream reads as cancelled, not interrupted", async () => {
  // A reader that never resolves on its own; the session's cancel() must end
  // the run regardless (it rejects the pending read directly).
  const session = createChatSession({
    fetchFn: async () => ({
      ok: true,
      body: { getReader: () => ({ read: () => new Promise(() => { /* never */ }) }) },
    }),
  });
  const patches: ChatSessionPatch[] = [];
  const errors: string[] = [];
  const runP = session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (h) => errors.push(h),
  });
  await new Promise((r) => setTimeout(r, 10));
  session.cancel();
  await runP;
  assert.match(errors[0], /cancelled/i);
  assert.match(patches[patches.length - 1].error as string, /cancelled/i);
});

test("the stream timeout fires the timeout copy", async () => {
  const timers = manualTimeouts();
  const session = createChatSession({
    streamTimeoutMs: 90_000,
    maxRetries: 0,
    ...timers,
    fetchFn: async () => ({
      ok: true,
      body: { getReader: () => ({ read: () => new Promise(() => { /* never */ }) }) },
    }),
  });
  const patches: ChatSessionPatch[] = [];
  const errors: string[] = [];
  const runP = session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (h) => errors.push(h),
  });
  await new Promise((r) => setTimeout(r, 10));
  timers.fire();
  await runP;
  assert.match(errors[0], /too long to respond/);
  assert.match(patches[patches.length - 1].error as string, /too long to respond/);
});

test("session posts to /preview/turn and tool_result stores raw_json, is_error, and duration_ms", async () => {
  let calledUrl = "";
  const rawPayload = { mapping_type: "renumbered_modified", source: { act: "IPC", ref: "420" } };
  const patches: ChatSessionPatch[] = [];
  const session = createChatSession({
    fetchFn: async (input) => {
      calledUrl = input;
      return sseResponse([
        ["tool_start", { id: "t1", name: "compare_provisions", args: { source: "IPC s. 420" } }],
        [
          "tool_result",
          {
            id: "t1",
            name: "compare_provisions",
            summary: "IPC 420 -> BNS 318(4)",
            raw_json: rawPayload,
            is_error: false,
            duration_ms: 24.5,
          },
        ],
        ["done", {}],
      ]) as never;
    },
  });
  await session.run({ message: "q", history: [], onPatch: (p) => patches.push(p), onError: () => {} });
  assert.equal(calledUrl, "/preview/turn");
  const tools = last(patches, "tools") as ChatMessage["tools"];
  assert.equal(tools.length, 1);
  assert.deepEqual(tools[0].raw_json, rawPayload);
  assert.equal(tools[0].is_error, false);
  assert.equal(tools[0].duration_ms, 24.5);
});

test("ping SSE events do not reset the idle stream timeout", async () => {
  const timers = manualTimeouts();
  const ctl = controlledStream();
  const patches: ChatSessionPatch[] = [];
  const errors: string[] = [];
  const session = createChatSession({
    streamTimeoutMs: 50_000,
    maxRetries: 0,
    ...timers,
    fetchFn: async () => ({ ok: true, body: ctl.body.stream }),
  });
  const runP = session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (h) => errors.push(h),
  });
  await tick();
  // Emit keepalive pings; idle timer must NOT be reset.
  ctl.push("ping", { ts: 1796480000 });
  ctl.push("ping", { ts: 1796480015 });
  await tick();
  timers.fire();
  await runP;
  assert.equal(errors.length, 1);
  assert.match(errors[0], /too long to respond/);
  assert.match(last(patches, "error") as string, /too long to respond/);
});

test("FastAPI list-shaped 422 detail is parsed cleanly", async () => {
  const { patches, errors } = await runClosed([], {
    fetchFn: async () =>
      errorResponse(422, {
        detail: [
          { loc: ["body", "message"], msg: "String should have at most 16000 characters" },
        ],
      }) as never,
  });
  assert.equal(errors.length, 1);
  assert.match(errors[0].human, /String should have at most 16000 characters/);
  assert.match(last(patches, "error") as string, /message: String should have at most 16000 characters/);
});

test("empty stream with done and no tokens emits error once retries are exhausted", async () => {
  const { patches, errors } = await runClosed([["done", {}]], { maxRetries: 0 });
  assert.equal(errors.length, 1);
  assert.match(errors[0].human, /empty response/i);
  const finalPatch = patches[patches.length - 1];
  assert.match(String(finalPatch.error ?? ""), /empty response/i);
});

test("empty stream with done and no tokens auto-retries and recovers", async () => {
  let calls = 0;
  const patches: ChatSessionPatch[] = [];
  const errors: Array<{ human: string; rid: string }> = [];
  const session = createChatSession({
    maxRetries: 1,
    retryDelayMs: 0,
    fetchFn: async () => {
      calls += 1;
      if (calls === 1) return sseResponse([["done", {}]]);
      return sseResponse([["token", { content: "Recovered answer" }], ["done", {}]]);
    },
  });
  await session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (human, rid) => errors.push({ human, rid }),
  });
  assert.equal(calls, 2);
  assert.equal(errors.length, 0);
  assert.equal(last(patches, "content"), "Recovered answer");
  assert.equal(last(patches, "contentFinal"), true);
});

test("initial fetch connect timeout before headers return fires timeout copy and aborts signal", async () => {
  const timers = manualTimeouts();
  let aborted = false;
  const session = createChatSession({
    connectTimeoutMs: 5_000,
    maxRetries: 0,
    ...timers,
    fetchFn: (_input, init) =>
      new Promise(() => {
        init?.signal?.addEventListener("abort", () => {
          aborted = true;
        });
      }),
  });
  const patches: ChatSessionPatch[] = [];
  const errors: string[] = [];
  const runP = session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (h) => errors.push(h),
  });
  await tick();
  timers.fire();
  await runP;
  assert.equal(aborted, true);
  assert.equal(errors.length, 1);
  assert.match(errors[0], /too long to respond/);
  assert.match(last(patches, "error") as string, /too long to respond/);
});

test("CRLF SSE delimiters split across chunks and UTF-8 EOF flush parse cleanly", async () => {
  // Split \r\n\r\n across chunk boundaries and split a multi-byte UTF-8 char (₹ = E2 82 B9).
  const full = encoder.encode(
    'event: token\r\ndata: {"content":"Fee ₹"}\r\n\r\nevent: done\r\ndata: {}',
  );
  // Find the \r\n\r\n boundary and split right after \r so \n\r\n starts the next chunk.
  const rupeeStart = full.indexOf(0xe2);
  const crlfSplit = full.indexOf(0x0d, rupeeStart) + 1;
  const chunks = [
    full.subarray(0, rupeeStart + 1),
    full.subarray(rupeeStart + 1, crlfSplit),
    full.subarray(crlfSplit),
  ];
  const patches: ChatSessionPatch[] = [];
  const errors: string[] = [];
  const session = createChatSession({
    fetchFn: async () => ({
      ok: true,
      body: new ReadableStream<Uint8Array>({
        start(c) {
          for (const ch of chunks) c.enqueue(ch);
          c.close();
        },
      }),
    }) as never,
  });
  await session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (h) => errors.push(h),
  });
  assert.equal(errors.length, 0);
  const finalPatch = patches.find((p) => p.contentFinal);
  assert.ok(finalPatch);
  assert.equal(finalPatch!.content, "Fee ₹");
});

// ─── Resilience, state isolation & bounded auto-retry ───────────────

test("tools list resets cleanly across consecutive session.run() turns and manual retries", async () => {
  let call = 0;
  const session = createChatSession({
    fetchFn: async () => {
      call++;
      if (call === 1) {
        return sseResponse([
          ["tool_start", { id: "t1", name: "search_statutes", args: { query: "theft" } }],
          ["tool_result", { id: "t1", name: "search_statutes", summary: "3 hits" }],
          ["token", { content: "Turn 1 answer" }],
          ["done", {}],
        ]) as never;
      }
      return sseResponse([
        ["tool_start", { id: "t2", name: "browse_statute", args: { act: "BNS" } }],
        ["tool_result", { id: "t2", name: "browse_statute", summary: "Section 303" }],
        ["token", { content: "Turn 2 answer" }],
        ["done", {}],
      ]) as never;
    },
  });

  const turn1Patches: ChatSessionPatch[] = [];
  await session.run({ message: "q1", history: [], onPatch: (p) => turn1Patches.push(p), onError: () => {} });
  const turn1Tools = last(turn1Patches, "tools") as ChatMessage["tools"];
  assert.equal(turn1Tools.length, 1);
  assert.equal(turn1Tools[0].id, "t1");

  const turn2Patches: ChatSessionPatch[] = [];
  await session.run({ message: "q2", history: [], onPatch: (p) => turn2Patches.push(p), onError: () => {} });
  const turn2Tools = last(turn2Patches, "tools") as ChatMessage["tools"];
  assert.equal(turn2Tools.length, 1);
  assert.equal(turn2Tools[0].id, "t2");
  assert.ok(!turn2Tools.some((t) => t.id === "t1"), "old turn tools must not leak into new turn");
});

test("transient zero-content failures auto-retry once cleanly and clear stale tools", async () => {
  const scenarios: Array<{
    name: string;
    attempt1: () => Promise<unknown>;
  }> = [
    {
      name: "empty_response SSE event",
      attempt1: async () =>
        sseResponse([
          ["meta", { request_id: "req-fail" }],
          ["tool_start", { id: "stale-t", name: "search_statutes" }],
          ["error", { message: "empty_response", rid: "req-fail" }],
          ["done", {}],
        ]),
    },
    {
      name: "503 non-unconfigured",
      attempt1: async () =>
        errorResponse(503, { message: "agent_unavailable", detail: "warming", rid: "r503" }),
    },
    {
      name: "mid-stream interrupted with 0 chars",
      attempt1: async () => sseResponse([["status", { msg: "searching" }]]),
    },
  ];

  for (const s of scenarios) {
    let calls = 0;
    const patches: ChatSessionPatch[] = [];
    const errors: Array<{ human: string; rid: string }> = [];
    const session = createChatSession({
      retryDelayMs: 0,
      fetchFn: async () => {
        calls++;
        if (calls === 1) return s.attempt1() as never;
        return sseResponse([
          ["meta", { request_id: "req-ok" }],
          ["token", { content: "Recovered answer" }],
          ["done", {}],
        ]) as never;
      },
    });
    await session.run({
      message: "q",
      history: [],
      onPatch: (p) => patches.push(p),
      onError: (human, rid) => errors.push({ human, rid }),
    });
    assert.equal(calls, 2, `${s.name}: should perform exactly 1 auto-retry`);
    assert.equal(errors.length, 0, `${s.name}: should not surface attempt 1 error`);
    const retryPatch = patches.find((p) => p.status === "retrying");
    assert.ok(retryPatch, `${s.name}: emits status=retrying patch`);
    assert.deepEqual(retryPatch!.tools, []);
    assert.equal(retryPatch!.content, "");
    assert.equal(retryPatch!.error, undefined);
    assert.equal(retryPatch!.requestId, undefined);
    const finalPatch = patches[patches.length - 1];
    assert.equal(finalPatch.contentFinal, true);
    assert.equal(finalPatch.content, "Recovered answer");
    assert.equal(last(patches, "error"), undefined);
  }
});

test("stream_timeout with 0 content auto-retries once and delivers final answer", async () => {
  let calls = 0;
  let timeoutFired = false;
  const timers = {
    setTimeoutFn: (cb: () => void, ms: number) => {
      if (ms > 100 && !timeoutFired) {
        return setTimeout(() => {
          timeoutFired = true;
          cb();
        }, 5);
      }
      return setTimeout(cb, ms);
    },
    clearTimeoutFn: (h: unknown) => clearTimeout(h as ReturnType<typeof setTimeout>),
  };

  const patches: ChatSessionPatch[] = [];
  const errors: string[] = [];
  const session = createChatSession({
    connectTimeoutMs: 200,
    retryDelayMs: 0,
    ...timers,
    fetchFn: async () => {
      calls++;
      if (calls === 1) {
        return new Promise(() => {
          /* hangs until connect timeout fires */
        });
      }
      return sseResponse([
        ["token", { content: "Recovered after timeout" }],
        ["done", {}],
      ]) as never;
    },
  });

  await session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (h) => errors.push(h),
  });
  assert.equal(calls, 2);
  assert.equal(errors.length, 0);
  assert.ok(patches.some((p) => p.status === "retrying"));
  assert.equal(patches[patches.length - 1].content, "Recovered after timeout");
});

test("auto-retry is bounded to 1 retry even when attempt 2 also fails", async () => {
  let calls = 0;
  const patches: ChatSessionPatch[] = [];
  const errors: string[] = [];
  const session = createChatSession({
    retryDelayMs: 0,
    fetchFn: async () => {
      calls++;
      return sseResponse([["error", { message: "empty_response", rid: `r${calls}` }], ["done", {}]]) as never;
    },
  });
  await session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (h) => errors.push(h),
  });
  assert.equal(calls, 2);
  assert.equal(errors.length, 1);
  assert.match(errors[0], /empty response/i);
  assert.equal(last(patches, "status"), undefined);
});

test("cancel during retry backoff aborts immediately without running attempt 2", async () => {
  let calls = 0;
  const patches: ChatSessionPatch[] = [];
  const errors: string[] = [];
  const session = createChatSession({
    retryDelayMs: 5_000,
    fetchFn: async () => {
      calls++;
      return sseResponse([["error", { message: "empty_response" }], ["done", {}]]) as never;
    },
  });
  const runP = session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (h) => errors.push(h),
  });
  await tick();
  session.cancel();
  await runP;
  assert.equal(calls, 1, "must not launch attempt 2 after cancel during backoff");
  assert.equal(errors.length, 1);
  assert.match(errors[0], /cancelled/i);
  assert.equal(last(patches, "status"), undefined);
});

test("non-retryable failures and mid-stream drops after partial content do NOT auto-retry", async () => {
  const nonRetryables: Array<{ name: string; run: (sessionFactory: (fn: () => Promise<unknown>) => void) => Promise<number> }> = [
    {
      name: "422 validation_error",
      run: async (check) => {
        let calls = 0;
        await check(async () => {
          calls++;
          return errorResponse(422, { message: "validation_error", detail: "too long" });
        });
        return calls;
      },
    },
    {
      name: "503 preview_ai_unconfigured",
      run: async (check) => {
        let calls = 0;
        await check(async () => {
          calls++;
          return errorResponse(503, { message: "preview_ai_unconfigured" });
        });
        return calls;
      },
    },
    {
      name: "429 rate limited",
      run: async (check) => {
        let calls = 0;
        await check(async () => {
          calls++;
          return errorResponse(429, { message: "429 Too Many Requests" });
        });
        return calls;
      },
    },
  ];

  for (const item of nonRetryables) {
    let errorsCount = 0;
    const calls = await item.run(async (fn) => {
      const session = createChatSession({ retryDelayMs: 0, fetchFn: fn as never });
      await session.run({
        message: "q",
        history: [],
        onPatch: () => {},
        onError: () => {
          errorsCount++;
        },
      });
    });
    assert.equal(calls, 1, `${item.name} must not auto-retry`);
    assert.equal(errorsCount, 1, `${item.name} surfaces 1 error`);
  }

  // Mid-stream drop AFTER partial content must not auto-retry
  let partialCalls = 0;
  const ctl = controlledStream();
  const partialErrors: string[] = [];
  const partialSession = createChatSession({
    retryDelayMs: 0,
    fetchFn: async () => {
      partialCalls++;
      return { ok: true, body: ctl.body.stream };
    },
  });
  const p = partialSession.run({
    message: "q",
    history: [],
    onPatch: () => {},
    onError: (h) => partialErrors.push(h),
  });
  ctl.push("token", { content: "Substantive partial text" });
  await tick();
  ctl.error(new Error("socket closed"));
  await p;
  assert.equal(partialCalls, 1);
  assert.equal(partialErrors.length, 1);
  assert.match(partialErrors[0], /interrupted/i);
});

test("Retry-After header surfaces cleanly in 429 detail", async () => {
  const errors: string[] = [];
  const patches: ChatSessionPatch[] = [];
  const session = createChatSession({
    retryDelayMs: 0,
    fetchFn: async () => ({
      ok: false,
      status: 429,
      statusText: "Too Many Requests",
      headers: {
        get: (name: string) => (name.toLowerCase() === "retry-after" ? "12" : null),
      },
      json: async () => ({ detail: "Rate limit exceeded" }),
    }),
  });
  await session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (h) => errors.push(h),
  });
  assert.equal(errors.length, 1);
  assert.match(errors[0], /handling a lot of requests/);
  assert.match(errors[0], /Retry after 12s/);
  assert.match(last(patches, "error") as string, /Retry after 12s/);
});


// ─── Review-fix regression coverage ────────────────────────────────

test("non-finite Retry-After (overflowing 9e400 -> Infinity) falls back cleanly", async () => {
  const errors: Array<{ human: string; rid: string }> = [];
  const session = createChatSession({
    maxRetries: 0,
    fetchFn: async () => ({
      ok: false,
      status: 429,
      statusText: "Too Many Requests",
      headers: { get: (k: string) => (k.toLowerCase() === "retry-after" ? "9".repeat(400) : null) },
      json: () => Promise.resolve({ error: "Rate limited", code: "rate_limited" }),
    }),
  });
  await session.run({
    message: "q",
    history: [],
    onPatch: () => {},
    onError: (human, rid) => errors.push({ human, rid }),
  });
  assert.equal(errors.length, 1);
  assert.ok(!errors[0].human.includes("Infinity"), "must never surface Infinitys");
  assert.match(errors[0].human, /Retry shortly/i);
});

test("HTTP 503 with HTTP-date Retry-After auto-retries and recovers", async () => {
  let calls = 0;
  const patches: ChatSessionPatch[] = [];
  const errors: Array<{ human: string; rid: string }> = [];
  const soonDate = new Date(Date.now() + 25).toUTCString();
  const session = createChatSession({
    maxRetries: 1,
    retryDelayMs: 5,
    fetchFn: async () => {
      calls += 1;
      if (calls === 1) {
        return {
          ok: false,
          status: 503,
          statusText: "Service Unavailable",
          headers: { get: (k: string) => (k.toLowerCase() === "retry-after" ? soonDate : null) },
          json: () => Promise.resolve({ error: "Service Unavailable", code: "upstream_error" }),
        };
      }
      return sseResponse([["token", { content: "Back online" }], ["done", {}]]);
    },
  });
  await session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (human, rid) => errors.push({ human, rid }),
  });
  assert.equal(calls, 2);
  assert.equal(errors.length, 0);
  assert.equal(last(patches, "content"), "Back online");
});

test("sync cancel() during waitMs === 0 retry boundary prevents second fetch", async () => {
  let calls = 0;
  const patches: ChatSessionPatch[] = [];
  const errors: Array<{ human: string; rid: string }> = [];
  let session!: ReturnType<typeof createChatSession>;
  session = createChatSession({
    maxRetries: 1,
    retryDelayMs: 0,
    fetchFn: async () => {
      calls += 1;
      return { ok: false, status: 503, statusText: "Unavailable", json: () => Promise.resolve({}) };
    },
  });
  await session.run({
    message: "q",
    history: [],
    onPatch: (p) => {
      patches.push(p);
      if (typeof p.status === "string" && p.status.toLowerCase().includes("retry")) {
        session.cancel();
      }
    },
    onError: (human, rid) => errors.push({ human, rid }),
  });
  assert.equal(calls, 1, "cancelled run must not start a second attempt");
  assert.equal(errors.length, 1);
  assert.match(errors[0].human, /cancelled/i);
});

test("cumulative hardTimeoutMs budget suppresses retry once overall deadline fires", async () => {
  let calls = 0;
  const ctl = controlledStream();
  const errors: Array<{ human: string; rid: string }> = [];
  const session = createChatSession({
    maxRetries: 2,
    retryDelayMs: 0,
    streamTimeoutMs: 500,
    hardTimeoutMs: 25,
    fetchFn: async () => {
      calls += 1;
      return { ok: true, body: ctl.body.stream };
    },
  });
  await session.run({
    message: "q",
    history: [],
    onPatch: () => {},
    onError: (human, rid) => errors.push({ human, rid }),
  });
  assert.equal(calls, 1);
  assert.equal(errors.length, 1);
  assert.match(errors[0].human, /too long to respond/);
});

test("progressive tool_result resets idle timer across fast-tool + slow-sibling burst (unlike ping)", async () => {
  let now = 0;
  let nextId = 1;
  const activeTimers = new Map<number, { fireAt: number; ms: number; cb: () => void }>();
  const clock = {
    setTimeoutFn: (cb: () => void, ms: number) => {
      const id = nextId++;
      activeTimers.set(id, { fireAt: now + ms, ms, cb });
      return id;
    },
    clearTimeoutFn: (handle: unknown) => {
      if (typeof handle === "number") activeTimers.delete(handle);
    },
    advanceBy(ms: number) {
      const target = now + ms;
      while (true) {
        let earliest: [number, { fireAt: number; ms: number; cb: () => void }] | null = null;
        for (const entry of activeTimers.entries()) {
          if (entry[1].fireAt <= target && (!earliest || entry[1].fireAt < earliest[1].fireAt)) {
            earliest = entry;
          }
        }
        if (!earliest) break;
        const [id, timer] = earliest;
        activeTimers.delete(id);
        now = timer.fireAt;
        timer.cb();
      }
      now = target;
    },
  };

  const ctl = controlledStream();
  const patches: ChatSessionPatch[] = [];
  const errors: Array<{ human: string; rid: string }> = [];
  const session = createChatSession({
    streamTimeoutMs: 50_000,
    hardTimeoutMs: 150_000,
    maxRetries: 0,
    setTimeoutFn: clock.setTimeoutFn,
    clearTimeoutFn: clock.clearTimeoutFn,
    fetchFn: async () => ({ ok: true, body: ctl.body.stream }),
  });

  const runP = session.run({
    message: "q",
    history: [],
    onPatch: (p) => patches.push(p),
    onError: (human, rid) => errors.push({ human, rid }),
  });
  await tick();

  // Both tools start at t = 0.
  ctl.push("tool_start", { id: "t_fast", name: "search_statutes", args: { query: "art 21" } });
  ctl.push("tool_start", { id: "t_slow", name: "get_judgment", args: { id: "j1" } });
  await tick();

  // At t = 35s, fast sibling finishes while slow sibling is still running;
  // progressive tool_result must reset the 50s idle timer (new deadline t = 85s).
  clock.advanceBy(35_000);
  ctl.push("tool_result", { id: "t_fast", name: "search_statutes", summary: "3 hits" });
  await tick();

  const idleDeadlinesAfterTool = [...activeTimers.values()]
    .filter((t) => t.ms === 50_000)
    .map((t) => t.fireAt);
  assert.deepEqual(idleDeadlinesAfterTool, [85_000]);

  // Advance past the original 50s idle deadline (to t = 60s): stream must remain alive.
  clock.advanceBy(25_000);
  assert.equal(errors.length, 0);

  // Emit a keepalive ping at t = 60s; unlike tool_result, ping must NOT extend the 85s deadline.
  ctl.push("ping", { ts: 1796480060 });
  await tick();
  const idleDeadlinesAfterPing = [...activeTimers.values()]
    .filter((t) => t.ms === 50_000)
    .map((t) => t.fireAt);
  assert.deepEqual(idleDeadlinesAfterPing, [85_000]);

  // At t = 80s (< 85s reset deadline), slow sibling completes and turn finishes cleanly.
  clock.advanceBy(20_000);
  ctl.push("tool_result", { id: "t_slow", name: "get_judgment", summary: "Loaded PDF" });
  ctl.push("token", { content: "Landmark judgment analysis" });
  ctl.push("done", {});
  ctl.close();
  await runP;

  assert.equal(errors.length, 0);
  assert.equal(last(patches, "content"), "Landmark judgment analysis");
  assert.equal(last(patches, "contentFinal"), true);
  const finalTools = last(patches, "tools") as ChatMessage["tools"];
  assert.equal(finalTools.length, 2);
  assert.ok(finalTools.every((t) => t.state === "result"));
});

test("session forwards commercial_safe_only when provided and omits it when undefined", async () => {
  const bodies: Array<Record<string, unknown>> = [];
  const session = createChatSession({
    fetchFn: async (_input, init) => {
      bodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
      return sseResponse([["token", { content: "ok" }], ["done", {}]]);
    },
  });

  await session.run({ message: "q1", history: [], onPatch: () => {}, onError: () => {} });
  await session.run({
    message: "q2",
    history: [],
    commercialSafeOnly: true,
    onPatch: () => {},
    onError: () => {},
  });
  await session.run({
    message: "q3",
    history: [],
    commercialSafeOnly: false,
    onPatch: () => {},
    onError: () => {},
  });

  assert.equal("commercial_safe_only" in bodies[0], false);
  assert.equal(bodies[1].commercial_safe_only, true);
  assert.equal(bodies[2].commercial_safe_only, false);
});
