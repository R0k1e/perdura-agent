// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import { ContextPluginSettingsRoute } from "./ContextPluginSettingsRoute";
const { openCenter } = vi.hoisted(() => ({ openCenter: vi.fn() }));
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: createApiClient("https://plugins") }) }));
vi.mock("@/app/providers", () => ({ useAppServices: () => ({ api: createApiClient("https://plugins") }) }));
vi.mock("@/app/clientConnectionState", () => ({ useClientConnectionState: () => ({ activeConnection: { id: "remote" } }) }));
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ openCenter, openContext: vi.fn() }) }));
afterEach(() => { vi.unstubAllGlobals(); vi.clearAllMocks(); });
it.each([null, "recorded"])("explains an empty catalog for Context scope %s and offers only an authorized next action", async inferenceId => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async input => Response.json(String(input).endsWith("/plugins/catalog") ? { packages: [], bindings: { instance: [] } } : { context_id: "owner", inference_id: inferenceId, revision: 1, lineage: [{ context_id: "parent", revision: 2 }, { context_id: "owner", revision: 1 }], read_only: inferenceId !== null, bindings: [] }))));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ContextPluginSettingsRoute target={{ connectionId: "remote", contextId: "owner", inferenceId }} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".surface-empty-state")).not.toBeNull(), untilObserved); });
    const empty = container.querySelector(".surface-empty-state");
    expect(empty?.querySelector("strong")?.textContent).toBe(t("plugins.settings.noneAvailable"));
    const action = empty?.querySelector<HTMLButtonElement>("button");
    if (inferenceId === null) {
      expect(action?.textContent).toBe(t("plugins.settings.browseCatalog"));
      await act(async () => action?.click());
      expect(openCenter).toHaveBeenCalledExactlyOnceWith("settings", "push", { settingsSection: "plugins", pluginTarget: null });
    } else expect(action).toBeNull();
  } finally { await act(async () => root.unmount()); client.clear(); }
});

const wikiFamily = { name: "wiki", latest_version: "1.0.0", versions: [{ version: "1.0.0", description: "Wiki", display_description: { en: "Wiki notes", "zh-CN": "知识库笔记" }, content_digest: "a".repeat(64), artifact_location: "catalog", components: [], removable: true, surfaces: [] }] };
const wikiBinding = { name: "wiki", version: "1.0.0", content_digest: "a".repeat(64), binding_message_id: "b".repeat(64) };

function workspaceFetch(inferenceId: string | null, requests: { url: string; method: string; body: unknown }[]) {
  return createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input), method = (init?.method ?? "GET").toUpperCase();
    requests.push({ url, method, body: init?.body === undefined ? undefined : JSON.parse(String(init.body)) });
    if (url.endsWith("/plugins/catalog")) return Response.json({ packages: [wikiFamily], bindings: { instance: [] } });
    if (/\/contexts\/owner\/plugins(\?|$)/.test(url)) return Response.json({ context_id: "owner", inference_id: inferenceId, revision: 1, lineage: [{ context_id: "root", revision: 0 }, { context_id: "owner", revision: 1 }], read_only: inferenceId !== null, bindings: [{ name: "wiki", binding: wikiBinding, local_binding: null, origin: { context_id: "root", revision: 0 }, disabled: false }] });
    return new Response(null, { status: 404 });
  }));
}

it("opens a workspace plugin with a way back, its state beside a switch, and turns it off here", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const requests: { url: string; method: string; body: unknown }[] = [];
  vi.stubGlobal("fetch", workspaceFetch(null, requests));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ContextPluginSettingsRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".plugin-catalog-row[data-plugin-name='wiki']")).not.toBeNull(), untilObserved); });
    await act(async () => container.querySelector<HTMLButtonElement>(".plugin-catalog-row[data-plugin-name='wiki']")?.click());
    const detail = container.querySelector(".plugin-detail-pane");
    expect(detail?.querySelectorAll("h2")).toHaveLength(1);
    expect(detail?.querySelector("h2")?.textContent).toBe("wiki");
    const back = detail?.querySelector<HTMLButtonElement>(".plugin-detail-back");
    expect(back?.textContent).toBe(t("plugins.detail.back"));
    expect(back?.querySelector("svg")).not.toBeNull();
    const toggle = detail?.querySelector<HTMLInputElement>("input[role='switch']");
    expect(toggle?.checked).toBe(true);
    expect(toggle?.closest("label")?.textContent).toBe(t("plugins.detail.stateInheritedGlobal"));
    await act(async () => toggle?.click());
    await act(async () => { await vi.waitFor(() => expect(requests.some((request) => request.method === "PATCH")).toBe(true), untilObserved); });
    const patch = requests.find((request) => request.method === "PATCH");
    expect(patch?.url).toContain("/contexts/owner/plugins/wiki/binding");
    expect(patch?.body).toMatchObject({ decision: "disable" });
    await act(async () => back?.click());
    expect(container.querySelector(".plugins-shell")?.getAttribute("data-compact-detail-open")).toBe("false");
    expect(container.querySelector(".plugin-catalog-row[data-plugin-name='wiki']")).not.toBeNull();
  } finally { await act(async () => root.unmount()); client.clear(); }
});

it("shows a frozen run's plugin state without anything that changes it", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("fetch", workspaceFetch("recorded", []));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ContextPluginSettingsRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: "recorded" }} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".plugin-catalog-row[data-plugin-name='wiki']")).not.toBeNull(), untilObserved); });
    await act(async () => container.querySelector<HTMLButtonElement>(".plugin-catalog-row[data-plugin-name='wiki']")?.click());
    const header = container.querySelector(".plugin-detail-header");
    expect(header?.querySelector(".plugin-effective-state")?.textContent).toBe(t("plugins.detail.stateInheritedGlobal"));
    expect(header?.querySelector("input[role='switch']")).toBeNull();
    expect(header?.querySelector(".select")).toBeNull();
    expect([...(header?.querySelectorAll("button") ?? [])].map((button) => button.className)).toEqual([expect.stringContaining("plugin-detail-back")]);
  } finally { await act(async () => root.unmount()); client.clear(); }
});

it("offers a core plugin no switch and says it is always enabled, while another plugin keeps its switch", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const core = { ...wikiFamily, name: "primitives", versions: wikiFamily.versions.map((version) => ({ ...version, core: true })) };
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/plugins/catalog")) return Response.json({ packages: [core, wikiFamily], bindings: { instance: [] } });
    if (/\/contexts\/owner\/plugins(\?|$)/.test(url)) return Response.json({ context_id: "owner", inference_id: null, revision: 1, lineage: [{ context_id: "root", revision: 0 }, { context_id: "owner", revision: 1 }], read_only: false, bindings: ["primitives", "wiki"].map((name) => ({ name, binding: { ...wikiBinding, name }, local_binding: null, origin: { context_id: "root", revision: 0 }, disabled: false })) });
    return new Response(null, { status: 404 });
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ContextPluginSettingsRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".plugin-catalog-row[data-plugin-name='primitives']")).not.toBeNull(), untilObserved); });
    await act(async () => container.querySelector<HTMLButtonElement>(".plugin-catalog-row[data-plugin-name='primitives']")?.click());
    const header = container.querySelector(".plugin-detail-header");
    expect(header?.querySelector("input[role='switch']")).toBeNull();
    expect(header?.querySelector(".plugin-core-label")?.textContent).toContain(t("plugins.detail.coreLabel"));
    expect(header?.querySelector(".perdura-term-help")).not.toBeNull();
    await act(async () => container.querySelector<HTMLButtonElement>(".plugin-catalog-row[data-plugin-name='wiki']")?.click());
    expect(container.querySelector(".plugin-detail-header input[role='switch']")).not.toBeNull();
    expect(container.querySelector(".plugin-detail-header .plugin-core-label")).toBeNull();
  } finally { await act(async () => root.unmount()); client.clear(); }
});

it("shows the backend's reason when disabling a plugin others depend on is refused", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const reason = "wiki is needed by notes, which stays enabled until it is disabled.";
  const requests: { url: string; method: string; body: unknown }[] = [];
  const base = workspaceFetch(null, requests);
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if ((init?.method ?? "GET").toUpperCase() === "PATCH") return Response.json({ detail: { code: "conflict", message: reason, request_id: "req-1", detail: { reason: "dependents", dependents: ["notes"] } } }, { status: 409 });
    return base(input, init);
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ContextPluginSettingsRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".plugin-catalog-row[data-plugin-name='wiki']")).not.toBeNull(), untilObserved); });
    await act(async () => container.querySelector<HTMLButtonElement>(".plugin-catalog-row[data-plugin-name='wiki']")?.click());
    await act(async () => container.querySelector<HTMLInputElement>("input[role='switch']")?.click());
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain(reason), untilObserved); });
  } finally { await act(async () => root.unmount()); client.clear(); }
});
