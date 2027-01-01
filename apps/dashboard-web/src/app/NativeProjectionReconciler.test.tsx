// @vitest-environment jsdom
import { untilObserved, untilSettled } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
vi.mock("@/infra/eventSourceLifecycle", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/infra/eventSourceLifecycle")>(),
  openManagedEventSource: (await import("../../tests/support/mockEventStream")).mockEventStream,
}));

import { NativeProjectionReconciler, PROJECTION_COALESCE_MS } from "./NativeProjectionReconciler";
import { createApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { useContextActivity, useGlobalActivity } from "@/domains/personal/activityQueries";
import { useContextDirectoryQuery } from "@/domains/personal/contextQueries";

vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ connectionId: "one", api: createApiClient("https://one") }) }));
const connections = vi.hoisted(() => ({ entries: [{ id: "one", apiBaseUrl: "https://one" }, { id: "two", apiBaseUrl: "https://two" }] }));
vi.mock("./clientConnectionState", () => ({ useClientConnectionState: () => ({ connectionBook: connections }) }));
const clients = new Map<string, ReturnType<typeof createApiClient>>();
vi.mock("./providers", () => ({ useAppServices: () => ({ clientFor: (url: string) => {
  const client = clients.get(url) ?? createApiClient(url);
  clients.set(url, client);
  return client;
} }) }));

class ProjectionSource extends EventTarget {
  static instances: ProjectionSource[] = [];
  onopen: (() => void) | null = null;
  close = vi.fn();
  constructor(readonly url: string) { super(); ProjectionSource.instances.push(this); }
  emit(kind: string, contextId: string | null = null, families: readonly string[] = ["contexts"]) { this.dispatchEvent(new MessageEvent(kind, { data: JSON.stringify({ kind, families, context_id: contextId, cursor: null }) })); }
}
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); clients.clear(); });
/** Events merge inside one window; a test drives that window instead of waiting it out. */
const settleWindow = () => vi.advanceTimersByTimeAsync(PROJECTION_COALESCE_MS + 1);
const fakeWindowTimers = () => vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });

describe("native projection stream ownership", () => {
  it("shares the directory with a later page reader and refreshes both on a workspace change", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("EventSource", ProjectionSource);
    ProjectionSource.instances = [];
    connections.entries = [{ id: "one", apiBaseUrl: "https://one" }];
    const api = createApiClient("https://one");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div");
    const root = createRoot(container);
    let reads = 0;
    vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async () => Response.json({
      observed_at: ++reads, items: [{ context_id: "work", title: `Work ${reads}`, layer: "workspace",
        lifecycle: "open", availability: "available", instructions: null, parent_context_id: null, revision: reads }],
    }))));
    function Reader() {
      const directory = useContextDirectoryQuery(api, "one");
      return <p>{directory.data?.items[0]?.title}</p>;
    }
    const render = (page: boolean) => act(async () => root.render(<QueryClientProvider client={client}>
      <NativeProjectionReconciler><Reader />{page && <Reader />}</NativeProjectionReconciler>
    </QueryClientProvider>));
    try {
      await render(false);
      await untilSettled(client);
      await render(true);
      await untilSettled(client);
      expect(reads).toBe(1);
      expect(container.textContent).toBe("Work 1Work 1");
      await act(async () => ProjectionSource.instances[0].emit("changed", "work"));
      await act(async () => vi.waitFor(() => expect(container.textContent).toBe("Work 2Work 2"), untilObserved));
      expect(reads).toBe(2);
    } finally { await act(async () => root.unmount()); client.clear(); }
  });

  it("leaves runtime storage and submitted search alone on Context hints, and refreshes both on reconnect", async () => {
    fakeWindowTimers();
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("EventSource", ProjectionSource);
    ProjectionSource.instances = [];
    connections.entries = [{ id: "one", apiBaseUrl: "https://one" }];
    const client = new QueryClient();
    const deliberate = [queryKeys.observabilitySystemSummary("one"), queryKeys.contextSearch("one", "absent", null), queryKeys.observabilityContext("one", "work")];
    const live = queryKeys.contextDirectory("one");
    for (const key of [...deliberate, live]) client.setQueryData(key, { observed_at: 1 });
    const container = document.createElement("div");
    const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><NativeProjectionReconciler /></QueryClientProvider>));
      await act(async () => { ProjectionSource.instances[0]?.emit("changed"); await settleWindow(); });
      expect(client.getQueryState(live)?.isInvalidated).toBe(true);
      expect(deliberate.map((key) => client.getQueryState(key)?.isInvalidated)).toEqual([false, false, false]);
      await act(async () => ProjectionSource.instances[0]?.emit("full_refresh"));
      expect(deliberate.map((key) => client.getQueryState(key)?.isInvalidated)).toEqual([true, true, true]);
    } finally { await act(async () => root.unmount()); client.clear(); }
  });
  it("treats a restart of a healthy stream as a Context and Host administration hint and a restart after an error as a full refresh", async () => {
    fakeWindowTimers();
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("EventSource", ProjectionSource);
    ProjectionSource.instances = [];
    connections.entries = [{ id: "one", apiBaseUrl: "https://one" }];
    const client = new QueryClient();
    const instance = queryKeys.setupStatus("one");
    // A Host administration change between two streams is announced by neither.
    const backend = queryKeys.backendSection("one", "web");
    const context = queryKeys.contextDirectory("one");
    const settle = () => { for (const key of [instance, backend, context]) client.setQueryData(key, { observed_at: 1 }); };
    const invalidated = () => [instance, backend, context].map((key) => client.getQueryState(key)?.isInvalidated);
    const container = document.createElement("div");
    const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><NativeProjectionReconciler /></QueryClientProvider>));
      settle();
      await act(async () => ProjectionSource.instances[0]?.emit("full_refresh"));
      expect(invalidated()).toEqual([true, true, true]);
      settle();
      await act(async () => { ProjectionSource.instances[0]?.emit("full_refresh"); await settleWindow(); });
      expect(invalidated()).toEqual([false, true, true]);
      settle();
      await act(async () => { ProjectionSource.instances[0]?.dispatchEvent(new Event("error")); });
      await act(async () => ProjectionSource.instances[0]?.emit("full_refresh"));
      expect(invalidated()).toEqual([true, true, true]);
    } finally { await act(async () => root.unmount()); client.clear(); }
  });
  it("refreshes only the Context a change names and the aggregate reads, never another Context or Instance settings", async () => {
    fakeWindowTimers();
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("EventSource", ProjectionSource);
    ProjectionSource.instances = [];
    connections.entries = [{ id: "one", apiBaseUrl: "https://one" }];
    const client = new QueryClient();
    const mine = [queryKeys.contextDetail("one", "a"), queryKeys.contextProgress("one", "a"), queryKeys.contextChannels("one", "a")];
    const aggregate = [queryKeys.contextDirectory("one")];
    const others = [queryKeys.contextDetail("one", "b"), queryKeys.contextProgress("one", "b"), queryKeys.scopedSettingsDocument("one", "context", "b", null), queryKeys.scopedSettingsDocument("one", "instance", null, null), queryKeys.setupStatus("one"), queryKeys.backendPairing("one")];
    const settle = () => { for (const key of [...mine, ...aggregate, ...others]) client.setQueryData(key, { observed_at: 1 }); };
    const invalidated = (keys: readonly (readonly unknown[])[]) => keys.map((key) => client.getQueryState(key)?.isInvalidated);
    const container = document.createElement("div");
    const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><NativeProjectionReconciler /></QueryClientProvider>));
      settle();
      await act(async () => { ProjectionSource.instances[0]?.emit("changed", "a", ["contexts", "context_detail", "progress", "conversation"]); await settleWindow(); });
      expect(invalidated(mine)).toEqual([true, true, true]);
      expect(invalidated(aggregate)).toEqual([true]);
      expect(invalidated(others)).toEqual(others.map(() => false));
      settle();
      await act(async () => { ProjectionSource.instances[0]?.emit("changed"); await settleWindow(); });
      expect(invalidated([...mine, ...aggregate, queryKeys.contextDetail("one", "b"), queryKeys.scopedSettingsDocument("one", "context", "b", null)])).toEqual([true, true, true, true, true, true]);
      expect(invalidated([queryKeys.scopedSettingsDocument("one", "instance", null, null), queryKeys.setupStatus("one")])).toEqual([false, false]);
    } finally { await act(async () => root.unmount()); client.clear(); }
  });
  it("refreshes the receipts period on a change that names a Context and not on Host administration or another connection", async () => {
    fakeWindowTimers();
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("EventSource", ProjectionSource);
    ProjectionSource.instances = [];
    connections.entries = [{ id: "one", apiBaseUrl: "https://one" }, { id: "two", apiBaseUrl: "https://two" }];
    const client = new QueryClient();
    const periods = [queryKeys.receiptPeriod("one"), queryKeys.receiptPeriod("two")];
    const invalidated = () => periods.map((key) => client.getQueryState(key)?.isInvalidated);
    const settle = () => { for (const key of periods) client.setQueryData(key, { pages: [] }); };
    const announce = (families: string[], contextId: string | null) => ProjectionSource.instances[0]?.dispatchEvent(new MessageEvent("changed", { data: JSON.stringify({ kind: "changed", families, context_id: contextId, cursor: null }) }));
    const container = document.createElement("div");
    const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><NativeProjectionReconciler /></QueryClientProvider>));
      settle();
      await act(async () => { announce(["backend"], null); await settleWindow(); });
      expect(invalidated()).toEqual([false, false]);
      await act(async () => { announce(["contexts"], "a"); await settleWindow(); });
      expect(invalidated()).toEqual([true, false]);
    } finally { await act(async () => root.unmount()); client.clear(); }
  });
  it("appends History through connection deltas without a reader refresh", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("EventSource", ProjectionSource); ProjectionSource.instances = [];
    connections.entries = [{ id: "one", apiBaseUrl: "https://one" }];
    let sequence = 1;
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async () => Response.json({ filter: "work", sources: [{ context_id: "owner", high_water: sequence }], items: [{ kind: "result_submission", work_item_id: "report-work", context_id: "owner", message_id: `result-${sequence}`, source_seq: sequence, recorded_at: sequence, title: `Report ${sequence}`, version: sequence, source_context_id: null, source_inference_id: null, associations: { plans: { availability: "available", references: [] }, results: { availability: "available", references: [] } }, detail: { kind: "result", context_id: "owner", result_id: `result-${sequence}`, observation: "current" } }], next_cursor: null }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const api = createApiClient("https://one");
    function Reader() {
      const query = useGlobalActivity(api, "one", { filter: "work", range: "all" });
      return <p>{query.data?.pages.flatMap((page) => page.items).map((item) => item.message_id).join(",")}</p>;
    }
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } }); const container = document.createElement("div"); const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><NativeProjectionReconciler /><Reader /></QueryClientProvider>));
      await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("result-1"), untilObserved); });
      sequence = 2;
      await act(async () => ProjectionSource.instances[0]?.emit("changed"));
      await act(async () => { await vi.waitFor(() => expect(container.querySelector("p")?.textContent).toBe("result-2,result-1"), untilObserved); });
      sequence = 3;
      await act(async () => { await client.invalidateQueries({ queryKey: queryKeys.contextsForConnection("one") }); });
      await act(async () => { await vi.waitFor(() => expect(container.querySelector("p")?.textContent).toBe("result-3,result-2,result-1"), untilObserved); });
    } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
  });
  it("keeps one stream per connection, refreshes its cache and closes removed owners", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("EventSource", ProjectionSource);
    ProjectionSource.instances = [];
    connections.entries = [{ id: "one", apiBaseUrl: "https://one" }, { id: "two", apiBaseUrl: "https://two" }];
    const client = new QueryClient();
    const oneKey = queryKeys.contextDirectory("one");
    const twoKey = queryKeys.contextDirectory("two");
    client.setQueryData(oneKey, { items: [] });
    client.setQueryData(twoKey, { items: [] });
    const container = document.createElement("div");
    const root = createRoot(container);
    const render = () => root.render(<QueryClientProvider client={client}><NativeProjectionReconciler /></QueryClientProvider>);
    await act(async () => render());
    expect(ProjectionSource.instances.map((source) => source.url)).toEqual(["https://one/ui-api/v1/projections/events", "https://two/ui-api/v1/projections/events"]);
    await act(async () => ProjectionSource.instances[0]?.emit("full_refresh"));
    expect(client.getQueryState(oneKey)?.isInvalidated).toBe(true);
    expect(client.getQueryState(twoKey)?.isInvalidated).toBe(false);
    connections.entries = [connections.entries[0]];
    await act(async () => render());
    expect(ProjectionSource.instances).toHaveLength(2);
    expect(ProjectionSource.instances[1]?.close).toHaveBeenCalledOnce();
    await act(async () => root.unmount());
    expect(ProjectionSource.instances[0]?.close).toHaveBeenCalledOnce();
    client.clear();
  });
});

describe("a mounted activity reader under continuous Context activity", () => {
  it("issues a bounded number of activity reads and leaves Instance reads alone", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("EventSource", ProjectionSource); ProjectionSource.instances = [];
    connections.entries = [{ id: "one", apiBaseUrl: "https://one" }];
    const reads: string[] = [];
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
      const path = new URL(String(input)).pathname; reads.push(path);
      if (path.endsWith("/activity/query")) return Response.json({ filter: "work", sources: [], items: [{ kind: "result_submission", work_item_id: "report-work", context_id: "owner", message_id: "result-1", source_seq: 1, recorded_at: 1, title: "Report", version: 1, source_context_id: null, source_inference_id: null, associations: { plans: { availability: "available", references: [] }, results: { availability: "available", references: [] } }, detail: { kind: "result", context_id: "owner", result_id: "result-1", observation: "current" } }], next_cursor: null });
      return Response.json({ observed_at: 1, items: [] });
    });
      vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } }); const container = document.createElement("div"); const root = createRoot(container);
    const instanceKey = queryKeys.setupStatus("one");
    client.setQueryData(instanceKey, { phase: "complete" });
    const activityReads = () => reads.filter((path) => path.endsWith("/activity/query")).length;
    const api = createApiClient("https://one");
    function Reader() {
      const query = useGlobalActivity(api, "one", { filter: "work", range: "all" });
      return <p>{query.data?.pages.flatMap((page) => page.items).map((item) => item.message_id).join(",")}</p>;
    }
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><NativeProjectionReconciler /><Reader /></QueryClientProvider>));
      await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("result-1"), untilObserved); });
      const before = activityReads();
      await act(async () => { for (let index = 0; index < 50; index += 1) ProjectionSource.instances[0]?.emit("changed"); });
      await act(async () => { await vi.waitFor(() => expect(activityReads()).toBeGreaterThan(before), untilObserved); });
      expect(activityReads() - before).toBeGreaterThanOrEqual(1);
      expect(activityReads() - before).toBeLessThanOrEqual(2);
      expect(client.getQueryState(instanceKey)?.isInvalidated).toBe(false);
      await act(async () => ProjectionSource.instances[0]?.emit("full_refresh"));
      expect(client.getQueryState(instanceKey)?.isInvalidated).toBe(true);
    } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
  });
});

it("catches up missed Context pages through live deltas while retaining loaded older pages and exact scope", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("EventSource", ProjectionSource); ProjectionSource.instances = [];
  connections.entries = [{ id: "one", apiBaseUrl: "https://one" }];
  let advanced = false;
  const reads: string[] = [];
  const item = (sequence: number) => ({ kind: "result_submission", work_item_id: "plan", context_id: "owner", message_id: `result-${sequence}`, source_seq: sequence, recorded_at: sequence, title: `Report ${sequence}`, version: sequence, source_context_id: null, source_inference_id: null, associations: { plans: { availability: "available", references: [] }, results: { availability: "available", references: [] } }, detail: { kind: "result", context_id: "owner", result_id: `result-${sequence}`, observation: "current" } });
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
    const url = new URL(String(input));
    expect(url.pathname).toBe("/ui-api/v1/contexts/owner/activity");
    expect(url.searchParams.get("filter")).toBe("results");
    expect(url.searchParams.get("work_item_id")).toBe("plan");
    const cursor = url.searchParams.get("cursor"); reads.push(cursor ?? "head");
    const numbers = cursor === "old" ? [98, 97] : cursor === "gap-1" ? [102, 101] : cursor === "gap-2" ? [100, 99] : advanced ? [104, 103] : [100, 99];
    const next_cursor = cursor === "old" ? null : cursor === "gap-1" ? "gap-2" : advanced && cursor === null ? "gap-1" : "old";
    return Response.json({ context_id: "owner", filter: "results", source_high_water: advanced ? 104 : 100, creation_evidence: "available", items: numbers.map(item), next_cursor });
  });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const api = createApiClient("https://one");
  function Reader() {
    const query = useContextActivity(api, { connectionId: "one", contextId: "owner", inferenceId: null }, { filter: "results", range: "all", workItemId: "plan", eventId: null });
    return <><p>{query.data?.pages.flatMap((page) => page.items).map((entry) => entry.message_id).join(",")}</p><button onClick={() => { void query.fetchNextPage(); }}>Older</button></>;
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } }); const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><NativeProjectionReconciler /><Reader /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector("p")?.textContent).toBe("result-100,result-99"), untilObserved); });
    await act(async () => container.querySelector("button")?.click());
    await act(async () => { await vi.waitFor(() => expect(container.querySelector("p")?.textContent).toBe("result-100,result-99,result-98,result-97"), untilObserved); });
    advanced = true;
    await act(async () => ProjectionSource.instances[0]?.emit("changed"));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector("p")?.textContent).toBe("result-104,result-103,result-102,result-101,result-100,result-99,result-98,result-97"), untilObserved); });
    expect(reads).toEqual(["head", "old", "head", "gap-1", "gap-2"]);
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals(); }
});

describe("event families narrow what a change refetches", () => {
  const mount = async (client: QueryClient) => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("EventSource", ProjectionSource);
    ProjectionSource.instances = [];
    connections.entries = [{ id: "one", apiBaseUrl: "https://one" }];
    const root = createRoot(document.createElement("div"));
    await act(async () => root.render(<QueryClientProvider client={client}><NativeProjectionReconciler /></QueryClientProvider>));
    return root;
  };
  const files = queryKeys.contextFileRoots("one", "a", null);
  const progress = queryKeys.contextProgress("one", "a");
  const conversation = queryKeys.channelMessages("one", "a", "channel");
  const detail = queryKeys.contextDetail("one", "a");
  const settings = queryKeys.scopedSettingsDocument("one", "context", "a", null);
  const directory = queryKeys.contextDirectory("one");
  const otherFiles = queryKeys.contextFileRoots("one", "b", null);
  const everyKey = [files, progress, conversation, detail, settings, directory, otherFiles];
  const invalidated = (client: QueryClient) => Object.fromEntries(everyKey.map((key) => [key.join("/"), client.getQueryState(key)?.isInvalidated]));
  const refetched = (client: QueryClient, keys: readonly (readonly unknown[])[]) => keys.filter((key) => client.getQueryState(key)?.isInvalidated === true).map((key) => key.join("/"));

  it("refetches the reads of the event's family and none of the unrelated ones", async () => {
    fakeWindowTimers();
    const client = new QueryClient();
    for (const key of everyKey) client.setQueryData(key, { observed_at: 1 });
    const root = await mount(client);
    try {
      await act(async () => { ProjectionSource.instances[0]?.emit("changed", "a", ["files"]); await settleWindow(); });
      expect(refetched(client, everyKey)).toEqual([files.join("/")]);
      for (const key of everyKey) client.setQueryData(key, { observed_at: 2 });
      await act(async () => { ProjectionSource.instances[0]?.emit("changed", "a", ["code_runs", "progress"]); await settleWindow(); });
      expect(refetched(client, everyKey)).toEqual([progress.join("/")]);
      for (const key of everyKey) client.setQueryData(key, { observed_at: 3 });
      await act(async () => { ProjectionSource.instances[0]?.emit("changed", "a", ["conversation", "contexts"]); await settleWindow(); });
      expect(refetched(client, everyKey).sort()).toEqual([conversation.join("/"), directory.join("/")].sort());
    } finally { await act(async () => root.unmount()); client.clear(); }
  });

  it("refetches every read of the Context when the family is not in the table, and says so at debug level", async () => {
    fakeWindowTimers();
    const debug = vi.spyOn(console, "debug").mockImplementation(() => undefined);
    const client = new QueryClient();
    for (const key of everyKey) client.setQueryData(key, { observed_at: 1 });
    const root = await mount(client);
    try {
      await act(async () => { ProjectionSource.instances[0]?.emit("changed", "a", ["a_family_the_table_lacks"]); await settleWindow(); });
      expect(invalidated(client)).toEqual({ ...Object.fromEntries(everyKey.map((key) => [key.join("/"), true])), [otherFiles.join("/")]: false });
      expect(debug).toHaveBeenCalled();
    } finally { await act(async () => root.unmount()); client.clear(); debug.mockRestore(); }
  });

  it("merges a burst of CodeRun events inside the window into one refetch per affected read", async () => {
    fakeWindowTimers();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const reads = { progress: 0, files: 0 };
    function Readers() {
      useQuery({ queryKey: progress, queryFn: () => { reads.progress += 1; return { n: reads.progress }; } });
      useQuery({ queryKey: files, queryFn: () => { reads.files += 1; return { n: reads.files }; } });
      return null;
    }
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("EventSource", ProjectionSource);
    ProjectionSource.instances = [];
    connections.entries = [{ id: "one", apiBaseUrl: "https://one" }];
    const root = createRoot(document.createElement("div"));
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><NativeProjectionReconciler /><Readers /></QueryClientProvider>));
      expect(reads).toEqual({ progress: 1, files: 1 });
      await act(async () => {
        for (let index = 0; index < 40; index += 1) { ProjectionSource.instances[0]?.emit("changed", "a", ["inferences", "inference_detail", "code_runs", "progress"]); await vi.advanceTimersByTimeAsync(2); }
        await settleWindow();
      });
      expect(reads).toEqual({ progress: 2, files: 1 });
    } finally { await act(async () => root.unmount()); client.clear(); }
  });
});
