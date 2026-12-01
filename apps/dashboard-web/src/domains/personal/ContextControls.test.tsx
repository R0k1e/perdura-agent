// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { ContextControls } from "./ContextControls";

async function observe(check: () => void) {
  await act(async () => { await vi.waitFor(check, untilObserved); });
}

afterEach(() => vi.unstubAllGlobals());

const target = { connectionId: "remote", contextId: "owner", runId: null };

it("retries an uncertain pause with the same revision and intent, then resumes the Context", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  let revision = 7;
  let status = "working";
  const writes: Array<{ url: string; key: string | null; body: unknown }> = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (init?.method === "POST") {
      writes.push({ url, key: new Headers(init.headers).get("Idempotency-Key"), body: JSON.parse(String(init.body)) });
      if (writes.length === 1) throw new Error("Response lost");
      status = url.endsWith(":pause") ? "paused" : "working";
      revision += 1;
    }
    return Response.json({ context_id: "owner", control_revision: revision, status, goal_status: "pending" });
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); const root = createRoot(container);
  const api = createApiClient("https://remote.example");
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ContextControls api={api} target={target} /></QueryClientProvider>));
    await observe(() => expect(container.querySelector('button[data-action="pause"]')).not.toBeNull());
    await act(async () => container.querySelector<HTMLButtonElement>('button[data-action="pause"]')?.click());
    await observe(() => expect(container.querySelector('[role="alert"]')).not.toBeNull());
    await act(async () => container.querySelector<HTMLButtonElement>('button[data-action="pause"]')?.click());
    await observe(() => expect(container.querySelector('button[data-action="resume"]')).not.toBeNull());
    expect(writes.slice(0, 2)).toEqual([
      { url: "https://remote.example/ui-api/v1/contexts/owner:pause", key: expect.any(String), body: { expected_revision: 7 } },
      { url: "https://remote.example/ui-api/v1/contexts/owner:pause", key: writes[0]?.key, body: { expected_revision: 7 } },
    ]);
    await act(async () => container.querySelector<HTMLButtonElement>('button[data-action="resume"]')?.click());
    await observe(() => expect(writes).toHaveLength(3));
    expect(writes[2]).toEqual({ url: "https://remote.example/ui-api/v1/contexts/owner:resume", key: expect.any(String), body: { expected_revision: 8 } });
  } finally { await act(async () => root.unmount()); client.clear(); }
});

it("keeps a delayed control bound to its original Context across navigation", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  let settle: ((response: Response) => void) | undefined;
  const original = { context_id: "owner", control_revision: 4, status: "working", goal_status: "pending" };
  const successor = { ...original, context_id: "other" };
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return new Promise<Response>((resolve) => { settle = resolve; });
    return Response.json(String(input).includes("/other/") ? successor : original);
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); const root = createRoot(container);
  const api = createApiClient("https://remote.example");
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ContextControls api={api} target={target} /></QueryClientProvider>));
    await observe(() => expect(container.querySelector('button[data-action="pause"]')).not.toBeNull());
    await act(async () => container.querySelector<HTMLButtonElement>('button[data-action="pause"]')?.click());
    await observe(() => {
      expect(settle).toBeTypeOf("function");
      expect(container.querySelector<HTMLButtonElement>('button[data-action="pause"]')?.disabled).toBe(true);
      expect(container.querySelector('[aria-busy="true"]')).not.toBeNull();
    });
    const pause = container.querySelector<HTMLButtonElement>('button[data-action="pause"]');
    expect(pause?.getAttribute("role")).toBe("menuitem");
    expect(pause?.textContent).not.toBe("");
    await act(async () => root.render(<QueryClientProvider client={client}><ContextControls api={api} target={{ ...target, contextId: "other" }} /></QueryClientProvider>));
    await observe(() => expect(container.querySelector<HTMLButtonElement>('button[data-action="pause"]')?.disabled).toBe(false));
    await act(async () => settle?.(Response.json({ ...original, control_revision: 5, status: "paused" })));
    await observe(() => expect(client.isMutating()).toBe(0));
    expect(client.getQueryData(queryKeys.contextState("remote", "other"))).toEqual(successor);
    expect(container.querySelector<HTMLButtonElement>('button[data-action="pause"]')?.disabled).toBe(false);
  } finally { await act(async () => root.unmount()); client.clear(); }
});

it("leaves exact execution records read-only", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const fetch = vi.fn(); vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
  const client = new QueryClient(); const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ContextControls api={createApiClient("https://remote.example")} target={{ ...target, runId: "recorded" }} /></QueryClientProvider>));
    expect(container.childElementCount).toBe(0);
    expect(fetch).toHaveBeenCalledTimes(0);
  } finally { await act(async () => root.unmount()); client.clear(); }
});
