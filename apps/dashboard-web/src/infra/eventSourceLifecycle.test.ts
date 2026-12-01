import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createApiClient } from "./platform/apiClient";
import { setApiCredential } from "./platform/apiCredentials";
import { openManagedEventSource } from "./eventSourceLifecycle";


function transportChunk(frame: string): Uint8Array {
  return new TextEncoder().encode(`event: subscription\ndata: ${JSON.stringify({ url: "/ui-api/v1/events", frame, status: 200, ended: false })}\n\n`);
}

type LockCallback = (lock: Lock) => Promise<unknown> | unknown;

function installExclusiveWebLocks(): void {
  const held = new Set<string>();
  const waiters = new Map<string, Array<() => void>>();
  const request = (name: string, options: LockOptions | LockCallback, callback?: LockCallback) => {
    const granted = typeof options === "function" ? options : callback!;
    const signal = typeof options === "function" ? undefined : options.signal;
    return new Promise((resolve, reject) => {
      const abort = () => { reject(new DOMException("The lock request was aborted.", "AbortError")); };
      if (signal?.aborted) { abort(); return; }
      signal?.addEventListener("abort", abort, { once: true });
      const grant = () => {
        if (signal?.aborted) return;
        held.add(name);
        void Promise.resolve(granted({ name, mode: "exclusive" } as Lock)).then(resolve, reject).finally(() => {
          held.delete(name);
          const next = waiters.get(name)?.shift();
          if (next === undefined) waiters.delete(name);
          else next();
        });
      };
      if (held.has(name)) {
        const queued = waiters.get(name) ?? [];
        queued.push(grant);
        waiters.set(name, queued);
        return;
      }
      grant();
    });
  };
  vi.stubGlobal("navigator", { locks: { request } });
}

beforeEach(() => { installExclusiveWebLocks(); });
afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers(); setApiCredential("https://stream.example", null); });

describe("authenticated event streams", () => {
  it("decodes chunked SSE fields, sends Bearer and resumes with the last event ID", async () => {
    vi.useFakeTimers();
    setApiCredential("https://stream.example", "stream-token");
    const messages: MessageEvent<string>[] = [];
    let secondSignal: AbortSignal | null | undefined;
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      if (fetch.mock.calls.length === 1) return new Response(new ReadableStream({ start(controller) {
        controller.enqueue(transportChunk(": heartbeat\r\nid: event-1\r\nevent: changed\r\ndata: first\r"));
        controller.enqueue(transportChunk("\ndata: second\r\n\r\n")); controller.close();
      } }), { headers: { "Content-Type": "text/event-stream" } });
      secondSignal = init?.signal;
      return new Response(new ReadableStream({ start() {} }), { headers: { "Content-Type": "text/event-stream" } });
    });
    vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
    const stream = openManagedEventSource({ api: createApiClient("https://stream.example"), url: "/ui-api/v1/events", eventNames: ["changed"], reconnectOnError: true, onMessage: (event) => { messages.push(event); return false; } });
    await vi.waitFor(() => expect(messages).toHaveLength(1), untilObserved);
    expect(messages[0].data).toBe("first\nsecond");
    expect(messages[0].lastEventId).toBe("event-1");
    await vi.advanceTimersByTimeAsync(1000);
    expect(JSON.parse(new Headers(fetch.mock.calls[1]?.[1]?.headers).get("Last-Event-ID") ?? "null")).toEqual({ url: "/ui-api/v1/events", after_cursor: "event-1" });
    expect(new Headers(fetch.mock.calls[1]?.[1]?.headers).get("Authorization")).toBe("Bearer stream-token");
    stream.close();
    expect(secondSignal?.aborted).toBe(true);
  });

  it.each([401, 403, 500])("stops after HTTP %s and does not reconnect", async (status) => {
    vi.useFakeTimers();
    setApiCredential("https://stream.example", "expired-token");
    const fetch = vi.fn(async () => new Response("{}", { status }));
    vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
    const onError = vi.fn();
    const stream = openManagedEventSource({ api: createApiClient("https://stream.example"), url: "/ui-api/v1/events", eventNames: ["changed"], reconnectOnError: true, onMessage: () => false, onError });
    await vi.waitFor(() => expect(onError).toHaveBeenCalledOnce(), untilObserved);
    await vi.advanceTimersByTimeAsync(5000);
    expect(fetch).toHaveBeenCalledOnce();
    stream.close();
  });

  it.each([503, 429])("keeps its subscriber through a passing HTTP %s and receives once the Host serves again", async (status) => {
    vi.useFakeTimers();
    const messages: string[] = [];
    const onError = vi.fn();
    const fetch = vi.fn(async () => fetch.mock.calls.length === 1
      ? new Response("{}", { status })
      : new Response(new ReadableStream({ start(controller) { controller.enqueue(transportChunk("id: after\nevent: changed\ndata: served\n\n")); } }), { headers: { "Content-Type": "text/event-stream" } }));
    vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
    const stream = openManagedEventSource({ api: createApiClient("https://stream.example"), url: "/ui-api/v1/events", eventNames: ["changed"], reconnectOnError: true, onMessage: (event) => { messages.push(event.data); return false; }, onError });
    await vi.waitFor(() => expect(onError).toHaveBeenCalledOnce(), untilObserved);
    await vi.advanceTimersByTimeAsync(1000);
    await vi.waitFor(() => expect(messages).toEqual(["served"]), untilObserved);
    expect(fetch).toHaveBeenCalledTimes(2);
    stream.close();
  });

  it("reconnects a member the Host refused for a moment inside a served transport", async () => {
    vi.useFakeTimers();
    const messages: string[] = [];
    const encoder = new TextEncoder();
    const fetch = vi.fn(async () => new Response(new ReadableStream({ start(controller) {
      controller.enqueue(fetch.mock.calls.length === 1
        ? encoder.encode(`event: subscription\ndata: ${JSON.stringify({ url: "/ui-api/v1/events", frame: null, status: 503, ended: true })}\n\n`)
        : transportChunk("id: later\nevent: changed\ndata: back\n\n"));
    } }), { headers: { "Content-Type": "text/event-stream" } }));
    vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
    const stream = openManagedEventSource({ api: createApiClient("https://stream.example"), url: "/ui-api/v1/events", eventNames: ["changed"], reconnectOnError: true, onMessage: (event) => { messages.push(event.data); return false; } });
    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(1000);
    await vi.waitFor(() => expect(messages).toEqual(["back"]), untilObserved);
    stream.close();
  });

  it("opens one fetch for the same URL and aborts it when the last subscriber closes", async () => {
    const first: MessageEvent<string>[] = [];
    const second: MessageEvent<string>[] = [];
    let liveSignal: AbortSignal | null | undefined;
    let streamController: ReadableStreamDefaultController<Uint8Array> | undefined;
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      liveSignal = init?.signal;
      return new Response(new ReadableStream({ start(controller) {
        streamController = controller;
        controller.enqueue(transportChunk("id: shared-1\nevent: changed\ndata: shared\n\n"));
      } }), { headers: { "Content-Type": "text/event-stream" } });
    });
    vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
    const options = { api: createApiClient("https://stream.example"), url: "/ui-api/v1/events", eventNames: ["changed"] as const, reconnectOnError: true };
    const firstStream = openManagedEventSource({ ...options, onMessage: (event) => { first.push(event); return false; } });
    const secondStream = openManagedEventSource({ ...options, onMessage: (event) => { second.push(event); return false; } });
    await vi.waitFor(() => {
      expect(first).toHaveLength(1);
      expect(second).toHaveLength(1);
    }, untilObserved);
    expect(fetch).toHaveBeenCalledOnce();
    expect(first[0]?.data).toBe("shared");
    expect(second[0]?.data).toBe("shared");
    firstStream.close();
    expect(liveSignal?.aborted).toBe(false);
    streamController?.enqueue(transportChunk("id: shared-2\nevent: changed\ndata: after-first-closed\n\n"));
    await vi.waitFor(() => expect(second).toHaveLength(2), untilObserved);
    expect(first).toHaveLength(1);
    expect(second[1]?.data).toBe("after-first-closed");
    secondStream.close();
    expect(liveSignal?.aborted).toBe(true);
  });
});

it("backs off repeated dropped streams and cancels reconnect on close", async () => {
  vi.useFakeTimers();
  const fetch = vi.fn().mockRejectedValue(new TypeError("relay unavailable"));
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
  const onError = vi.fn();
  const stream = openManagedEventSource({ api: createApiClient("https://stream.example"), url: "/ui-api/v1/events", eventNames: ["changed"], reconnectOnError: true, onMessage: () => false, onError });
  await vi.advanceTimersByTimeAsync(0);
  expect(onError).toHaveBeenCalledOnce();
  await vi.advanceTimersByTimeAsync(1000);
  expect(fetch).toHaveBeenCalledTimes(2);
  await vi.advanceTimersByTimeAsync(1999);
  expect(fetch).toHaveBeenCalledTimes(2);
  await vi.advanceTimersByTimeAsync(1);
  expect(fetch).toHaveBeenCalledTimes(3);
  stream.close();
  await vi.advanceTimersByTimeAsync(60_000);
  expect(fetch).toHaveBeenCalledTimes(3);
});

it("multiplexes different resources, resumes retained members and releases removed ones", async () => {
  const opened: string[] = [];
  const received: string[] = [];
  const requests: Array<{ subscriptions: Array<{ url: string; after_cursor: string }> }> = [];
  const encoder = new TextEncoder();
  let active = 0;
  let peak = 0;
  const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    const request = JSON.parse(String(init?.body));
    requests.push(request);
    active += 1;
    peak = Math.max(peak, active);
    let finished = false;
    const finish = () => { if (!finished) { finished = true; active -= 1; } };
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        for (const entry of request.subscriptions) {
          controller.enqueue(encoder.encode(`data: ${JSON.stringify({ url: entry.url, frame: null, status: 200, ended: false })}\n\n`));
          controller.enqueue(encoder.encode(`data: ${JSON.stringify({ url: entry.url, frame: `id: ${entry.url}-cursor\nevent: changed\ndata: ${entry.url}\n\n`, status: 200, ended: false })}\n\n`));
        }
        init?.signal?.addEventListener("abort", () => { finish(); controller.close(); }, { once: true });
      },
      cancel: finish,
    });
    return new Response(body, { headers: { "Content-Type": "text/event-stream" } });
  });
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
  const api = createApiClient("https://stream.example");
  const subscribe = (url: string) => openManagedEventSource({ api, url, eventNames: ["changed"], reconnectOnError: true,
    onOpen: () => opened.push(url), onMessage: (event) => { received.push(event.data); return false; },
  });
  const first = subscribe("/ui-api/v1/first");
  await vi.waitFor(() => expect(received).toContain("/ui-api/v1/first"), untilObserved);
  const second = subscribe("/ui-api/v1/second");
  await vi.waitFor(() => expect(received).toContain("/ui-api/v1/second"), untilObserved);
  expect(requests.at(-1)?.subscriptions).toEqual([
    { url: "/ui-api/v1/first", after_cursor: "/ui-api/v1/first-cursor" },
    { url: "/ui-api/v1/second", after_cursor: "" },
  ]);
  expect(opened).toContain("/ui-api/v1/second");
  first.close();
  await vi.waitFor(() => expect(requests.at(-1)?.subscriptions).toEqual([
    { url: "/ui-api/v1/second", after_cursor: "/ui-api/v1/second-cursor" },
  ]), untilObserved);
  second.close();
  await vi.waitFor(() => expect(active).toBe(0), untilObserved);
  expect(peak).toBe(1);
});
