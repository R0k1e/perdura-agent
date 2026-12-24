// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act, StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider, defaultScheduler, notifyManager } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { SettingsDocumentSurface } from "./SettingsRouteView";
import { createApiClient } from "@/infra/platform/apiClient";
import type { DashboardScopedSettingsDocumentView } from "@/generated/ui/schemas";
import { queryKeys } from "@/infra/query/keys";

let selectedSection = "execution";
vi.mock("@/app/workspaceStore", () => ({ useWorkspaceStore: (select: (state: { selectedSettingsSection: string }) => unknown) => select({ selectedSettingsSection: selectedSection }) }));
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ snapshotFromWorkspace: () => ({}), commitWorkspaceSnapshot: vi.fn() }) }));
vi.mock("@/infra/query/backendSectionQuery", () => ({ useBackendSectionQuery: () => ({ data: undefined }) }));
vi.mock("./ExecutionEnvironment", () => ({ ExecutionEnvironment: () => null }));
const pushFailureNotice = vi.hoisted(() => vi.fn());
vi.mock("@/app/noticeStore", () => ({ useNoticeStore: () => ({ pushFailureNotice }) }));
vi.mock("@/app/providers", () => ({ useAppServices: () => ({ api: createApiClient("https://owner.example") }) }));

function settings(revision = 7, seed = 1, observation = 10): DashboardScopedSettingsDocumentView {
  return {
    scope: "context", context_id: "owner", inference_id: null, revision, lineage: [], read_only: false,
    surfaces: [{ id: "execution", groups: [
      { id: "inference", kind: "scoped-fields", field_keys: ["execution.seed"] },
      { id: "context", kind: "scoped-fields", field_keys: ["execution.observation_window"] },
    ] }, { id: "general", groups: [{ id: "profile", kind: "scoped-fields", field_keys: ["execution.seed"] }] }],
    fields: [{ key: "execution.seed", local_value: seed }, { key: "execution.observation_window", local_value: observation }].map(({ key, local_value }) => ({
      key, local_value, effective_value: local_value, title: key, description: "Sampler setting", section: "execution", control_kind: "number", editable: true, secret: false, supported_scopes: ["context"], inherited_from: "context", metadata: null,
    })) as DashboardScopedSettingsDocumentView["fields"],
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((complete) => { resolve = complete; });
  return { promise, resolve };
}

async function edit(input: HTMLInputElement, value: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => input.dispatchEvent(new FocusEvent("focusout", { bubbles: true })));
}

beforeEach(() => { globalThis.IS_REACT_ACT_ENVIRONMENT = true; pushFailureNotice.mockClear(); selectedSection = "execution"; notifyManager.setScheduler(queueMicrotask); });
afterEach(() => { notifyManager.setScheduler(defaultScheduler); });

it.each([4, 1])("serializes and coalesces edits across settings groups using acknowledged revisions (latest seed=%s)", async (latestSeed) => {
  let current = settings();
  const first = deferred<Response>();
  const writes: { expected_revision: number; patch: { execution: { seed?: number; observation_window?: number } } }[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (_input, init) => {
    if (init?.method !== "PATCH") return Response.json(current);
    const body = JSON.parse(String(init.body)); writes.push(body);
    if (writes.length === 1) return first.promise;
    current = settings(current.revision! + 1, body.patch.execution.seed ?? Number(current.fields[0].local_value), body.patch.execution.observation_window ?? Number(current.fields[1].local_value));
    return Response.json(current);
  });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.appendChild(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><SettingsDocumentSurface api={createApiClient("https://owner.example")} connectionId="remote" target={{ scope: "context", contextId: "owner", inferenceId: null }} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelectorAll('input[type="number"]')).toHaveLength(2), untilObserved); });
    const [seed, observation] = [...container.querySelectorAll<HTMLInputElement>('input[type="number"]')];
    await edit(seed, "2");
    await edit(seed, "3");
    await edit(seed, String(latestSeed));
    await edit(observation, "20");
    expect(writes).toHaveLength(1);
    current = settings(8, 2);
    await act(async () => first.resolve(Response.json(current)));
    await act(async () => { await vi.waitFor(() => expect(writes).toHaveLength(2), untilObserved); });
    expect(writes).toEqual([
      { expected_revision: 7, patch: { execution: { seed: 2 } } },
      { expected_revision: 8, patch: { execution: { seed: latestSeed, observation_window: 20 } } },
    ]);
    expect([seed.value, observation.value]).toEqual([String(latestSeed), "20"]);
  } finally { first.resolve(Response.json(current)); await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); container.remove(); }
});

it.each(["retry", "reload"])("retains conflicted drafts until explicit %s", async (recovery) => {
  let current = settings();
  const writes: { expected_revision: number }[] = [];
  const first = deferred<Response>();
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (_input, init) => {
    if (init?.method !== "PATCH") return Response.json(current);
    writes.push(JSON.parse(String(init.body)));
    return writes.length === 1 ? first.promise : Response.json(settings(9, 10));
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.appendChild(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><SettingsDocumentSurface api={createApiClient("https://owner.example")} connectionId="remote" target={{ scope: "context", contextId: "owner", inferenceId: null }} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector('input[type="number"]')).not.toBeNull(), untilObserved); });
    const seed = container.querySelector<HTMLInputElement>('input[type="number"]')!;
    await edit(seed, "9");
    current = settings(8, 5);
    await act(async () => client.setQueryData(queryKeys.scopedSettingsDocument("remote", "context", "owner", null), current));
    expect(seed.value).toBe("9");
    await act(async () => first.resolve(Response.json({ code: "revision_conflict", message: "Settings changed" }, { status: 409 })));
    expect(seed.value).toBe("9");
    expect(pushFailureNotice).toHaveBeenCalled();
    await edit(seed, "10");
    expect(fetch.mock.calls.filter(([, init]) => init?.method === "PATCH")).toHaveLength(1);
    expect([...container.querySelectorAll("button")].map((button) => button.textContent)).toContain("Retry save");
    const action = [...container.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent === (recovery === "retry" ? "Retry save" : "Reload settings and discard draft"));
    await act(async () => action?.click());
    await act(async () => { await vi.waitFor(() => expect(seed.value).toBe(recovery === "retry" ? "10" : "5"), untilObserved); });
    expect(writes.map((write) => write.expected_revision)).toEqual(recovery === "retry" ? [7, 8] : [7]);
  } finally { first.resolve(Response.json(settings())); await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); container.remove(); }
});

it("keeps an uncommitted draft's observed revision when a fetched baseline precedes blur", async () => {
  const writes: { expected_revision: number }[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (_input, init) => {
    if (init?.method !== "PATCH") return Response.json(settings());
    writes.push(JSON.parse(String(init.body)));
    return Response.json(settings(9, 2));
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.appendChild(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><SettingsDocumentSurface api={createApiClient("https://owner.example")} connectionId="remote" target={{ scope: "context", contextId: "owner", inferenceId: null }} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector('input[type="number"]')).not.toBeNull(), untilObserved); });
    const input = container.querySelector<HTMLInputElement>('input[type="number"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, "2");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(writes).toHaveLength(0);
    await act(async () => client.setQueryData(queryKeys.scopedSettingsDocument("remote", "context", "owner", null), settings(8, 5, 20)));
    await act(async () => { await vi.waitFor(() => expect(container.querySelectorAll<HTMLInputElement>('input[type="number"]')[1].value).toBe("20"), untilObserved); });
    expect(input.value).toBe("2");
    await act(async () => input.dispatchEvent(new FocusEvent("focusout", { bubbles: true })));
    expect(writes.map((write) => write.expected_revision)).toEqual([7]);
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); container.remove(); }
});

it.each([false, true])("preserves a newer canonical read across a held acknowledgment (fresh identical edit=%s)", async (freshEdit) => {
  let current = settings();
  const first = deferred<Response>();
  const second = deferred<Response>();
  const writes: { expected_revision: number; patch: unknown }[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (_input, init) => {
    if (init?.method !== "PATCH") return Response.json(current);
    writes.push(JSON.parse(String(init.body)));
    return writes.length === 1 ? first.promise : second.promise;
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = queryKeys.scopedSettingsDocument("remote", "context", "owner", null);
  const container = document.createElement("div"); document.body.appendChild(container); const root = createRoot(container);
  const render = () => root.render(<QueryClientProvider client={client}><SettingsDocumentSurface api={createApiClient("https://owner.example")} connectionId="remote" target={{ scope: "context", contextId: "owner", inferenceId: null }} /></QueryClientProvider>);
  try {
    await act(async () => render());
    await act(async () => { await vi.waitFor(() => expect(container.querySelector('input[type="number"]')).not.toBeNull(), untilObserved); });
    await edit(container.querySelector<HTMLInputElement>('input[type="number"]')!, "2");
    current = settings(9, 1, 30);
    await act(async () => client.setQueryData(key, current));
    expect(container.querySelectorAll<HTMLInputElement>('input[type="number"]')[1].value).toBe("30");
    if (freshEdit) {
      selectedSection = "general";
      await act(async () => render());
      expect(container.querySelector<HTMLInputElement>('input[type="number"]')?.value).toBe("1");
      await edit(container.querySelector<HTMLInputElement>('input[type="number"]')!, "2");
    }
    await act(async () => first.resolve(Response.json(settings(8, 2))));
    if (freshEdit) expect(writes.map((write) => write.expected_revision)).toEqual([7, 9]);
    expect(client.getQueryData<DashboardScopedSettingsDocumentView>(key)?.revision).toBe(9);
    expect(container.querySelector<HTMLInputElement>('input[type="number"]')?.value).toBe(freshEdit ? "2" : "1");
    if (freshEdit) await act(async () => second.resolve(Response.json(settings(10, 2, 30))));
  } finally { first.resolve(Response.json(settings(8, 2))); second.resolve(Response.json(settings(10, 2))); await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); container.remove(); }
});

it.each(["instance", "context"])("keeps one in-flight save owner when a %s editor is replaced", async (scope) => {
  const scoped = (revision: number, seed: number, observation: number): DashboardScopedSettingsDocumentView => scope === "instance" ? { ...settings(revision, seed, observation), scope: "instance", context_id: null, revision: null, fields: settings(revision, seed, observation).fields.map((field) => ({ ...field, supported_scopes: ["instance"] })) } : settings(revision, seed, observation);
  let current = scoped(7, 1, 10);
  const first = deferred<Response>();
  const writes: { expected_revision?: number; patch?: unknown }[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (_input, init) => {
    if (init?.method !== "PATCH") return Response.json(current);
    writes.push(JSON.parse(String(init.body)));
    if (writes.length === 1) return first.promise;
    current = scoped(9, 2, 20);
    return Response.json(current);
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.appendChild(container); let root = createRoot(container);
  const target = scope === "instance" ? { scope: "instance" as const } : { scope: "context" as const, contextId: "owner", inferenceId: null };
  const render = () => root.render(<StrictMode><QueryClientProvider client={client}><SettingsDocumentSurface api={createApiClient("https://owner.example")} connectionId="remote" target={target} /></QueryClientProvider></StrictMode>);
  try {
    await act(async () => render());
    await act(async () => { await vi.waitFor(() => expect(container.querySelectorAll('input[type="number"]')).toHaveLength(2), untilObserved); });
    await edit(container.querySelector<HTMLInputElement>('input[type="number"]')!, "2");
    await act(async () => root.unmount());
    root = createRoot(container);
    await act(async () => render());
    await act(async () => { await vi.waitFor(() => expect(container.querySelectorAll('input[type="number"]')).toHaveLength(2), untilObserved); });
    await edit(container.querySelectorAll<HTMLInputElement>('input[type="number"]')[1], "20");
    expect(writes).toHaveLength(1);
    current = scoped(8, 2, 10);
    await act(async () => first.resolve(Response.json(current)));
    expect(writes).toHaveLength(2);
    if (scope === "context") expect(writes.map((write) => write.expected_revision)).toEqual([7, 8]);
  } finally { first.resolve(Response.json(current)); await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); container.remove(); }
});

it("releases a settled failed scope after its last editor closes", async () => {
  let current = settings();
  const first = deferred<Response>();
  const revisions: number[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (_input, init) => {
    if (init?.method !== "PATCH") return Response.json(current);
    revisions.push(JSON.parse(String(init.body)).expected_revision);
    return revisions.length === 1 ? first.promise : Response.json(settings(9, 5, 20));
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.appendChild(container); let root = createRoot(container);
  const render = () => root.render(<StrictMode><QueryClientProvider client={client}><SettingsDocumentSurface api={createApiClient("https://owner.example")} connectionId="remote" target={{ scope: "context", contextId: "owner", inferenceId: null }} /></QueryClientProvider></StrictMode>);
  try {
    await act(async () => render());
    await act(async () => { await vi.waitFor(() => expect(container.querySelectorAll('input[type="number"]')).toHaveLength(2), untilObserved); });
    await edit(container.querySelector<HTMLInputElement>('input[type="number"]')!, "2");
    await act(async () => root.unmount());
    current = settings(8, 5, 30);
    await act(async () => first.resolve(Response.json({ message: "Settings changed" }, { status: 409 })));
    root = createRoot(container);
    await act(async () => render());
    await act(async () => { await vi.waitFor(() => expect(container.querySelectorAll<HTMLInputElement>('input[type="number"]')[1]?.value).toBe("30"), untilObserved); });
    await edit(container.querySelectorAll<HTMLInputElement>('input[type="number"]')[1], "20");
    expect(revisions).toEqual([7, 8]);
  } finally { first.resolve(Response.json(current)); await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); container.remove(); }
});

it("keeps acknowledgment lineage for the final uncommitted draft flushed on close", async () => {
  let current = settings();
  const first = deferred<Response>();
  const revisions: number[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (_input, init) => {
    if (init?.method !== "PATCH") return Response.json(current);
    revisions.push(JSON.parse(String(init.body)).expected_revision);
    return revisions.length === 1 ? first.promise : Response.json(settings(9, 3));
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.appendChild(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<StrictMode><QueryClientProvider client={client}><SettingsDocumentSurface api={createApiClient("https://owner.example")} connectionId="remote" target={{ scope: "context", contextId: "owner", inferenceId: null }} /></QueryClientProvider></StrictMode>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector('input[type="number"]')).not.toBeNull(), untilObserved); });
    const seed = container.querySelector<HTMLInputElement>('input[type="number"]')!;
    await edit(seed, "2");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(seed, "3");
      seed.dispatchEvent(new Event("input", { bubbles: true }));
    });
    current = settings(8, 2);
    await act(async () => first.resolve(Response.json(current)));
    expect(seed.value).toBe("3");
    await act(async () => root.unmount());
    expect(revisions).toEqual([7, 8]);
  } finally { first.resolve(Response.json(current)); await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); container.remove(); }
});
