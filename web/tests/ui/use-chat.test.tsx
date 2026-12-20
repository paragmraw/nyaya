import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useChat } from "@/lib/chat/use-chat";

const STORAGE_KEY = "nyaya.chat.v1";
const encoder = new TextEncoder();

function sseBlock(event: string, data: unknown): Uint8Array {
  return encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`);
}

function makeSseResponse(events: Array<[string, unknown]>) {
  const chunks = events.map(([e, d]) => sseBlock(e, d));
  return {
    ok: true,
    status: 200,
    body: new ReadableStream<Uint8Array>({
      start(controller) {
        for (const chunk of chunks) controller.enqueue(chunk);
        controller.close();
      },
    }),
  } as unknown as Response;
}

describe("useChat", () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    window.sessionStorage.clear();
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    window.sessionStorage.clear();
    vi.restoreAllMocks();
  });

  it("hydrates persisted messages from sessionStorage and marks interrupted empty assistant bubbles", () => {
    window.sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        v: 1,
        messages: [
          { id: "u1", role: "user", content: "What is IPC 420?", citations: [], tools: [] },
          { id: "a1", role: "assistant", content: "", citations: [], tools: [] },
        ],
      }),
    );

    const { result } = renderHook(() => useChat());
    expect(result.current.messages).toHaveLength(2);
    expect(result.current.messages[0].content).toBe("What is IPC 420?");
    expect(result.current.messages[1].error).toMatch(/interrupted/i);
  });

  it("streams SSE updates, finalizes citations, and persists to sessionStorage", async () => {
    let streamController!: ReadableStreamDefaultController<Uint8Array>;
    const body = new ReadableStream<Uint8Array>({
      start(c) {
        streamController = c;
      },
    });

    globalThis.fetch = vi.fn().mockResolvedValue({ ok: true, status: 200, body } as unknown as Response);

    const { result } = renderHook(() => useChat());

    let sendPromise!: Promise<void>;
    act(() => {
      sendPromise = result.current.send("Compare IPC 420 and BNS 318");
    });

    expect(result.current.isStreaming).toBe(true);
    expect(result.current.messages).toHaveLength(2);
    expect(result.current.messages[0].role).toBe("user");
    expect(result.current.messages[1].role).toBe("assistant");

    act(() => {
      streamController.enqueue(sseBlock("meta", { request_id: "req-101" }));
      streamController.enqueue(sseBlock("status", { msg: "searching" }));
      streamController.enqueue(sseBlock("token", { content: "IPC s. 420 maps to BNS s. 318(4)." }));
      streamController.enqueue(
        sseBlock("citations", { citations: [{ act: "BNS", ref: "s.318(4)" }] }),
      );
      streamController.enqueue(sseBlock("done", {}));
      streamController.close();
    });

    await act(async () => {
      await sendPromise;
    });

    await waitFor(() => expect(result.current.isStreaming).toBe(false));

    const assistant = result.current.messages[1];
    expect(assistant.requestId).toBe("req-101");
    expect(assistant.content).toBe("IPC s. 420 maps to BNS s. 318(4).");
    expect(assistant.contentFinal).toBe(true);
    expect(assistant.citations).toEqual([{ act: "BNS", ref: "s.318(4)" }]);

    const stored = JSON.parse(window.sessionStorage.getItem(STORAGE_KEY) ?? "{}");
    expect(stored.messages).toHaveLength(2);
    expect(stored.messages[1].content).toBe("IPC s. 420 maps to BNS s. 318(4).");
  });

  it("cancels an in-flight stream via cancel()", async () => {
    let capturedSignal: AbortSignal | undefined;
    let streamController!: ReadableStreamDefaultController<Uint8Array>;
    const body = new ReadableStream<Uint8Array>({
      start(c) {
        streamController = c;
      },
    });

    globalThis.fetch = vi.fn().mockImplementation((_url, init) => {
      capturedSignal = init?.signal as AbortSignal | undefined;
      return Promise.resolve({ ok: true, status: 200, body } as unknown as Response);
    });

    const { result } = renderHook(() => useChat());

    let sendPromise!: Promise<void>;
    act(() => {
      sendPromise = result.current.send("Tell me about Article 21");
    });

    expect(result.current.isStreaming).toBe(true);
    streamController.enqueue(sseBlock("status", { msg: "thinking" }));
    await waitFor(() => expect(result.current.messages[1]?.status).toBe("thinking"));

    act(() => {
      result.current.cancel();
    });

    await act(async () => {
      await sendPromise;
    });

    expect(capturedSignal?.aborted).toBe(true);
    expect(result.current.isStreaming).toBe(false);
    expect(result.current.error).toMatch(/cancel/i);
  });

  it("retries the last failed turn via retry() and clears messages/storage on reset()", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: false,
        status: 400,
        statusText: "Bad Request",
        json: async () => ({ message: "validation_error", detail: "bad input", rid: "rid-err" }),
      } as unknown as Response)
      .mockResolvedValueOnce(
        makeSseResponse([
          ["token", { content: "Recovered response" }],
          ["done", {}],
        ]),
      );

    globalThis.fetch = fetchMock;

    const { result } = renderHook(() => useChat());

    await act(async () => {
      await result.current.send("Test retry prompt");
    });

    expect(result.current.error).toMatch(/bad input/i);
    expect(result.current.messages).toHaveLength(2);
    expect(result.current.messages[1].error).toBeTruthy();

    act(() => {
      result.current.retry();
    });

    await waitFor(() => {
      expect(result.current.isStreaming).toBe(false);
      expect(result.current.messages[1]?.content).toBe("Recovered response");
    });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(result.current.error).toBeNull();
    expect(window.sessionStorage.getItem(STORAGE_KEY)).not.toBeNull();

    act(() => {
      result.current.reset();
    });

    expect(result.current.messages).toEqual([]);
    expect(result.current.error).toBeNull();
    expect(window.sessionStorage.getItem(STORAGE_KEY)).toBeNull();
  });

  it("forwards optional commercialSafeOnly flag to POST /preview/turn", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      makeSseResponse([
        ["token", { content: "Filtered answer" }],
        ["done", {}],
      ]),
    );
    globalThis.fetch = fetchMock;

    const { result } = renderHook(() => useChat());
    await act(async () => {
      await result.current.send("Check Article 21", { commercialSafeOnly: true });
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body ?? "{}")) as Record<string, unknown>;
    expect(body.commercial_safe_only).toBe(true);
  });
});
