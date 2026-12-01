// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NativeProjectionReconciler } from "@/app/NativeProjectionReconciler";
import { createApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { t } from "@/infra/i18n/t";
import { LiveConnectionNotice } from "./LiveConnectionNotice";

const api = vi.hoisted(() => ({ client: null as ReturnType<typeof import("@/infra/platform/apiClient").createApiClient> | null }));
const client = () => api.client ??= createApiClient("https://host.example");
vi.mock("@/app/providers", () => ({ useAppServices: () => ({ api: client(), clientFor: () => client() }) }));
vi.mock("@/app/clientConnectionState", () => ({ useClientConnectionState: () => ({ connectionBook: { entries: [{ id: "one", apiBaseUrl: "https://host.example" }] } }) }));

type LockCallback = (lock: Lock) => Promise<unknown> | unknown;

function installWebLocks(): void {
  const held = new Set<string>();
  const waiters = new Map<string, Array<() => void>>();
  const request = (name: string, options: LockOptions | LockCallback, callback?: LockCallback) => {
    const granted = typeof options === "function" ? options : callback!;
    const signal = typeof options === "function" ? undefined : options.signal;
    return new Promise((resolve, reject) => {
      if (signal?.aborted) { reject(new DOMException("aborted", "AbortError")); return; }
      signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")), { once: true });
      const grant = () => {
        held.add(name);
        void Promise.resolve(granted({ name, mode: "exclusive" } as Lock)).then(resolve, reject).finally(() => {
          held.delete(name);
          waiters.get(name)?.shift()?.();
        });
      };
      if (held.has(name)) waiters.set(name, [...(waiters.get(name) ?? []), grant]);
      else grant();
    });
  };
  vi.stubGlobal("navigator", { ...globalThis.navigator, locks: { request } });
}

const encoder = new TextEncoder();
const frame = (url: string, body: Record<string, unknown>) => encoder.encode(`event: subscription\ndata: ${JSON.stringify({ url, status: 200, ended: false, frame: null, ...body })}\n\n`);
const event = (kind: string) => `event: ${kind}\ndata: ${JSON.stringify({ kind, families: [], context_id: null, cursor: null })}\n\n`;

/** One served transport per call: what the Host answers to that connect. */
type Serve = "refuse" | "serve" | "serve-then-drop";

function host(script: Serve[]) {
  const streams: ReadableStreamDefaultController<Uint8Array>[] = [];
  let reads = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    if (url.pathname === "/ui-api/v1/contexts/directory-probe") {
      reads += 1;
      return Response.json({ reads });
    }
    const subscriptions = (JSON.parse(String(init?.body)) as { subscriptions: { url: string }[] }).subscriptions;
    const serve = script.shift() ?? "serve";
    if (serve === "refuse") return Response.json({ detail: { code: "internal", message: "boom", detail: null, request_id: "r" } }, { status: 500 });
    return new Response(new ReadableStream<Uint8Array>({ start(controller) {
      streams.push(controller);
      for (const entry of subscriptions) {
        controller.enqueue(frame(entry.url, {}));
        controller.enqueue(frame(entry.url, { frame: event("full_refresh") }));
      }
      if (serve === "serve-then-drop") controller.close();
    } }), { headers: { "Content-Type": "text/event-stream" } });
  });
  return { fetch, reads: () => reads, streams };
}

/** A view whose read is a Context-owned query the stream keeps current. */
function DirectoryView() {
  const query = useQuery({
    queryKey: queryKeys.contextDirectory("one"),
    queryFn: async () => (await client().fetch("https://host.example/ui-api/v1/contexts/directory-probe")).json() as Promise<{ reads: number }>,
  });
  return <p data-view="directory">{query.data?.reads ?? 0}</p>;
}

async function render() {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const queries = new QueryClient();
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={queries}><NativeProjectionReconciler><LiveConnectionNotice /><DirectoryView /></NativeProjectionReconciler></QueryClientProvider>));
  const notice = () => container.querySelector<HTMLElement>("[data-live-connection]");
  const reads = () => Number(container.querySelector('[data-view="directory"]')?.textContent);
  return { container, notice, reads, cleanup: async () => { await act(async () => root.unmount()); queries.clear(); container.remove(); } };
}

beforeEach(() => { installWebLocks(); });
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); api.client = null; });

describe("the live connection is shown", () => {
  it("says it is reconnecting while the stream is down, then clears and refreshes the views when it returns", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const server = host(["serve-then-drop", "serve"]);
    vi.stubGlobal("fetch", createDashboardTestFetch(server.fetch));
    const view = await render();
    try {
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      await vi.waitFor(() => expect(view.notice()?.dataset.liveConnection).toBe("reconnecting"), untilObserved);
      expect(view.notice()?.textContent).toBe(t("shell.liveConnection.reconnecting"));
      const before = view.reads();
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      await vi.waitFor(() => expect(view.notice()).toBeNull(), untilObserved);
      await act(async () => { await vi.advanceTimersByTimeAsync(200); });
      await vi.waitFor(() => expect(view.reads()).toBeGreaterThan(before), untilObserved);
    } finally { await view.cleanup(); }
  });

  it("states why a refused connection stopped and reconnects on the person's action without a reload", async () => {
    const server = host(["refuse", "serve"]);
    vi.stubGlobal("fetch", createDashboardTestFetch(server.fetch));
    const view = await render();
    try {
      await vi.waitFor(() => expect(view.notice()?.dataset.liveConnection).toBe("stopped"), untilObserved);
      expect(view.notice()?.textContent).toContain(t("failure.kind.internal"));
      const before = view.reads();
      const reconnect = view.notice()?.querySelector("button");
      expect(reconnect?.textContent).toBe(t("shell.liveConnection.reconnect"));
      await act(async () => reconnect?.click());
      await vi.waitFor(() => expect(view.notice()).toBeNull(), untilObserved);
      await vi.waitFor(() => expect(view.reads()).toBeGreaterThan(before), untilObserved);
    } finally { await view.cleanup(); }
  });

  it("reconnects a transport that went silent, as after a sleep", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const server = host(["serve", "serve"]);
    vi.stubGlobal("fetch", createDashboardTestFetch(server.fetch));
    const view = await render();
    try {
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      await vi.waitFor(() => expect(server.fetch.mock.calls.filter(([input]) => String(input).endsWith("/events/stream"))).toHaveLength(1), untilObserved);
      await act(async () => { await vi.advanceTimersByTimeAsync(45_000); });
      await vi.waitFor(() => expect(view.notice()?.dataset.liveConnection).toBe("reconnecting"), untilObserved);
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      await vi.waitFor(() => expect(server.fetch.mock.calls.filter(([input]) => String(input).endsWith("/events/stream"))).toHaveLength(2), untilObserved);
      await vi.waitFor(() => expect(view.notice()).toBeNull(), untilObserved);
    } finally { await view.cleanup(); }
  });
});
